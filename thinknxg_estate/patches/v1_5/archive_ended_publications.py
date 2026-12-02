# Copyright (c) 2026, Kreatao and contributors
# For license information, please see license.txt

import frappe


def execute():
	"""Publications whose marketplace listing ended (Sold / Rented) were shown as Unpublished or Not Published.
	They are history now: mark them Archived so the record can be offered again as a new listing."""
	if not frappe.db.has_column("Marketplace Publication", "marketplace_status"):
		return
	frappe.db.sql("""UPDATE `tabMarketplace Publication` SET status = 'Archived', auto_sync = 0
	                 WHERE marketplace_status = 'Archived' AND status != 'Archived'""")
