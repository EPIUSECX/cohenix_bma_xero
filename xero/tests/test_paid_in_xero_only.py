# Copyright (c) 2024, EPI-USE Global Services and contributors
# For license information, please see license.txt

"""An invoice paid in Xero must not read Paid in ERPNext when no Payment Entry
was posted, or the open receivable is hidden behind the status."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from xero.api import xero_invoices

PAID_XERO_INVOICE = {"InvoiceID": "XERO-INV-1", "Status": "PAID", "AmountDue": 0}


def _invoice_doc():
    return SimpleNamespace(
        doctype="Sales Invoice",
        name="SINV-TEST-0001",
        status="Unpaid",
        outstanding_amount=100.0,
        db_set=MagicMock(),
    )


def _settings(create_payment_entry_on_sync=0, default_bank_account=None):
    return SimpleNamespace(
        enable_xero_sync=1,
        sync_payments=1,
        create_payment_entry_on_sync=create_payment_entry_on_sync,
        default_bank_account=default_bank_account,
    )


class TestPaidInXeroOnly(unittest.TestCase):
    def test_payment_entry_off_keeps_status_and_logs_warning(self):
        doc = _invoice_doc()
        with patch.object(xero_invoices, "log_xero_error") as log:
            xero_invoices.create_payment_entry_for_xero_payment(
                doc, PAID_XERO_INVOICE, _settings()
            )
        doc.db_set.assert_not_called()
        self.assertEqual(log.call_args.kwargs["status"], "Warning")
        self.assertEqual(log.call_args.kwargs["erpnext_doc_name"], doc.name)

    def test_missing_bank_account_keeps_status(self):
        doc = _invoice_doc()
        settings = _settings(create_payment_entry_on_sync=1)
        with patch.object(xero_invoices, "log_xero_error"):
            xero_invoices.create_payment_entry_for_xero_payment(
                doc, PAID_XERO_INVOICE, settings
            )
        doc.db_set.assert_not_called()

    def test_scheduled_check_keeps_status_when_payment_entry_off(self):
        doc = _invoice_doc()
        linked = SimpleNamespace(
            name=doc.name, xero_invoice_id="XERO-INV-1", outstanding_amount=100.0
        )
        with (
            patch.object(xero_invoices, "get_xero_settings", return_value=_settings()),
            patch.object(
                xero_invoices.frappe,
                "get_all",
                side_effect=lambda doctype, **kw: (
                    [linked] if doctype == "Sales Invoice" else []
                ),
            ),
            patch.object(
                xero_invoices,
                "xero_request",
                return_value={"Invoices": [PAID_XERO_INVOICE]},
            ),
            patch.object(xero_invoices.frappe, "get_doc", return_value=doc),
            patch.object(xero_invoices, "log_xero_error") as log,
        ):
            xero_invoices.check_invoice_payments()

        doc.db_set.assert_not_called()
        statuses = [call.kwargs.get("status") for call in log.call_args_list]
        self.assertIn("Warning", statuses)
