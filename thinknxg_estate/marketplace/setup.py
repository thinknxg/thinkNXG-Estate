"""Marketplace lead source and connector defaults. Runs after install and on every migrate."""

import frappe

SOURCE = "thinkNXG Marketplace"


def after_install():
	if frappe.db.exists("DocType", "Lead Source RE") and not frappe.db.exists("Lead Source RE", SOURCE):
		frappe.get_doc({"doctype": "Lead Source RE", "source_name": SOURCE}).insert(ignore_permissions=True)
	s = frappe.get_single("Marketplace Connector Settings")
	if not s.lead_source and frappe.db.exists("Lead Source RE", SOURCE):
		s.lead_source = SOURCE
		s.flags.ignore_permissions = True
		s.save(ignore_permissions=True)
