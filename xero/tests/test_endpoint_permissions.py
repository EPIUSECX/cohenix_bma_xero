# Copyright (c) 2024, EPI-USE Global Services and contributors
# For license information, please see license.txt

"""Xero endpoints that change data refuse a user without a Xero manager role,
and doc-event handlers are not reachable over HTTP at all."""

import frappe
from frappe.tests import IntegrationTestCase

from xero.api.xero_accounts import enqueue_sync_account
from xero.api.xero_contacts import enqueue_sync_contact
from xero.api.xero_payments import reconcile_payments
from xero.tasks import purge_resolved_logs
from xero.xero.page.xero_sync_dashboard.xero_sync_dashboard import trigger_manual_sync

NO_ROLE_USER = "xero-no-role@example.com"


class TestEndpointPermissions(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not frappe.db.exists("User", NO_ROLE_USER):
            frappe.get_doc(
                doctype="User",
                email=NO_ROLE_USER,
                first_name="Xero No Role",
                send_welcome_email=0,
            ).insert(ignore_permissions=True)

    def test_user_without_role_cannot_purge_logs(self):
        with self.set_user(NO_ROLE_USER):
            self.assertRaises(frappe.PermissionError, purge_resolved_logs)

    def test_user_without_role_cannot_reconcile_payments(self):
        with self.set_user(NO_ROLE_USER):
            self.assertRaises(frappe.PermissionError, reconcile_payments)

    def test_guarded_endpoints_accept_post_only(self):
        for fn in (purge_resolved_logs, reconcile_payments, trigger_manual_sync):
            methods = frappe.allowed_http_methods_for_whitelisted_func.get(fn)
            self.assertEqual(list(methods or []), ["POST"], fn.__name__)

    def test_doc_event_handlers_are_not_whitelisted(self):
        for fn in (enqueue_sync_contact, enqueue_sync_account):
            self.assertNotIn(fn, frappe.whitelisted, fn.__name__)
