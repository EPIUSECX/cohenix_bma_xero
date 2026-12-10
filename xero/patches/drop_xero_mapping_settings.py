import frappe

DOCTYPE = "Xero Mapping Settings"


def execute():
    """Remove the malformed Xero Mapping Settings DocType.

    Its JSON held the fields inside field_order and had no fields key, so the
    DocType never had a field. The mappings live on Xero Settings.

    bma_integrations ships a DocType with the same name and takes it over on a
    site that moves to it, so only the record this app's module owns is removed.
    """
    if frappe.db.get_value("DocType", DOCTYPE, "module") != "Xero":
        return
    frappe.delete_doc_if_exists("DocType", DOCTYPE, force=True)
    # delete_doc leaves the table behind. The name is a constant.
    frappe.db.sql_ddl(f"DROP TABLE IF EXISTS `tab{DOCTYPE}`")
