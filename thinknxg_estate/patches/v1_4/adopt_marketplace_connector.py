"""Sites that ran the separate thinkNXG Estate Marketplace Connector app keep their data.

The connector is now the Estate Marketplace module of this app. Its DocTypes move to the new module
(publications, lead links and settings stay), and the two Custom Fields it added on RE Lead are dropped
because RE Lead now has those fields itself (same names, same columns, so values are kept)."""

import frappe

OLD_MODULE = "Estate Marketplace Connector"
NEW_MODULE = "Estate Marketplace"


def execute():
	if frappe.db.exists("Module Def", OLD_MODULE):
		if not frappe.db.exists("Module Def", NEW_MODULE):
			frappe.get_doc({"doctype": "Module Def", "module_name": NEW_MODULE,
			                "app_name": "thinknxg_estate"}).insert(ignore_permissions=True)
		frappe.db.sql("UPDATE `tabDocType` SET module = %s WHERE module = %s", (NEW_MODULE, OLD_MODULE))
		frappe.db.delete("Module Def", {"name": OLD_MODULE})
	for fieldname in ("marketplace_section", "marketplace_lead_uid", "marketplace_listing_url"):
		frappe.db.delete("Custom Field", {"dt": "RE Lead", "fieldname": fieldname})
	frappe.clear_cache(doctype="RE Lead")
