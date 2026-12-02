"""Scheduled jobs for re_core (wired in hooks.scheduler_events)."""

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, nowdate


# ------------------------------------------------------------------ invoicing

def invoice_due_installments():
    """Create Sales Invoices for Pending installments due within the lead window."""
    settings = frappe.get_single("Property Settings")
    if not settings.rent_item:
        from thinknxg_estate.core.install import ensure_rent_item
        if not ensure_rent_item():
            frappe.log_error(title="thinkNXG Estate: rent invoicing skipped",
                             message="Set a Rent Item in Property Settings (setup wizard not completed?).")
            return
        settings.reload()
    horizon = add_days(nowdate(), int(settings.invoice_lead_days or 7))
    rows = frappe.db.sql(
        """
        SELECT ri.name, ri.parent, ri.due_date, ri.amount, rs.lease_contract
        FROM `tabRent Installment` ri
        JOIN `tabRent Schedule` rs ON rs.name = ri.parent
        WHERE ri.status = 'Pending' AND ri.due_date <= %s AND rs.status = 'Active'
        """, horizon, as_dict=True)

    for row in rows:
        try:
            _invoice_installment(row, settings)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title="re_core: installment invoicing failed",
                             message=f"Installment {row.name} / lease {row.lease_contract}")


def set_company_currency(si, company):
	"""Invoice in the company currency with a selling price list in that currency, so a site
	whose default price list is in another currency does not demand an exchange rate."""
	currency = frappe.db.get_value("Company", company, "default_currency")
	pl = frappe.db.get_value("Price List", {"currency": currency, "selling": 1, "enabled": 1}, "name")
	si.currency = currency
	si.conversion_rate = 1
	if pl:
		si.selling_price_list = pl
		si.price_list_currency = currency
		si.plc_conversion_rate = 1


def _rent_invoice_doc(row, lease, settings, posting_date=None):
	"""Unsaved rent Sales Invoice for one installment (shared with the termination preview)."""
	customer = frappe.db.get_value("Tenant", lease.tenant, "customer")
	si = frappe.new_doc("Sales Invoice")
	si.customer = customer
	si.company = lease.company
	set_company_currency(si, lease.company)
	if posting_date:
		si.set_posting_time = 1
		si.posting_date = getdate(posting_date)
	si.due_date = max(getdate(row.due_date), getdate(posting_date or nowdate()))
	si.append("items", {
		"item_code": settings.rent_item,
		"item_name": _("Rent installment {0}").format(row.due_date),
		"description": _("Lease {0} — installment due {1}").format(lease.name, row.due_date),
		"qty": 1,
		"rate": flt(row.amount),
		"item_tax_template": _dominant_tax_template(lease),
	})
	return si


def _invoice_installment(row, settings, posting_date=None, allow_status=("Active", "Expiring")):
	lease = frappe.get_doc("Lease Contract", row.lease_contract)
	if lease.status not in allow_status:
		return
	if not frappe.db.get_value("Tenant", lease.tenant, "customer"):
		return
	si = _rent_invoice_doc(row, lease, settings, posting_date)
	si.insert(ignore_permissions=True)
	si.submit()
	frappe.db.set_value("Rent Installment", row.name,
	                    {"sales_invoice": si.name, "status": "Invoiced"})
	return si


def _dominant_tax_template(lease):
    """Use the tax template of the largest charge row (Oman residential rent: blank = exempt)."""
    best, template = 0, None
    for charge in lease.charges:
        if flt(charge.amount) > best:
            best, template = flt(charge.amount), charge.item_tax_template
    return template


def mark_overdue_installments():
    grace = int(frappe.db.get_single_value("Property Settings", "overdue_grace_days") or 0)
    cutoff = add_days(nowdate(), -grace)
    for row in frappe.get_all("Rent Installment",
                              filters={"status": ["in", ["Pending", "Invoiced"]],
                                       "due_date": ["<", cutoff]},
                              fields=["name", "parent"]):
        frappe.db.set_value("Rent Installment", row.name, "status", "Overdue")


# ------------------------------------------------------------------ lease expiry

def lease_expiry_pipeline():
    from thinknxg_estate.core import lease_renewal

    settings = frappe.get_single("Property Settings")
    today = getdate(nowdate())

    # renewals whose start date has arrived take over from the lease they renew
    lease_renewal.activate_renewals(today)

    # Active -> Expiring
    flag_from = add_days(today, int(settings.expiring_flag_days or 90))
    for name in frappe.get_all("Lease Contract",
                               filters={"docstatus": 1, "status": "Active",
                                        "end_date": ["<=", flag_from]},
                               pluck="name"):
        frappe.db.set_value("Lease Contract", name, "status", "Expiring")

    # Renewal ToDo
    todo_from = add_days(today, int(settings.renewal_todo_days or 60))
    for lease in frappe.get_all("Lease Contract",
                                filters={"docstatus": 1, "status": "Expiring",
                                         "end_date": ["<=", todo_from], "renewed_to": ["is", "not set"]},
                                fields=["name", "tenant_name", "end_date", "owner"]):
        if not frappe.db.exists("ToDo", {"reference_type": "Lease Contract",
                                         "reference_name": lease.name, "status": "Open"}):
            frappe.get_doc({
                "doctype": "ToDo",
                "reference_type": "Lease Contract",
                "reference_name": lease.name,
                "allocated_to": lease.owner,
                "date": lease.end_date,
                "description": _("Renewal follow-up: lease {0} ({1}) ends {2}. Open the lease and use Renew.").format(
                    lease.name, lease.tenant_name, lease.end_date),
            }).insert(ignore_permissions=True)

    # Expiring -> Expired, free the unit
    for lease in frappe.get_all("Lease Contract",
                                filters={"docstatus": 1,
                                         "status": ["in", ["Active", "Expiring"]],
                                         "end_date": ["<", today]},
                                fields=["name", "unit", "property"]):
        successor = lease_renewal.pending_successor(lease.name)
        if successor:
            # a renewal is submitted but has not started yet: the lease is Renewed, the unit waits for it
            frappe.db.set_value("Lease Contract", lease.name, "status", "Renewed")
            if lease.unit:
                frappe.db.set_value("Unit", lease.unit, {"status": "Reserved", "current_lease": None})
            continue
        frappe.db.set_value("Lease Contract", lease.name, "status", "Expired")
        if lease.unit:
            frappe.db.set_value("Unit", lease.unit, {"status": "Vacant", "current_lease": None})
        else:
            frappe.db.set_value("Property", lease.property, "current_lease", None)


# ------------------------------------------------------------------ document expiry

def _re_manager_users():
    return [u for u in frappe.get_all(
        "Has Role", filters={"role": "RE Manager", "parenttype": "User"}, pluck="parent")
        if frappe.db.get_value("User", u, "enabled")]


def document_expiry_alerts():
    """Warn RE Managers 60 and 30 days before a Tenant KYC Document or
    Property Document expires (Ejari, trade licenses, ID documents, etc.),
    so renewals happen before a compliance gap opens up.
    """
    users = _re_manager_users()
    if not users:
        return

    for warn_days in (60, 30):
        target = add_days(nowdate(), warn_days)

        kyc_rows = frappe.db.sql(
            """
            SELECT tkd.name, tkd.id_type, tkd.id_number, tkd.expiry_date, tkd.parent AS tenant
            FROM `tabTenant KYC Document` tkd
            WHERE tkd.expiry_date = %s
            """, target, as_dict=True)
        for row in kyc_rows:
            tenant_name = frappe.db.get_value("Tenant", row.tenant, "tenant_name") or row.tenant
            _notify_document_expiry(
                users, "Tenant", row.tenant,
                _("{0} ({1}) for tenant {2} expires in {3} days ({4})").format(
                    row.id_type or _("KYC document"), row.id_number or row.name,
                    tenant_name, warn_days, row.expiry_date))

        prop_rows = frappe.get_all(
            "Property Document",
            filters={"expiry_date": target},
            fields=["name", "property", "document_type", "expiry_date"])
        for row in prop_rows:
            property_name = frappe.db.get_value("Property", row.property, "property_name") or row.property
            _notify_document_expiry(
                users, "Property Document", row.name,
                _("{0} for property {1} expires in {2} days ({3})").format(
                    row.document_type or _("Document"), property_name, warn_days, row.expiry_date))


def _notify_document_expiry(users, document_type, document_name, subject):
    for user in users:
        frappe.get_doc({
            "doctype": "Notification Log",
            "for_user": user,
            "type": "Alert",
            "document_type": document_type,
            "document_name": document_name,
            "subject": subject,
        }).insert(ignore_permissions=True)


# ------------------------------------------------------------------ PDCs

def pdc_deposit_reminders():
    horizon = add_days(nowdate(), 3)
    due = frappe.get_all("Post Dated Cheque",
                         filters={"docstatus": 1, "status": "Received",
                                  "cheque_date": ["<=", horizon]},
                         fields=["name", "cheque_no", "tenant", "amount", "cheque_date"])
    if not due:
        return
    users = [u for u in frappe.get_all(
        "Has Role", filters={"role": "Accounts User", "parenttype": "User"}, pluck="parent")
        if frappe.db.get_value("User", u, "enabled")]
    for pdc in due:
        for user in users:
            frappe.get_doc({
                "doctype": "Notification Log",
                "for_user": user,
                "type": "Alert",
                "document_type": "Post Dated Cheque",
                "document_name": pdc.name,
                "subject": _("PDC {0} ({1}) due for deposit on {2}").format(
                    pdc.cheque_no, pdc.tenant, pdc.cheque_date),
            }).insert(ignore_permissions=True)
