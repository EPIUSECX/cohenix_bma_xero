# Copyright (c) 2024, EPI-USE Global Services and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from ..utils.transactions import commit_checkpoint, commit_error_state, commit_external_outcome
from frappe.utils import add_to_date, getdate, flt, now, now_datetime
from ..utils.xero_client import xero_request, get_xero_settings, require_xero_manager
from ..utils.logging import log_xero_error
from ..utils.retry_handler import retry_with_exponential_backoff
from ..utils.exceptions import XeroApiError
from ..utils.sync_status import mark_sync_failure

# --- Payment Sync (ERPNext to Xero) ---


# doc_event handler: takes the Document the hook passes, so it is not
# HTTP-callable. Manual syncs go through xero.api.manual_sync instead.
def enqueue_sync_payment(doc, method):
    """Enqueue background job to sync a Payment Entry to Xero."""
    # HI-4: the inbound (Xero -> ERPNext) import sets this flag before submitting
    # an imported Payment Entry, so this on_submit hook does not bounce it back
    # out to Xero (echo loop / duplicate payment).
    if getattr(doc.flags, "ignore_xero_sync", False):
        return
    settings = get_xero_settings()
    if not settings.enable_xero_sync or not settings.get("sync_payments"):
        return

    frappe.enqueue(
        "xero.api.xero_payments.sync_payment_to_xero",
        queue="short",
        timeout=600,
        enqueue_after_commit=True,
        doc_name=doc.name,
        doc_type=doc.doctype,
    )
    frappe.logger().info(
        f"Queued sync for {doc.doctype} {doc.name} to Xero.", "Xero Sync"
    )


@retry_with_exponential_backoff(max_retries=3, base_delay=2)
def sync_payment_to_xero(doc_name, doc_type="Payment Entry", **kwargs):
    """
    Enhanced payment sync that handles multiple invoice payments and reconciliation.
    Syncs a submitted ERPNext Payment Entry to Xero as Payment or Bank Transaction.
    """
    settings = get_xero_settings()
    if not settings.enable_xero_sync:
        return  # Master switch disabled

    # Check per-entity directional toggle for outbound sync
    if not settings.get("sync_payments_to_xero"):
        log_xero_error(
            message=f"Payment outbound sync is disabled. Skipping {doc_type} {doc_name}.",
            status="Info",
            erpnext_doc_type=doc_type,
            erpnext_doc_name=doc_name,
            category="System Monitoring",
        )
        return

    try:
        doc = frappe.get_doc(doc_type, doc_name)

        # --- Basic Validation ---
        if doc.docstatus != 1:
            log_xero_error(
                f"Cannot sync non-submitted document: {doc_type} {doc_name}",
                status="Info",
            )
            return

        # --- Get Xero Contact ID ---
        xero_contact_id = frappe.db.get_value(
            doc.party_type, doc.party, "xero_contact_id"
        )
        if not xero_contact_id:
            # Attempt to sync the contact first
            frappe.logger().info(
                f"Xero Contact ID not found for {doc.party_type} {doc.party}. Attempting to sync contact first.",
                "Xero Sync",
            )
            from .xero_contacts import sync_contact_to_xero

            try:
                sync_contact_to_xero(doc.party, doc.party_type)
                xero_contact_id = frappe.db.get_value(
                    doc.party_type, doc.party, "xero_contact_id"
                )
                if not xero_contact_id:
                    raise Exception(
                        f"Failed to sync and retrieve Xero Contact ID for {doc.party_type} {doc.party}."
                    )
            except Exception as contact_sync_e:
                raise Exception(
                    f"Prerequisite failed: Could not sync {doc.party_type} {doc.party} to Xero. Error: {contact_sync_e}"
                )

        # --- Get Xero Bank Account ID ---
        bank_account = doc.paid_from if doc.payment_type == "Pay" else doc.paid_to
        xero_bank_account_id = frappe.db.get_value(
            "Account", bank_account, "xero_account_id"
        )
        if not xero_bank_account_id:
            raise Exception(
                f"Xero Account ID not found for Bank Account: {bank_account}. Please sync Chart of Accounts first."
            )

        # --- Determine Payment Type and Process ---
        if doc.references and len(doc.references) > 0:
            # This is a payment against invoice(s)
            sync_invoice_payments(doc, xero_bank_account_id, doc_type, doc_name)
        else:
            # Standalone payment (advance, etc.) → Xero Bank Transaction. Gated
            # OFF by default: this path writes money movements to Xero and had
            # never actually run (it raised AttributeError before the API call),
            # so it stays disabled until validated against a sandbox and enabled
            # explicitly via 'Sync Standalone Payments' on Xero Settings.
            if not settings.get("sync_payments_standalone"):
                log_xero_error(
                    message=(
                        f"Standalone payment sync is disabled; skipping {doc_type} "
                        f"{doc_name}. Enable 'Sync Standalone Payments' in Xero "
                        f"Settings once validated against a sandbox."
                    ),
                    status="Info",
                    erpnext_doc_type=doc_type,
                    erpnext_doc_name=doc_name,
                    category="System Monitoring",
                )
                return
            sync_standalone_payment(
                doc, xero_contact_id, xero_bank_account_id, doc_type, doc_name
            )

    except Exception as e:
        from ..utils.logging import is_already_exists_error

        error_traceback = frappe.get_traceback()

        # Check if this is an "already exists" type error from Xero API
        if is_already_exists_error(str(e), error_traceback):
            if doc_name and doc_type:
                frappe.db.set_value(
                    doc_type,
                    doc_name,
                    {"xero_sync_status": "Synced"},
                    update_modified=False,
                )
                commit_error_state()

            log_xero_error(
                message=f"{doc_type} {doc_name} already exists in Xero. No action needed.",
                status="Info",
                category="Duplicate Entity",
                erpnext_doc_type=doc_type,
                erpnext_doc_name=doc_name,
                direction="ERPNext to Xero",
            )
        else:
            mark_sync_failure(
                doc_type, doc_name, e, "ERPNext to Xero", traceback_text=error_traceback
            )


def _load_payment_idempotency_map(doc_type, doc_name):
    """
    Read xero_payment_data and decode it into a dict
    {invoice_id: payment_id} for fast idempotency lookups.

    Tolerates legacy storage formats:
      - new format: JSON object {"<invoice_id>": "<payment_id>", ...}
      - legacy v2:  JSON list   [{"invoice_id": "...", "payment_id": "..."}]
      - legacy v1:  raw string  "<single_payment_id>" (no invoice mapping)

    Legacy formats produce a best-effort map. The legacy v1 string cannot be
    mapped back to an invoice, so it is preserved on xero_payment_id but not
    used to short-circuit re-sync.
    """
    raw = frappe.db.get_value(doc_type, doc_name, "xero_payment_data")
    if not raw:
        return {}
    try:
        import json

        decoded = json.loads(raw)
    except (ValueError, TypeError):
        # legacy v1: bare string PaymentID, no invoice mapping
        return {}

    if isinstance(decoded, dict):
        return {str(k): str(v) for k, v in decoded.items() if k and v}
    if isinstance(decoded, list):
        # legacy v2: list of {invoice_id, payment_id, amount}
        out = {}
        for entry in decoded:
            if isinstance(entry, dict):
                inv = entry.get("invoice_id")
                pay = entry.get("payment_id")
                if inv and pay:
                    out[str(inv)] = str(pay)
        return out
    return {}


def _save_payment_idempotency_map(doc_type, doc_name, idemp_map):
    """
    Persist the {invoice_id: payment_id} map to xero_payment_data and mirror
    the first payment_id onto xero_payment_id for backward-compatible
    dashboard display. Commits immediately so a retry sees the map.
    """
    import json

    primary_payment_id = next(iter(idemp_map.values())) if idemp_map else None
    frappe.db.set_value(
        doc_type,
        doc_name,
        {
            "xero_payment_id": primary_payment_id,
            "xero_payment_data": json.dumps(idemp_map) if idemp_map else None,
            "xero_sync_status": "Synced" if idemp_map else "Pending",
            "xero_last_sync": now(),
        },
        update_modified=False,
    )
    commit_external_outcome()


def sync_invoice_payments(doc, xero_bank_account_id, doc_type, doc_name):
    """
    Handle payments against specific invoices, idempotently.

    Strategy (dedup is scoped to THIS Payment Entry, never the invoice):
      1. Load the {xero_invoice_id: xero_payment_id} idempotency map from this
         PE's xero_payment_data. A reference already in this map is skipped.
      2. For references not in the map, create the payment with a stable
         Idempotency-Key (PE + invoice) so Xero collapses a retry of THIS PE's
         payment that crashed between the Xero-side success and the local
         commit. A different PE gets a different key, so a legitimately separate
         partial payment is created rather than wrongly deduped.
      3. Persist the map after EACH successful PUT, before processing the
         next reference. This means a partial failure mid-loop leaves a
         consistent map; the retry only re-attempts unsynced references.
      4. A leg Xero PERMANENTLY rejects (4xx validation) is recorded and the
         loop continues, so one bad leg cannot block the others. The document
         then ends "Failed" with a per-leg summary — visibly partial, not an
         opaque single Error — and is not re-queued hourly (H4). Transient
         errors still raise so the retry decorator can re-run the whole sync.
    """
    idemp_map = _load_payment_idempotency_map(doc_type, doc_name)
    initial_map_size = len(idemp_map)
    rejected_legs = []

    for reference in doc.references:
        if reference.allocated_amount <= 0:
            continue

        invoice_doctype = reference.reference_doctype
        invoice_name = reference.reference_name

        if invoice_doctype not in ("Sales Invoice", "Purchase Invoice"):
            log_xero_error(
                f"Unsupported invoice type for payment sync: {invoice_doctype}",
                status="Info",
            )
            continue

        xero_invoice_id = frappe.db.get_value(
            invoice_doctype, invoice_name, "xero_invoice_id"
        )

        if not xero_invoice_id:
            log_xero_error(
                f"Xero Invoice ID not found for {invoice_doctype} {invoice_name}. Skipping this reference.",
                status="Info",
            )
            continue

        # --- Idempotency check (local map) ---
        if xero_invoice_id in idemp_map:
            log_xero_error(
                message=(
                    f"Payment for {invoice_doctype} {invoice_name} already "
                    f"synced to Xero (PaymentID={idemp_map[xero_invoice_id]}). "
                    f"Skipping duplicate PUT."
                ),
                status="Info",
                erpnext_doc_type=doc_type,
                erpnext_doc_name=doc_name,
                xero_entity_id=idemp_map[xero_invoice_id],
                xero_entity_type="Payment",
                direction="ERPNext to Xero",
                category="Duplicate Entity",
            )
            continue

        # --- Build payload & create payment ---
        # Dedup is handled per-Payment-Entry: the local idemp_map above skips a
        # payment this PE already created (beyond-24h retries), and a stable
        # Idempotency-Key makes Xero itself collapse a retry of THIS PE's payment
        # that crashed between the Xero-side success and the local commit. We do
        # NOT gate on "any AUTHORISED payment on the invoice" — that wrongly
        # dropped a second, legitimately separate partial payment (a different PE)
        # and mapped it to the first payment's id, under-recording cash.
        payment_payload = {
            "Invoice": {"InvoiceID": xero_invoice_id},
            "Account": {"AccountID": xero_bank_account_id},
            "Date": getdate(doc.posting_date).isoformat(),
            "Amount": flt(reference.allocated_amount),
            "Reference": f"{doc.reference_no or doc.name} - {invoice_name}",
        }

        idempotency_key = f"Payment Entry:{doc_name}:{xero_invoice_id}:create-payment"
        try:
            response = xero_request(
                "PUT", "Payments", data={"Payments": [payment_payload]},
                idempotency_key=idempotency_key,
            )
        except XeroApiError as leg_error:
            if not leg_error.is_permanent:
                raise
            rejected_legs.append(
                {
                    "invoice": f"{invoice_doctype} {invoice_name}",
                    "amount": flt(reference.allocated_amount),
                    "reason": "; ".join(leg_error.validation_messages) or str(leg_error),
                    "body": leg_error.response_body,
                }
            )
            log_xero_error(
                message=(
                    f"Xero rejected the {flt(reference.allocated_amount)} payment "
                    f"leg for {invoice_doctype} {invoice_name} (from {doc_type} "
                    f"{doc_name}): "
                    + ("; ".join(leg_error.validation_messages) or str(leg_error))
                ),
                status="Error",
                erpnext_doc_type=doc_type,
                erpnext_doc_name=doc_name,
                xero_entity_id=xero_invoice_id,
                xero_entity_type="Payment",
                direction="ERPNext to Xero",
                error_details=leg_error.response_body,
                category="Validation Errors",
            )
            continue

        if not response or not response.get("Payments"):
            raise Exception(
                f"Invalid response received from Xero Payments API for invoice {invoice_name}"
            )

        new_xero_payment_id = response["Payments"][0].get("PaymentID")
        if not new_xero_payment_id:
            raise Exception(
                f"Xero API response did not contain a PaymentID for invoice {invoice_name}"
            )

        # --- Persist BEFORE moving to the next reference ---
        # If the next reference fails, this commit ensures the retry will
        # see the just-created payment in the idempotency map and skip it.
        idemp_map[xero_invoice_id] = new_xero_payment_id
        _save_payment_idempotency_map(doc_type, doc_name, idemp_map)

        log_xero_error(
            message=f"Successfully synced payment for invoice {invoice_name} from {doc_type} {doc_name}",
            status="Success",
            erpnext_doc_type=doc_type,
            erpnext_doc_name=doc_name,
            xero_entity_id=new_xero_payment_id,
            xero_entity_type="Payment",
            direction="ERPNext to Xero",
        )

    # --- Final summary ---
    if rejected_legs:
        # Partial (or zero) success with permanently-rejected legs: make the
        # split explicit and go terminal. The successful legs are safe in the
        # idempotency map (a later retry cannot double-pay them); the failed
        # legs need operator action, so hourly re-queuing would only spam logs.
        eligible = [r for r in doc.references if r.allocated_amount > 0]
        detail = "; ".join(
            f"{leg['invoice']} ({leg['amount']}): {leg['reason']}" for leg in rejected_legs
        )
        frappe.db.set_value(
            doc_type, doc_name, {"xero_sync_status": "Failed"}, update_modified=False
        )
        commit_error_state()
        log_xero_error(
            message=(
                f"Partial payment sync for {doc_type} {doc_name}: "
                f"{len(idemp_map)} of {len(eligible)} leg(s) exist in Xero; "
                f"{len(rejected_legs)} leg(s) permanently rejected — {detail}. "
                f"Fix the cause and use Retry; this document is not re-queued "
                f"automatically."
            ),
            status="Error",
            erpnext_doc_type=doc_type,
            erpnext_doc_name=doc_name,
            xero_entity_id=next(iter(idemp_map.values()), None),
            xero_entity_type="Payment",
            direction="ERPNext to Xero",
            error_details="\n\n".join(leg["body"] for leg in rejected_legs if leg.get("body")) or None,
            category="Validation Errors",
        )
        return

    if not idemp_map:
        # Map is empty — nothing was synced, ever. Treat as failure to
        # surface on dashboard, but only if the doc had references that
        # SHOULD have synced. (Refs with allocated_amount<=0 don't count.)
        eligible_refs = [r for r in doc.references if r.allocated_amount > 0]
        if eligible_refs:
            raise Exception("No payments were successfully created in Xero.")
        return

    new_count = len(idemp_map) - initial_map_size
    log_xero_error(
        message=(
            f"Payment sync complete for {doc_type} {doc_name}: "
            f"{len(idemp_map)} payment(s) tracked "
            f"({new_count} new this run, "
            f"{initial_map_size} pre-existing/idempotent)."
        ),
        status="Success",
        erpnext_doc_type=doc_type,
        erpnext_doc_name=doc_name,
        xero_entity_id=next(iter(idemp_map.values())),
        xero_entity_type="Payment",
        direction="ERPNext to Xero",
    )


def sync_standalone_payment(
    doc, xero_contact_id, xero_bank_account_id, doc_type, doc_name
):
    """Handle standalone payments (advances, etc.) as Bank Transactions."""
    from .xero_invoices import get_xero_account_code

    settings = get_xero_settings()

    # The bank leg is BankAccount (resolved by the caller). The LineItem is coded
    # to the CONTRA account — the non-bank side of the Payment Entry. Payment
    # Entry has no `party_account` field; the previous code read that and raised
    # AttributeError, so this path had never actually run.
    contra_account = doc.paid_to if doc.payment_type == "Pay" else doc.paid_from
    xero_account_code = get_xero_account_code(contra_account, settings)
    if not xero_account_code:
        raise Exception(
            f"Xero Account Code mapping not found for Account: {contra_account}"
        )

    # Create bank transaction payload
    transaction_payload = {
        "Type": "SPEND" if doc.payment_type == "Pay" else "RECEIVE",
        "Contact": {"ContactID": xero_contact_id},
        "Date": getdate(doc.posting_date).isoformat(),
        "LineItems": [
            {
                "Description": doc.remarks or f"Payment {doc.name}",
                "Quantity": 1,
                "UnitAmount": flt(doc.paid_amount),
                "AccountCode": xero_account_code,
                "LineAmount": flt(doc.paid_amount),
                "TaxType": "NONE",  # Payments typically don't have tax
            }
        ],
        "BankAccount": {"AccountID": xero_bank_account_id},
        "Reference": doc.reference_no or doc.name,
    }

    # If updating, include the Xero Bank Transaction ID
    xero_bank_transaction_id = doc.get("xero_bank_transaction_id")
    if xero_bank_transaction_id:
        transaction_payload["BankTransactionID"] = xero_bank_transaction_id

    # C8: key the create so a lost response after Xero committed does not create
    # a duplicate bank transaction on retry. Only on create — an update already
    # targets a specific BankTransactionID.
    idempotency_key = (
        None
        if xero_bank_transaction_id
        else f"Payment Entry:{doc_name}:create-banktxn"
    )
    response = xero_request(
        "PUT",
        "BankTransactions",
        data={"BankTransactions": [transaction_payload]},
        idempotency_key=idempotency_key,
    )

    if response and response.get("BankTransactions"):
        updated_transaction = response["BankTransactions"][0]
        new_xero_transaction_id = updated_transaction.get("BankTransactionID")

        if new_xero_transaction_id:
            frappe.db.set_value(
                doc_type,
                doc_name,
                {
                    "xero_bank_transaction_id": new_xero_transaction_id,
                    "xero_sync_status": "Synced",
                    "xero_last_sync": now(),
                },
                update_modified=False,
            )
            commit_external_outcome()

            log_xero_error(
                message=f"Successfully synced standalone payment {doc_type} {doc_name} to Xero as Bank Transaction.",
                status="Success",
                erpnext_doc_type=doc_type,
                erpnext_doc_name=doc_name,
                xero_entity_id=new_xero_transaction_id,
                xero_entity_type="BankTransaction",
                direction="ERPNext to Xero",
            )
        else:
            raise Exception("Xero API response did not contain a BankTransactionID.")
    else:
        raise Exception("Invalid response received from Xero BankTransactions API.")


# --- Payment Sync (Xero to ERPNext) ---


def sync_payments_from_xero(invoice_id=None):
    """
    Fetches payments from Xero and creates corresponding entries in ERPNext.

    Args:
        invoice_id: Specific Xero invoice ID to sync payments for
    """
    settings = get_xero_settings()
    if not settings.enable_xero_sync:
        return

    # Check per-entity directional toggle for inbound sync
    if not settings.get("sync_payments_from_xero"):
        log_xero_error(
            message="Payment inbound sync is disabled. Skipping payments from Xero.",
            status="Info",
            category="System Monitoring",
        )
        return

    # Incremental sync only applies to the FULL sweep. When invoice_id is set
    # this is a targeted lookup for one invoice's payments, so we must NOT apply
    # an If-Modified-Since window (it would hide older-but-unsynced payments) and
    # must NOT advance the global watermark off a filtered fetch.
    incremental = not invoice_id
    if_modified_since = None
    watermark_key = "payments"
    run_started_at = None
    if incremental:
        from ..utils.xero_client import (
            incremental_since,
            commit_watermark,
            start_incremental_run,
        )

        run_started_at = start_incremental_run()
        if_modified_since = incremental_since(watermark_key)

    try:
        page = 1
        while True:
            frappe.logger().info(f"Fetching Xero Payments page {page}", "Xero Sync")

            params = {"page": page}
            if invoice_id:
                params["InvoiceID"] = invoice_id

            response = xero_request(
                "GET", "Payments", params=params, modified_since=if_modified_since
            )

            if not response or not response.get("Payments"):
                break

            payments = response["Payments"]
            if not payments:
                break

            for payment_data in payments:
                try:
                    process_xero_payment(payment_data, settings)
                except Exception as e:
                    log_xero_error(
                        message=f"Failed to process Xero Payment ID {payment_data.get('PaymentID')}",
                        xero_entity_id=payment_data.get("PaymentID"),
                        xero_entity_type="Payment",
                        error_details=frappe.get_traceback(),
                    )

            # Check if it was the last page
            if len(payments) < 100:
                break
            page += 1

        # Only advance the watermark after a fully successful FULL sweep — if an
        # exception aborted the loop, the next run re-fetches from the old
        # watermark so nothing is missed. Targeted (invoice_id) runs never touch
        # the watermark.
        if incremental:
            commit_watermark(watermark_key, run_started_at)
        log_xero_error(message="Finished syncing payments from Xero.", status="Info")

    except Exception as e:
        log_xero_error(
            message="Error during sync_payments_from_xero",
            error_details=frappe.get_traceback(),
        )


def retry_waiting_payments(limit=50):
    """Fetch again the payments that were skipped because their invoice was not ready.

    The incremental payments sweep only asks Xero for payments changed since its
    watermark, so a payment skipped while its invoice was missing or Draft is never
    offered again on its own. The warnings written by _log_payment_waiting are the
    backlog: each names the Xero invoice the payment is waiting for. For every such
    invoice this checks the local database first (no Xero call), and only when the
    invoice now exists and is submitted does it run the targeted fetch, which has no
    watermark and de-duplicates on PaymentID, so repeating it is safe.

    Bounded three ways so it can never turn into a full re-fetch: at most cputime         unlimited
filesize        unlimited
datasize        unlimited
stacksize       7MB
coredumpsize    0kB
addressspace    unlimited
memorylocked    unlimited
maxproc         2666
descriptors     1048576
    invoices per run, only warnings from the last WAITING_WINDOW_DAYS days, and each
    invoice is tried at most once every RETRY_COOLDOWN_SECONDS.
    """
    settings = get_xero_settings()
    if not settings or not settings.enable_xero_sync or not settings.get("sync_payments_from_xero"):
        return 0

    rows = frappe.get_all(
        "Xero Log",
        filters={
            "status": "Warning",
            "category": "Missing Prerequisites",
            "xero_entity_type": "Payment",
            "error_details": ("like", f"{WAITING_MARKER}%"),
            "timestamp": (">", add_to_date(now_datetime(), days=-WAITING_WINDOW_DAYS)),
        },
        fields=["xero_entity_id", "error_details"],
        order_by="timestamp desc",
        limit_page_length=5000,
    )

    waiting = {}  # xero invoice id -> payment ids still without a Payment Entry
    for row in rows:
        invoice_id = (row.error_details or "")[len(WAITING_MARKER):].strip()
        if invoice_id and row.xero_entity_id:
            waiting.setdefault(invoice_id, set()).add(row.xero_entity_id)

    cache = frappe.cache()
    retried = 0
    for invoice_id, payment_ids in waiting.items():
        if retried >= limit:
            break
        if all(
            frappe.db.exists("Payment Entry", {"xero_payment_id": pid, "docstatus": ("!=", 2)})
            for pid in payment_ids
        ):
            continue  # everything for this invoice has landed
        ready = any(
            frappe.db.get_value(dt, {"xero_invoice_id": invoice_id}, "docstatus") == 1
            for dt in ("Sales Invoice", "Purchase Invoice")
        )
        if not ready:
            continue
        key = f"xero_payment_retry:{invoice_id}"
        if cache.get_value(key):
            continue
        cache.set_value(key, 1, expires_in_sec=RETRY_COOLDOWN_SECONDS)
        try:
            sync_payments_from_xero(invoice_id=invoice_id)
            retried += 1
        except Exception:
            log_xero_error(
                message=f"Retrying waiting payments for Xero invoice {invoice_id} failed",
                xero_entity_id=invoice_id,
                xero_entity_type="Invoice",
                direction="Xero to ERPNext",
                error_details=frappe.get_traceback(),
            )
    return retried



WAITING_MARKER = "xero_invoice_id="
WAITING_WINDOW_DAYS = 30
RETRY_COOLDOWN_SECONDS = 6 * 60 * 60


def _log_payment_waiting(message, xero_payment_id, xero_invoice_id=None, **log_kwargs):
    """Record a payment that cannot post yet, at most once a day per payment.

    A payment that has to wait (its invoice is missing, still Draft or cancelled) is
    fetched again on every sweep. Logging it each time buried the dashboard under
    thousands of identical rows, so the same warning is only written once per 24 hours.
    """
    if frappe.db.exists(
        "Xero Log",
        {
            "xero_entity_id": xero_payment_id,
            "status": "Warning",
            "message": message,
            "timestamp": (">", add_to_date(now_datetime(), hours=-24)),
        },
    ):
        return
    log_xero_error(
        message=message,
        status="Warning",
        xero_entity_id=xero_payment_id,
        xero_entity_type="Payment",
        direction="Xero to ERPNext",
        category="Missing Prerequisites",
        # The log row is the durable backlog: retry_waiting_payments reads the invoice back from here.
        error_details=f"{WAITING_MARKER}{xero_invoice_id}" if xero_invoice_id else None,
        **log_kwargs,
    )


def process_xero_payment(xero_payment_data, settings):
    """Creates or updates an ERPNext Payment Entry from Xero payment data."""
    import json

    from .xero_invoices import parse_xero_date

    xero_payment_id = xero_payment_data.get("PaymentID")

    if not xero_payment_id:
        log_xero_error(
            message=f"Skipping Xero payment due to missing ID: {xero_payment_data}",
            status="Info",
        )
        return

    # --- Primary dedup: match by xero_payment_id ---
    # Cancelled entries keep their Xero ID but are not the live payment, so they are ignored.
    erpnext_doc_name = frappe.db.get_value(
        "Payment Entry",
        {"xero_payment_id": xero_payment_id, "docstatus": ("!=", 2)},
        "name",
    )

    # Get invoice information
    xero_invoice_id = xero_payment_data.get("Invoice", {}).get("InvoiceID")

    # --- Secondary dedup: scan xero_payment_data for this PaymentID ---
    # When ERPNext synced this PE outbound, the payment_id was stored inside
    # the JSON map on xero_payment_data, NOT on xero_payment_id (which only
    # holds the FIRST payment for multi-reference PEs). Without this check,
    # a multi-reference PE round-tripping through inbound creates duplicate
    # ERPNext Payment Entries for every reference past the first.
    if not erpnext_doc_name and xero_payment_id:
        candidates = frappe.db.sql(
            """
            SELECT name FROM `tabPayment Entry`
            WHERE xero_payment_data LIKE %(needle)s AND docstatus != 2
            LIMIT 1
            """,
            {"needle": f"%{xero_payment_id}%"},
            as_dict=True,
        )
        if candidates:
            erpnext_doc_name = candidates[0]["name"]
            # Backfill xero_payment_id for faster future lookups
            frappe.db.set_value(
                "Payment Entry",
                erpnext_doc_name,
                "xero_payment_id",
                xero_payment_id,
                update_modified=False,
            )
            commit_external_outcome()
            log_xero_error(
                message=(
                    f"Reattached Xero Payment {xero_payment_id} to existing "
                    f"Payment Entry {erpnext_doc_name} via xero_payment_data "
                    f"map (avoided duplicate)."
                ),
                status="Info",
                erpnext_doc_type="Payment Entry",
                erpnext_doc_name=erpnext_doc_name,
                xero_entity_id=xero_payment_id,
                xero_entity_type="Payment",
                direction="Xero to ERPNext",
                category="Duplicate Entity",
            )
            return  # Already linked, no further work needed

    if not xero_invoice_id:
        log_xero_error(
            message=f"Cannot sync payment from Xero: Payment has no linked invoice",
            status="Warning",
            xero_entity_id=xero_payment_id,
            xero_entity_type="Payment",
            direction="Xero to ERPNext",
            category="Missing Prerequisites",
        )
        return

    # Find corresponding ERPNext invoice
    invoice_doc = None
    invoice_doctype = None

    # Try Sales Invoice first
    invoice_name = frappe.db.get_value(
        "Sales Invoice", {"xero_invoice_id": xero_invoice_id, "docstatus": ("!=", 2)}, "name"
    )
    if invoice_name:
        invoice_doc = frappe.get_doc("Sales Invoice", invoice_name)
        invoice_doctype = "Sales Invoice"
    else:
        # Try Purchase Invoice
        invoice_name = frappe.db.get_value(
            "Purchase Invoice", {"xero_invoice_id": xero_invoice_id, "docstatus": ("!=", 2)}, "name"
        )
        if invoice_name:
            invoice_doc = frappe.get_doc("Purchase Invoice", invoice_name)
            invoice_doctype = "Purchase Invoice"

    if not invoice_doc:
        _log_payment_waiting(
            f"Cannot sync payment from Xero: Xero invoice {xero_invoice_id} has not been synced to ERPNext yet. "
            "Sync invoices first; the payment is picked up on a later run.",
            xero_payment_id,
            xero_invoice_id=xero_invoice_id,
        )
        return

    # A Payment Entry can only reference a submitted invoice. Inbound invoices stay Draft
    # unless auto-submit is on, so the payment waits for someone to submit the invoice.
    # That is an expected wait, not a failure: report it once, with the invoice named.
    if invoice_doc.docstatus != 1:
        state = _("Draft") if invoice_doc.docstatus == 0 else _("Cancelled")
        advice = (
            "Review and submit the invoice (or turn on Auto submit inbound in Xero Settings); "
            "the payment is picked up on a later run."
            if invoice_doc.docstatus == 0
            else "A cancelled invoice cannot take a payment."
        )
        _log_payment_waiting(
            f"Payment waiting: {invoice_doc.doctype} {invoice_doc.name} is {state} in ERPNext. {advice}",
            xero_payment_id,
            xero_invoice_id=xero_invoice_id,
            erpnext_doc_type=invoice_doc.doctype,
            erpnext_doc_name=invoice_doc.name,
        )
        return

    # Get account information
    xero_account_id = xero_payment_data.get("Account", {}).get("AccountID")
    if not xero_account_id:
        log_xero_error(
            message=f"Cannot sync payment from Xero: Payment has no bank account information",
            status="Warning",
            xero_entity_id=xero_payment_id,
            xero_entity_type="Payment",
            direction="Xero to ERPNext",
            category="Missing Prerequisites",
        )
        return

    # Find corresponding ERPNext account
    account = frappe.db.get_value(
        "Account", {"xero_account_id": xero_account_id}, "name"
    )
    if not account:
        log_xero_error(
            message=f"Cannot sync payment from Xero: The bank account used in Xero has not been synced to ERPNext. Please sync your Chart of Accounts first.",
            status="Warning",
            xero_entity_id=xero_payment_id,
            xero_entity_type="Payment",
            direction="Xero to ERPNext",
            category="Missing Prerequisites",
        )
        return

    # Verify account is a bank/cash account
    account_type = frappe.db.get_value("Account", account, "account_type")
    if account_type not in ["Bank", "Cash"]:
        log_xero_error(
            message=f"Cannot sync payment from Xero: The account '{account}' is not a Bank or Cash account (it's {account_type}). Please check your account mappings.",
            status="Warning",
            xero_entity_id=xero_payment_id,
            xero_entity_type="Payment",
            direction="Xero to ERPNext",
            category="Configuration Error",
        )
        return

    try:
        # Determine payment type based on invoice type
        payment_type = "Receive" if invoice_doctype == "Sales Invoice" else "Pay"
        party_type = "Customer" if invoice_doctype == "Sales Invoice" else "Supplier"

        # Calculate amounts
        payment_amount = flt(xero_payment_data.get("Amount", 0))

        # CR-5: Use the ACTUAL Xero payment date. parse_xero_date returns None
        # (and logs) on a bad/missing date; only then do we fall back to today.
        try:
            posting_date = parse_xero_date(xero_payment_data.get("Date"))
        except Exception as date_error:
            frappe.logger().warning(
                f"Failed to parse Xero payment date, using today: {date_error}"
            )
            posting_date = None
        if not posting_date:
            posting_date = getdate()

        # HI-9 (FX): Xero's payment Amount is denominated in the bank account's
        # currency. When that differs from the company currency, the PE is
        # multi-currency and ERPNext must compute the exchange gain/loss itself.
        # We surface this for manual review rather than silently assuming a
        # 1:1 rate. We deliberately do NOT hardcode received_amount = paid_amount
        # for cross-currency payments (see erpnext_data below).
        company_currency = None
        try:
            company_currency = frappe.get_cached_value(
                "Company", invoice_doc.company, "default_currency"
            )
        except Exception:
            company_currency = None
        is_multicurrency = bool(
            company_currency and invoice_doc.currency != company_currency
        )
        if is_multicurrency:
            log_xero_error(
                message=(
                    f"Multi-currency payment from Xero (PaymentID "
                    f"{xero_payment_id}) for {invoice_doctype} {invoice_name}: "
                    f"invoice currency {invoice_doc.currency} != company "
                    f"currency {company_currency}. ERPNext will compute the "
                    f"exchange gain/loss; Xero does not supply a separate "
                    f"payment FX rate here, so verify the applied rate."
                ),
                status="Warning",
                xero_entity_id=xero_payment_id,
                xero_entity_type="Payment",
                erpnext_doc_type="Payment Entry",
                direction="Xero to ERPNext",
                category="Validation Errors",
            )

        # Set paid_from and paid_to correctly based on payment type
        if payment_type == "Receive":  # Sales Invoice - receiving money
            paid_from = invoice_doc.debit_to  # Customer's receivable account
            paid_to = account  # Our bank account
        else:  # Pay - Purchase Invoice - paying money
            paid_from = account  # Our bank account
            paid_to = invoice_doc.credit_to  # Supplier's payable account

        # Map Xero Data to ERPNext Fields
        erpnext_data = {
            "payment_type": payment_type,
            "party_type": party_type,
            "party": invoice_doc.customer
            if invoice_doctype == "Sales Invoice"
            else invoice_doc.supplier,
            "posting_date": posting_date,
            "paid_amount": payment_amount,
            # HI-9: For single-currency payments paid == received. For
            # multi-currency, leave received_amount equal to the source amount
            # and let ERPNext recompute base_* via exchange rates / gain-loss on
            # validate; do NOT assume the two legs are numerically identical
            # across currencies. The Warning above flags these for review.
            "received_amount": payment_amount,
            "paid_from": paid_from,
            "paid_to": paid_to,
            "reference_no": xero_payment_data.get("Reference")
            or xero_payment_id[:8],  # Use payment ID if no reference
            "reference_date": posting_date,  # Set reference date to match posting date
            "remarks": f"Payment from Xero for {invoice_doctype} {invoice_name}",
            "xero_payment_id": xero_payment_id,
            # Seed the outbound idempotency map: this payment already exists in
            # Xero, so a later manual submit of this PE must skip the leg
            # instead of PUTting a duplicate payment (flags.ignore_xero_sync
            # does not survive beyond the inbound request).
            "xero_payment_data": json.dumps({xero_invoice_id: xero_payment_id}),
            "xero_sync_status": "Synced",
            "references": [
                {
                    "reference_doctype": invoice_doctype,
                    "reference_name": invoice_name,
                    "allocated_amount": payment_amount,
                }
            ],
        }

        # --- Tertiary dedup: invoice + amount match ---
        # If we still have no ERPNext PE matched (neither by xero_payment_id
        # nor by xero_payment_data scan), try to find a submitted PE that is
        # already allocated to this invoice for this exact amount. This
        # catches the case where ERPNext synced the payment outbound, Xero
        # accepted it, but the local DB write failed before storing the
        # PaymentID. Without this, inbound creates a duplicate ERPNext PE.
        if not erpnext_doc_name:
            candidates = frappe.db.sql(
                """
                SELECT pe.name
                FROM `tabPayment Entry` pe
                INNER JOIN `tabPayment Entry Reference` per
                    ON per.parent = pe.name
                WHERE pe.docstatus = 1
                  AND per.reference_doctype = %(inv_dt)s
                  AND per.reference_name = %(inv_name)s
                  AND ABS(per.allocated_amount - %(amt)s) < 0.01
                  AND (pe.xero_payment_id IS NULL OR pe.xero_payment_id = '')
                LIMIT 1
                """,
                {
                    "inv_dt": invoice_doctype,
                    "inv_name": invoice_name,
                    "amt": payment_amount,
                },
                as_dict=True,
            )
            if candidates:
                matched = candidates[0]["name"]
                # Attach Xero IDs to the existing PE without modifying it
                # (it is submitted; only set_value on tracking fields).
                frappe.db.set_value(
                    "Payment Entry",
                    matched,
                    {
                        "xero_payment_id": xero_payment_id,
                        "xero_sync_status": "Synced",
                        "xero_last_sync": now(),
                    },
                    update_modified=False,
                )
                commit_external_outcome()
                log_xero_error(
                    message=(
                        f"Linked Xero Payment {xero_payment_id} to existing "
                        f"submitted Payment Entry {matched} (matched on "
                        f"{invoice_doctype} {invoice_name} + amount "
                        f"{payment_amount}). Avoided creating duplicate."
                    ),
                    status="Info",
                    erpnext_doc_type="Payment Entry",
                    erpnext_doc_name=matched,
                    xero_entity_id=xero_payment_id,
                    xero_entity_type="Payment",
                    direction="Xero to ERPNext",
                    category="Duplicate Entity",
                )
                return

        if erpnext_doc_name:
            # Check if existing payment is submitted
            existing_doc = frappe.get_doc("Payment Entry", erpnext_doc_name)
            if existing_doc.docstatus == 1:
                # An earlier attempt may have failed (for example before the fiscal year existed)
                # and left the status on Error; the document is posted now, so say so.
                if existing_doc.get("xero_sync_status") != "Synced":
                    frappe.db.set_value(
                        "Payment Entry", erpnext_doc_name, "xero_sync_status", "Synced",
                        update_modified=False,
                    )
                    commit_checkpoint()
                # Cannot modify submitted document - log and skip
                log_xero_error(
                    message=f"Cannot update Payment Entry {erpnext_doc_name}: Document is already submitted. Skipping update.",
                    status="Info",
                    erpnext_doc_type="Payment Entry",
                    erpnext_doc_name=erpnext_doc_name,
                    xero_entity_id=xero_payment_id,
                    xero_entity_type="Payment",
                    direction="Xero to ERPNext",
                )
                return

            # Update existing draft payment
            existing_doc.update(erpnext_data)
            existing_doc.save(ignore_permissions=True)
            log_message = f"Updated Payment Entry {erpnext_doc_name} from Xero Payment {xero_payment_id}"
        else:
            # Create new payment
            doc = frappe.new_doc("Payment Entry")
            doc.update(erpnext_data)
            doc.insert(ignore_permissions=True)
            erpnext_doc_name = doc.name

            # HI-4: mark this inbound-created Payment Entry so its on_submit hook
            # does not bounce the payment back out to Xero (echo loop / duplicate).
            doc.flags.ignore_xero_sync = True

            # Auto-submit if configured
            if settings.get("auto_submit_payment_entries"):
                doc.submit()
                log_message = f"Created and submitted Payment Entry {erpnext_doc_name} from Xero Payment {xero_payment_id}"
            else:
                log_message = f"Created Payment Entry {erpnext_doc_name} from Xero Payment {xero_payment_id} (Draft - please review and submit)"

        frappe.db.set_value(
            "Payment Entry", erpnext_doc_name, "xero_sync_status", "Synced", update_modified=False
        )
        commit_checkpoint()
        log_xero_error(
            message=log_message,
            status="Success",
            erpnext_doc_type="Payment Entry",
            erpnext_doc_name=erpnext_doc_name,
            xero_entity_id=xero_payment_id,
            xero_entity_type="Payment",
            direction="Xero to ERPNext",
        )

    except Exception as e:
        from ..utils.logging import is_already_exists_error

        error_traceback = frappe.get_traceback()

        if is_already_exists_error(str(e), error_traceback):
            if erpnext_doc_name:
                frappe.db.set_value(
                    "Payment Entry",
                    erpnext_doc_name,
                    "xero_sync_status",
                    "Synced",
                    update_modified=False,
                )
                commit_error_state()

            log_xero_error(
                message=f"Xero Payment {xero_payment_id} already exists in ERPNext as {erpnext_doc_name or 'submitted document'}. Skipping update.",
                status="Info",
                category="Duplicate Entity",
                erpnext_doc_type="Payment Entry",
                erpnext_doc_name=erpnext_doc_name,
                xero_entity_id=xero_payment_id,
                xero_entity_type="Payment",
                direction="Xero to ERPNext",
            )
        else:
            sync_status = "Error"
            if erpnext_doc_name:
                frappe.db.set_value(
                    "Payment Entry",
                    erpnext_doc_name,
                    "xero_sync_status",
                    sync_status,
                    update_modified=False,
                )
                commit_error_state()

            # Create user-friendly error message
            error_str = str(e)
            user_friendly_message = f"Failed to sync payment from Xero: {error_str}"

            # Provide specific guidance for common errors
            if "paid_from" in error_str.lower() or "paid_to" in error_str.lower():
                user_friendly_message = "Failed to sync payment from Xero: There's an issue with the bank account configuration. Please check that your bank accounts are properly mapped in Xero Settings."
            elif (
                "party" in error_str.lower()
                or "customer" in error_str.lower()
                or "supplier" in error_str.lower()
            ):
                user_friendly_message = "Failed to sync payment from Xero: The customer or supplier linked to this payment may not be synced properly. Please sync contacts first."
            elif "reference" in error_str.lower():
                user_friendly_message = "Failed to sync payment from Xero: There's an issue with the payment reference information."
            elif "outstanding" in error_str.lower():
                user_friendly_message = "Failed to sync payment from Xero: The payment amount exceeds the outstanding amount on the invoice."

            log_xero_error(
                message=user_friendly_message,
                erpnext_doc_type="Payment Entry",
                erpnext_doc_name=erpnext_doc_name,
                xero_entity_id=xero_payment_id,
                xero_entity_type="Payment",
                direction="Xero to ERPNext",
                error_details=error_traceback,
                category="Sync Error",
            )


@frappe.whitelist(methods=["POST"])
def reconcile_payments(party=None, party_type=None, from_date=None, to_date=None):
    """
    Reconcile payments between ERPNext and Xero for a specific party or date range.

    Args:
        party: ERPNext party name (Customer/Supplier)
        party_type: "Customer" or "Supplier"
        from_date: Start date for reconciliation
        to_date: End date for reconciliation
    """
    require_xero_manager()
    settings = get_xero_settings()
    if not settings.enable_xero_sync:
        frappe.throw("Xero sync is not enabled.")

    try:
        # Sync payments from Xero
        sync_payments_from_xero()

        # Get ERPNext payments for comparison
        filters = {"docstatus": 1}

        if party and party_type:
            filters["party"] = party
            filters["party_type"] = party_type

        if from_date:
            filters["posting_date"] = [">=", from_date]
        if to_date:
            if "posting_date" in filters:
                filters["posting_date"] = ["between", [from_date, to_date]]
            else:
                filters["posting_date"] = ["<=", to_date]

        erpnext_payments = frappe.get_all(
            "Payment Entry",
            filters=filters,
            fields=[
                "name",
                "posting_date",
                "paid_amount",
                "party",
                "party_type",
                "reference_no",
                "xero_payment_id",
            ],
        )

        # Create reconciliation report
        reconciliation_data = {
            "party": party,
            "party_type": party_type,
            "from_date": from_date,
            "to_date": to_date,
            "total_erpnext_payments": len(erpnext_payments),
            "synced_payments": len([p for p in erpnext_payments if p.xero_payment_id]),
            "unsynced_payments": len(
                [p for p in erpnext_payments if not p.xero_payment_id]
            ),
        }

        frappe.msgprint(
            f"Payment reconciliation completed. {reconciliation_data['synced_payments']} payments synced, {reconciliation_data['unsynced_payments']} unsynced."
        )

        return reconciliation_data

    except Exception as e:
        log_xero_error(
            message=f"Error during payment reconciliation",
            error_details=frappe.get_traceback(),
        )
        frappe.throw(f"Payment reconciliation failed: {str(e)}")
