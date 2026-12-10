# Copyright (c) 2024, EPI-USE Global Services and contributors
# For license information, please see license.txt

"""The Xero manager role comes from the DocType permissions, since Frappe
never syncs a role folder or a fixtures hook without a fixtures folder."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from xero.patches import drop_xero_mapping_settings
from xero.utils.xero_client import XERO_MANAGER_ROLES

ROLE = "Xero Integration Manager"


class TestManagerRole(IntegrationTestCase):
    def test_role_exists_after_install(self):
        self.assertIn(ROLE, XERO_MANAGER_ROLES)
        self.assertTrue(frappe.db.exists("Role", ROLE))

    def test_role_can_open_settings_and_logs(self):
        for doctype in ("Xero Settings", "Xero Log"):
            roles = {p.role for p in frappe.get_meta(doctype).permissions if p.read}
            self.assertIn(ROLE, roles, doctype)


class TestDropMappingSettingsPatch(IntegrationTestCase):
    def test_leaves_a_doctype_another_app_owns(self):
        with (
            patch.object(frappe.db, "get_value", return_value="Accounting Integration"),
            patch.object(frappe, "delete_doc_if_exists") as delete,
        ):
            drop_xero_mapping_settings.execute()
        delete.assert_not_called()

    def test_removes_the_record_and_table_this_app_owns(self):
        if frappe.db.exists("DocType", "Xero Mapping Settings"):
            self.skipTest(
                "another app owns a Xero Mapping Settings DocType on this site"
            )
        frappe.get_doc(
            {
                "doctype": "DocType",
                "name": "Xero Mapping Settings",
                "module": "Xero",
                "custom": 1,
                "fields": [{"fieldname": "note", "fieldtype": "Data", "label": "Note"}],
                "permissions": [{"role": "System Manager", "read": 1}],
            }
        ).insert()
        # Creating the table commits, so the class rollback cannot undo a failed run.
        self.addCleanup(self.remove_mapping_settings)
        self.assertTrue(frappe.db.table_exists("Xero Mapping Settings"))
        drop_xero_mapping_settings.execute()
        self.assertFalse(frappe.db.exists("DocType", "Xero Mapping Settings"))
        self.assertFalse(frappe.db.table_exists("Xero Mapping Settings"))

    @staticmethod
    def remove_mapping_settings():
        frappe.delete_doc_if_exists("DocType", "Xero Mapping Settings", force=True)
        frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabXero Mapping Settings`")

    def test_doctype_is_gone_after_migrate(self):
        self.assertNotEqual(
            frappe.db.get_value("DocType", "Xero Mapping Settings", "module"), "Xero"
        )
