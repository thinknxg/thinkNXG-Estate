"""Lease renewal: a Renew action that drafts the next lease from the current one.

* The renewal is an ordinary Draft Lease Contract linked both ways (renewed_from / renewed_to),
  so submitting it still generates the rent schedule and security deposit as before.
* Rent increase applies to the annualised amount of the "Rent" charge rows (percent, or a fixed
  annual amount shared in proportion to the rent rows). Other charges keep their annual rate.
  Charge amounts on a lease are term totals, so every row is re-based on the new term length.
* The old lease keeps running (and invoicing) until its own end date; it becomes Renewed when
  the renewal takes over (see ``activate_renewals``, run by the daily expiry pipeline).
* A deposit that is still held can be carried over to the new lease instead of collecting a new
  one. It is only carried over unchanged: the new deposit amount must equal the held balance.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_months, flt, getdate, nowdate

from thinknxg_estate.core.charge_utils import lease_months

RENEWABLE = ("Active", "Expiring", "Expired")
DEPOSIT_CARRYABLE = ("Held", "Partially Refunded")


def deposit_source(old):
    """The old lease's deposit if it can still be carried over, else None."""
    from thinknxg_estate.core.lease_settlement import deposit_balance

    if not old.security_deposit:
        return None
    d = frappe.db.get_value("Security Deposit", old.security_deposit, ["docstatus", "status"], as_dict=True)
    if not d or d.docstatus != 1 or d.status not in DEPOSIT_CARRYABLE:
        return None
    return old.security_deposit if deposit_balance(old.security_deposit) > 0 else None


def existing_renewal(old_name):
    """A live (draft or submitted) renewal of this lease, if any."""
    return frappe.db.get_value("Lease Contract", {"renewed_from": old_name, "docstatus": ["<", 2]}, "name")


def check_renewable(old):
    if old.docstatus != 1:
        frappe.throw(_("Only a submitted lease can be renewed."))
    if old.status not in RENEWABLE:
        frappe.throw(_("Lease {0} is {1} and cannot be renewed; only Active, Expiring or Expired leases can.")
                     .format(old.name, old.status))
    other = existing_renewal(old.name)
    if other:
        frappe.throw(_("Lease {0} already has a renewal ({1}). Open it instead of creating another.")
                     .format(old.name, other))


def _defaults(old, start_date, end_date):
    start = getdate(start_date) if start_date else getdate(add_days(old.end_date, 1))
    if end_date:
        end = getdate(end_date)
    else:
        end = getdate(add_days(add_months(start, lease_months(old.start_date, old.end_date)), -1))
    if start <= getdate(old.end_date):
        frappe.throw(_("The renewal must start after the current lease ends ({0}).").format(old.end_date))
    if end <= start:
        frappe.throw(_("The renewal End Date must be after its Start Date."))
    return start, end


def build_renewal_terms(old, start_date=None, end_date=None, increase_type=None, increase_value=0,
                        security_deposit_amount=None, carry_over_deposit=1):
    """Everything the renewal will contain, calculated server-side (used by preview and create)."""
    start, end = _defaults(old, start_date, end_date)
    old_years = flt(lease_months(old.start_date, old.end_date)) / 12
    new_years = flt(lease_months(start, end)) / 12
    value = flt(increase_value)
    increase_type = (increase_type or "").strip() or None
    if increase_type not in (None, "Percent", "Amount"):
        frappe.throw(_("Rent increase must be a Percent or an Amount."))
    if increase_type == "Percent" and value <= -100:
        frappe.throw(_("A rent decrease cannot be 100% or more."))

    rows = []
    for c in old.charges:
        annual = flt(c.amount) / old_years if old_years else flt(c.amount)
        rows.append({"charge_type": c.charge_type, "description": c.description,
                     "item_tax_template": c.item_tax_template, "annual_old": annual})
    rent_annual_old = flt(sum(r["annual_old"] for r in rows if r["charge_type"] == "Rent"), 3)
    if increase_type and value and not rent_annual_old:
        frappe.throw(_("This lease has no Rent charge row, so there is no rent to increase."))

    for r in rows:
        r["annual_new"] = r["annual_old"]
        if r["charge_type"] == "Rent" and increase_type and value:
            if increase_type == "Percent":
                r["annual_new"] = r["annual_old"] * (1 + value / 100.0)
            else:
                r["annual_new"] = r["annual_old"] + value * (r["annual_old"] / rent_annual_old)
        r["amount"] = flt(r["annual_new"] * new_years, 3)
    rent_annual_new = flt(sum(r["annual_new"] for r in rows if r["charge_type"] == "Rent"), 3)
    if rent_annual_old and rent_annual_new <= 0:
        frappe.throw(_("The renewed rent must be greater than zero."))
    increase_amount = flt(rent_annual_new - rent_annual_old, 3)
    increase_percent = flt(increase_amount / rent_annual_old * 100, 2) if rent_annual_old else 0.0

    source = deposit_source(old)
    balance = 0.0
    if source:
        from thinknxg_estate.core.lease_settlement import deposit_balance
        balance = deposit_balance(source)
    carry = 1 if (carry_over_deposit not in (0, "0", False, None, "") and source) else 0
    deposit = flt(security_deposit_amount) if security_deposit_amount not in (None, "") else (
        balance if carry else flt(old.security_deposit_amount))
    if carry and abs(deposit - balance) > 0.0005:
        frappe.throw(_("The security deposit held for {0} is {1}. Carrying it over keeps that amount, so set the "
                       "new deposit to {1}, or untick Carry Over to collect a new deposit (the old one then stays "
                       "held for refund).").format(old.name, balance))

    total = flt(sum(r["amount"] for r in rows), 3)
    return {
        "lease": old.name, "tenant": old.tenant, "tenant_name": old.tenant_name,
        "unit": old.unit, "property": old.property,
        "old_start_date": str(old.start_date), "old_end_date": str(old.end_date),
        "start_date": str(start), "end_date": str(end), "duration_months": lease_months(start, end),
        "previous_annual_rent": rent_annual_old, "annual_rent": rent_annual_new,
        "increase_amount": increase_amount, "increase_percent": increase_percent,
        "previous_contract_value": flt(old.total_contract_value, 3), "total_contract_value": total,
        "charges": [{"charge_type": r["charge_type"], "description": r["description"], "amount": r["amount"],
                     "item_tax_template": r["item_tax_template"]} for r in rows],
        "currency": frappe.db.get_value("Company", old.company, "default_currency"),
        "deposit": {"amount": deposit, "held_balance": balance, "held_deposit": source,
                    "carry_over": carry, "carry_possible": 1 if source else 0,
                    "previous_amount": flt(old.security_deposit_amount)},
        "payment_frequency": old.payment_frequency,
    }


def create_renewal(old, **kw):
    """Draft the renewal and link it to the old lease. Returns the new draft's name."""
    frappe.has_permission("Lease Contract", "create", throw=True)
    old.check_permission("write")
    check_renewable(old)
    t = build_renewal_terms(old, **kw)
    new = frappe.get_doc({
        "doctype": "Lease Contract",
        "tenant": old.tenant, "tenant_name": old.tenant_name,
        "unit": old.unit, "property": old.property, "company": old.company, "owner_ref": old.owner_ref,
        "start_date": t["start_date"], "end_date": t["end_date"],
        "payment_frequency": old.payment_frequency, "custom_installments": old.custom_installments,
        "notice_period_days": old.notice_period_days, "auto_renew": old.auto_renew,
        "security_deposit_amount": t["deposit"]["amount"],
        "terms": old.terms, "status": "Draft", "request_source": "Admin",
        "renewed_from": old.name, "carry_over_deposit": t["deposit"]["carry_over"],
        "previous_annual_rent": t["previous_annual_rent"],
        "rent_increase_percent": t["increase_percent"], "rent_increase_amount": t["increase_amount"],
        "charges": [{k: v for k, v in c.items()} for c in t["charges"]],
    })
    new.insert()
    old.db_set("renewed_to", new.name)
    old.add_comment("Comment", _("Renewal {0} drafted: {1} to {2}, annual rent {3} → {4}.")
                    .format(new.name, t["start_date"], t["end_date"], t["previous_annual_rent"], t["annual_rent"]))
    for todo in frappe.get_all("ToDo", filters={"reference_type": "Lease Contract", "reference_name": old.name,
                                                 "status": "Open"}, pluck="name"):
        frappe.db.set_value("ToDo", todo, "status", "Closed")
    return new.name


# --------------------------------------------------------------------- document hooks

def validate_link(lease):
    """renewed_from must be a submitted lease of the same tenant, unit and property, ending before this starts."""
    if not lease.renewed_from:
        return
    old = frappe.db.get_value("Lease Contract", lease.renewed_from,
                              ["name", "docstatus", "status", "tenant", "unit", "property", "company", "end_date",
                               "renewed_to"], as_dict=True)
    if not old:
        frappe.throw(_("Lease {0} (renewed from) does not exist.").format(lease.renewed_from))
    if old.docstatus != 1:
        frappe.throw(_("Lease {0} is not submitted, so it cannot be renewed.").format(old.name))
    if (old.tenant, old.unit or None, old.property or None, old.company) != (
            lease.tenant, lease.unit or None, lease.property or None, lease.company):
        frappe.throw(_("A renewal must keep the tenant, unit, property and company of lease {0}.").format(old.name))
    if getdate(lease.start_date) <= getdate(old.end_date):
        frappe.throw(_("The renewal must start after lease {0} ends ({1}).").format(old.name, old.end_date))
    other = frappe.db.get_value("Lease Contract", {"renewed_from": old.name, "docstatus": ["<", 2],
                                                   "name": ["!=", lease.name or ""]}, "name")
    if other:
        frappe.throw(_("Lease {0} already has a renewal ({1}).").format(old.name, other))


def on_submit(lease):
    """Called from Lease Contract.on_submit for a renewal. Returns True when it took over the unit now."""
    old = frappe.get_doc("Lease Contract", lease.renewed_from)
    if old.status not in RENEWABLE:
        frappe.throw(_("Lease {0} is {1} and can no longer be renewed.").format(old.name, old.status))
    if old.renewed_to != lease.name:
        old.db_set("renewed_to", lease.name)
    old.add_comment("Comment", _("Renewal {0} submitted ({1} to {2}).").format(lease.name, lease.start_date, lease.end_date))
    if getdate(lease.start_date) <= getdate(nowdate()):
        _hand_over(old, lease)
        return True
    return False


def carry_deposit(lease):
    """Move the held deposit of the previous lease onto this one. Returns its name, or None."""
    if not (lease.renewed_from and lease.carry_over_deposit):
        return None
    old = frappe.get_doc("Lease Contract", lease.renewed_from)
    source = deposit_source(old)
    if not source:
        return None
    from thinknxg_estate.core.lease_settlement import deposit_balance

    balance = deposit_balance(source)
    if abs(flt(lease.security_deposit_amount) - balance) > 0.0005:
        frappe.throw(_("The deposit held for {0} is {1}; set the Security Deposit to {1} to carry it over, "
                       "or untick Carry Over Security Deposit.").format(old.name, balance))
    frappe.db.set_value("Security Deposit", source, "lease_contract", lease.name)
    frappe.get_doc("Security Deposit", source).add_comment(
        "Comment", _("Carried over from lease {0} to renewal {1}.").format(old.name, lease.name))
    return source


def flag_uncarried_deposit(lease):

    """New deposit collected for a renewal while the old one is still held: ask for a refund review."""
    old = frappe.get_doc("Lease Contract", lease.renewed_from)
    if old.security_deposit and old.security_deposit != lease.security_deposit and deposit_source(old):
        old._flag_security_deposit(_("was renewed with a new deposit"))


def _hand_over(old, new):
    """The renewal is now the lease in force: old becomes Renewed, the unit moves to the new lease."""
    if old.status in RENEWABLE:
        frappe.db.set_value("Lease Contract", old.name, "status", "Renewed")
    if new.unit:
        frappe.db.set_value("Unit", new.unit, {"status": "Occupied", "current_lease": new.name})
    else:
        frappe.db.set_value("Property", new.property, "current_lease", new.name)


def activate_renewals(today=None):
    """Daily: renewals whose start date has arrived take over from the lease they renew."""
    today = getdate(today or nowdate())
    done = []
    for new in frappe.get_all("Lease Contract",
                              filters={"docstatus": 1, "status": "Active", "renewed_from": ["is", "set"],
                                       "start_date": ["<=", today]},
                              fields=["name", "renewed_from", "unit", "property"]):
        old = frappe.get_doc("Lease Contract", new.renewed_from)
        holder = (frappe.db.get_value("Unit", new.unit, "current_lease") if new.unit
                  else frappe.db.get_value("Property", new.property, "current_lease"))
        if old.status == "Renewed" and holder == new.name:
            continue
        _hand_over(old, frappe._dict(new))
        done.append(new.name)
    return done


def pending_successor(lease_name):
    """A submitted renewal of this lease that has not started yet (or just has), else None."""
    return frappe.db.get_value("Lease Contract", {"renewed_from": lease_name, "docstatus": 1,
                                                  "status": "Active"}, ["name", "start_date"], as_dict=True)


def on_cancel_or_trash(lease):
    """A renewal that is cancelled or deleted releases the lease it was renewing."""
    if not lease.renewed_from:
        return
    old = frappe.db.get_value("Lease Contract", lease.renewed_from, ["name", "status", "end_date", "renewed_to"], as_dict=True)
    if not old or old.renewed_to != lease.name:
        return
    frappe.db.set_value("Lease Contract", old.name, "renewed_to", None)
    if old.status == "Renewed":
        frappe.db.set_value("Lease Contract", old.name, "status",
                            "Active" if getdate(old.end_date) >= getdate(nowdate()) else "Expired")


def return_carried_deposit(lease):
    """Cancelling a renewal gives a carried-over deposit back to the lease it came from."""
    if not (lease.renewed_from and lease.security_deposit):
        return
    old_dep = frappe.db.get_value("Lease Contract", lease.renewed_from, "security_deposit")
    if old_dep and old_dep == lease.security_deposit:
        frappe.db.set_value("Security Deposit", old_dep, "lease_contract", lease.renewed_from)
