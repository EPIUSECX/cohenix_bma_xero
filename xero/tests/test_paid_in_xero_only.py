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
