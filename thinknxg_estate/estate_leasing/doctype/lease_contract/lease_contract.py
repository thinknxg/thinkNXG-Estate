import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, date_diff, flt, getdate, month_diff
from thinknxg_estate.core.charge_utils import lease_months
from thinknxg_estate.core.security import requires_permission

FREQUENCY_COUNT = {"Annual": 1, "Semi-Annual": 2, "Quarterly": 4}



class LeaseContract(Document):
    # ------------------------------------------------------------ validate
    def validate(self):
        self._sync_property_from_unit()
        self._set_company()
        self._validate_dates()
        self._validate_unit()
        self._validate_renewal()
        self._compute_totals()
        target = self.unit or self.property
        self.title = f"{self.tenant_name or self.tenant} @ {target}"

    def _validate_renewal(self):
        if self.renewed_from and self.docstatus == 0:
            from thinknxg_estate.core import lease_renewal

            lease_renewal.validate_link(self)

    def _set_company(self):
        if not self.company and self.property:
            self.company = frappe.db.get_value("Property", self.property, "company")

    def _sync_property_from_unit(self):
        # property is independently editable now (needed for whole-property
        # leases with no Unit), but should still auto-follow the Unit when
        # one is set, matching the old fetch_from behaviour.
        if self.unit:
            unit_property = frappe.db.get_value("Unit", self.unit, "property")
            if unit_property:
                self.property = unit_property

    def _validate_dates(self):
        if getdate(self.end_date) <= getdate(self.start_date):
            frappe.throw(_("End Date must be after Start Date."))
        self.duration_months = lease_months(self.start_date, self.end_date)

    def _validate_unit(self):
        if not self.unit:
            # Whole-property lease (no unit subdivision) - skip Unit status
            # checks entirely, but still guard against duplicate drafts on
            # the same Property.
            if not self.property:
                frappe.throw(_("Set either a Unit or a Property for this lease."))
            self._validate_no_duplicate_draft()
            return
        status, current = frappe.db.get_value("Unit", self.unit, ["status", "current_lease"])
        if self.docstatus == 0 and status not in ("Vacant", "Reserved") and current != self.name \
                and not (self.renewed_from and current == self.renewed_from):
            frappe.throw(_("Unit {0} is {1}. Only Vacant or Reserved units can be leased.")
                         .format(self.unit, status))
        self._validate_no_duplicate_draft()

    def _validate_no_duplicate_draft(self):
        """Prevent two visitors/agents from independently creating a second
        pending Draft Lease Contract for the same unit (or, for whole-property
        leases, the same property) while one is already awaiting approval -
        closes the double-booking race condition.
        """
        if self.docstatus != 0:
            return
        if self.unit:
            other_draft = frappe.db.get_value(
                "Lease Contract",
                {"unit": self.unit, "docstatus": 0, "name": ["!=", self.name or ""]},
                "name",
            )
            if other_draft:
                frappe.throw(_(
                    "Unit {0} already has a pending lease request ({1}). "
                    "Please wait for it to be approved or rejected before submitting another."
                ).format(self.unit, other_draft))
        else:
            other_draft = frappe.db.get_value(
                "Lease Contract",
                {"property": self.property, "unit": ["in", ("", None)],
                 "docstatus": 0, "name": ["!=", self.name or ""]},
                "name",
            )
            if other_draft:
                frappe.throw(_(
                    "Property {0} already has a pending whole-property lease request ({1}). "
                    "Please wait for it to be approved or rejected before submitting another."
                ).format(self.property, other_draft))

    def _compute_totals(self):
        if not self.charges:
            frappe.throw(_("Add at least one Lease Charge row."))
        self.total_contract_value = sum(flt(c.amount) for c in self.charges)

    # ------------------------------------------------------------ submit
    def on_submit(self):
        from thinknxg_estate.core import lease_renewal

        self.db_set("status", "Active")
        took_over = True
        if self.renewed_from:
            lease_renewal.validate_link(self)
            took_over = lease_renewal.on_submit(self)  # old lease keeps the unit until the renewal starts
        if took_over:
            if self.unit:
                frappe.db.set_value("Unit", self.unit,
                                    {"status": "Occupied", "current_lease": self.name})
            else:
                frappe.db.set_value("Property", self.property, "current_lease", self.name)
        elif self.unit and frappe.db.get_value("Unit", self.unit, "status") == "Vacant":
            frappe.db.set_value("Unit", self.unit, "status", "Reserved")
        schedule = self._create_rent_schedule()
        self.db_set("rent_schedule", schedule.name)
        if flt(self.security_deposit_amount) > 0:
            carried = lease_renewal.carry_deposit(self) if self.renewed_from else None
            if carried:
                self.db_set("security_deposit", carried)
            else:
                deposit = self._create_security_deposit()
                self.db_set("security_deposit", deposit.name)
                if self.renewed_from:
                    lease_renewal.flag_uncarried_deposit(self)
        if frappe.db.get_single_value("Property Settings", "auto_create_pdcs"):
            self._draft_pdcs(schedule)

    def _installment_count(self):
        if self.payment_frequency == "Custom":
            if not self.custom_installments or self.custom_installments < 1:
                frappe.throw(_("Set the Number of Cheques for a Custom frequency."))
            return int(self.custom_installments)
        if self.payment_frequency == "Monthly":
            return max(int(self.duration_months or 1), 1)
        return FREQUENCY_COUNT.get(self.payment_frequency, 1)

    def _create_rent_schedule(self):
        count = self._installment_count()
        total = flt(self.total_contract_value)
        per = flt(total / count, 3)  # OMR: 3 decimal places
        step_months = max((self.duration_months or count) // count, 1)

        schedule = frappe.new_doc("Rent Schedule")
        schedule.lease_contract = self.name
        schedule.total_amount = total
        running = 0.0
        for i in range(count):
            amount = per if i < count - 1 else flt(total - running, 3)
            running += per
            schedule.append("installments", {
                "installment_no": i + 1,
                "due_date": add_months(getdate(self.start_date), i * step_months),
                "amount": amount,
                "status": "Pending",
            })
        schedule.insert(ignore_permissions=True)
        return schedule

    def _create_security_deposit(self):
        deposit = frappe.new_doc("Security Deposit")
        deposit.tenant = self.tenant
        deposit.lease_contract = self.name
        deposit.amount = self.security_deposit_amount
        deposit.received_date = self.start_date
        deposit.insert(ignore_permissions=True)
        return deposit

    def _flag_security_deposit(self, reason):
        if not self.security_deposit:
            return
        status = frappe.db.get_value("Security Deposit", self.security_deposit, "status")
        if status != "Held":
            return
        deposit = frappe.get_doc("Security Deposit", self.security_deposit)
        deposit.add_comment(
            "Comment",
            _("Lease {0} {1} — deposit needs refund/deduction review.").format(self.name, reason)
        )
        for user in frappe.get_all("Has Role",
                                   filters={"role": "RE Manager", "parenttype": "User"},
                                   pluck="parent"):
            if frappe.db.get_value("User", user, "enabled"):
                frappe.get_doc({
                    "doctype": "Notification Log",
                    "for_user": user,
                    "type": "Alert",
                    "document_type": "Security Deposit",
                    "document_name": self.security_deposit,
                    "subject": _("Security Deposit {0} needs review — lease {1} {2}")
                               .format(self.security_deposit, self.name, reason),
                }).insert(ignore_permissions=True)

    def _draft_pdcs(self, schedule):
        for row in schedule.installments:
            pdc = frappe.new_doc("Post Dated Cheque")
            pdc.tenant = self.tenant
            pdc.lease_contract = self.name
            pdc.cheque_no = f"TBC-{self.name}-{row.installment_no}"
            pdc.bank = "TBC"
            pdc.cheque_date = row.due_date
            pdc.amount = row.amount
            pdc.insert(ignore_permissions=True)
            frappe.db.set_value("Rent Installment", row.name, "pdc", pdc.name)

    # ------------------------------------------------------------ cancel
    def on_trash(self):
        from thinknxg_estate.core import lease_renewal

        lease_renewal.on_cancel_or_trash(self)

    def before_cancel(self):
        from thinknxg_estate.core import lease_renewal

        lease_renewal.return_carried_deposit(self)

    def on_cancel(self):
        from thinknxg_estate.core import lease_renewal

        self.db_set("status", "Terminated")
        # a renewal that has not started must not vacate the unit its predecessor still occupies
        holder = frappe.db.get_value("Unit", self.unit, "current_lease") if self.unit else self.name
        if self.unit and holder in (None, "", self.name):
            frappe.db.set_value("Unit", self.unit, {"status": "Vacant", "current_lease": None})
        elif not self.unit:
            frappe.db.set_value("Property", self.property, "current_lease", None)
        lease_renewal.on_cancel_or_trash(self)
        self._flag_security_deposit(_("was cancelled"))
        if self.rent_schedule:
            frappe.db.set_value("Rent Schedule", self.rent_schedule, "status", "Cancelled")
            for row in frappe.get_all("Rent Installment",
                                      filters={"parent": self.rent_schedule,
                                               "status": ["in", ["Pending", "Overdue"]]},
                                      pluck="name"):
                frappe.db.set_value("Rent Installment", row, "status", "Cancelled")

    # ------------------------------------------------------------ actions
    @frappe.whitelist()
    @requires_permission("write")
    def terminate(self, termination_date=None, reason=None, reasons=None,
                  outstanding_rent=None, mode_of_payment=None, apply_charge_to_tenant=None,
                  tenancy_end_date=None, posting_date=None, issue_credit_notes=0,
                  charges=None, calc_token=None, property=None, unit=None):
        """Terminate the lease and post the final settlement, all or nothing.

        tenancy_end_date: actual last day of the tenancy (``termination_date`` is the legacy
                 name). Decides which rent is owed. The Schedule End Date is never changed.
        posting_date: date the settlement enters the General Ledger (mandatory, independent
                 of the Tenancy End Date).
        charges / apply_charge_to_tenant: optional tenant charges (VAT-exclusive amounts).
        mode_of_payment: required whenever cash moves (net settlement is not zero).
        calc_token: token returned by ``get_termination_settlement``; the figures are
                 recalculated here and the termination is refused if they have changed.
        reasons: New Contract holds the unit as Reserved, every other reason frees it.
        """
        from frappe.utils import nowdate

        from thinknxg_estate.core import lease_settlement as ls

        self.check_permission("write")
        # serialise concurrent / double submits on this lease
        frappe.db.sql("select name from `tabLease Contract` where name=%s for update", self.name)
        self.reload()
        ls.termination_context(self, property, unit)  # eligibility, permission, property/unit/tenant consistency
        end = getdate(tenancy_end_date or termination_date or nowdate())
        if end < getdate(self.start_date):
            frappe.throw(_("Tenancy End Date cannot be before the lease Start Date."))
        pd = ls.validate_posting_date(self.company, posting_date)

        settlement = ls.compute_settlement(self, end, pd, charges, apply_charge_to_tenant)
        if not calc_token or calc_token != settlement["token"]:
            frappe.throw(_("The settlement has changed or was not calculated. Use Calculate Amount again before terminating."))
        if outstanding_rent not in (None, "") and flt(outstanding_rent, 3) != flt(settlement["rent_outstanding"], 3):
            frappe.throw(_("Outstanding Rent {0} does not match the calculated amount {1} for this lease.")
                         .format(flt(outstanding_rent, 3), flt(settlement["rent_outstanding"], 3)))
        if settlement["result"] != ls.SETTLED and not mode_of_payment:
            frappe.throw(_("Mode of Payment is required for a {0} settlement.").format(settlement["result"]))
        if settlement["result"] != ls.SETTLED:
            ls.payment_account(mode_of_payment, self.company)

        frappe.db.savepoint("lease_termination")
        try:
            created = ls.post_settlement(self, settlement, end, pd, mode_of_payment, reasons)
            ls.stamp(self, settlement, created, mode_of_payment, end, pd)
            if self.unit:
                unit_status = "Reserved" if reasons == "New Contract" else "Vacant"
                if frappe.db.get_value("Unit", self.unit, "current_lease") in (None, "", self.name):
                    frappe.db.set_value("Unit", self.unit, {"status": unit_status, "current_lease": None})
            else:
                frappe.db.set_value("Property", self.property, "current_lease", None)
            # installments after the end date that were never invoiced simply stop
            for row in frappe.get_all("Rent Installment",
                                      filters={"parent": self.rent_schedule,
                                               "status": ["in", ["Pending", "Overdue"]],
                                               "due_date": [">", end]}, pluck="name"):
                frappe.db.set_value("Rent Installment", row, "status", "Cancelled")
        except Exception:
            frappe.db.rollback(save_point="lease_termination")
            raise

        parts = [_("Tenancy End Date: {0}").format(end), _("Posting Date: {0}").format(pd),
                 _("Settlement: {0} {1} {2}").format(settlement["result"], abs(settlement["net_settlement"]), settlement["currency"])]
        if created.get("journal_entry"):
            parts.append(_("Journal Entry: {0}").format(created["journal_entry"]))
        if created.get("credit_notes"):
            parts.append(_("Credit notes: {0}").format(", ".join(created["credit_notes"])))
        if created.get("charge_invoice"):
            parts.append(_("Charges invoice: {0}").format(created["charge_invoice"]))
        if reasons:
            parts.append(_("Reason: {0}").format(reasons))
        if reason:
            parts.append(reason)
        self.add_comment("Comment", _("Terminated: {0}").format(" | ".join(parts)))
        return self.status

    @frappe.whitelist()
    @requires_permission("write")
    def get_renewal_preview(self, start_date=None, end_date=None, increase_type=None, increase_value=0,
                            security_deposit_amount=None, carry_over_deposit=1):
        """What a renewal would contain (dates, re-based charges, rent increase, deposit); creates nothing."""
        from thinknxg_estate.core import lease_renewal

        lease_renewal.check_renewable(self)
        return lease_renewal.build_renewal_terms(self, start_date, end_date, increase_type, increase_value,
                                                 security_deposit_amount, carry_over_deposit)

    @frappe.whitelist()
    @requires_permission("write")
    def renew(self, start_date=None, end_date=None, increase_type=None, increase_value=0,
              security_deposit_amount=None, carry_over_deposit=1):
        """Draft the renewal of this lease, linked both ways. Submit the draft to generate its schedule."""
        from thinknxg_estate.core import lease_renewal

        return lease_renewal.create_renewal(self, start_date=start_date, end_date=end_date,
                                            increase_type=increase_type, increase_value=increase_value,
                                            security_deposit_amount=security_deposit_amount,
                                            carry_over_deposit=carry_over_deposit)

    @frappe.whitelist()
    def reverse_termination(self, reason=None):
        """Cancel a termination and its settlement documents (System Manager / RE Manager)."""
        from thinknxg_estate.core import lease_settlement as ls

        frappe.only_for(("System Manager", "RE Manager"))
        if not reason:
            frappe.throw(_("A reason is required to reverse a termination."))
        frappe.db.savepoint("lease_term_reverse")
        try:
            return ls.reverse_termination(self, reason)
        except Exception:
            frappe.db.rollback(save_point="lease_term_reverse")
            raise

    @frappe.whitelist()
    @requires_permission("write")
    def get_termination_settlement(self, tenancy_end_date=None, posting_date=None,
                                   charges=None, apply_charge_to_tenant=0):
        """Authoritative settlement calculation (Calculate Amount). Returns a token that
        ``terminate`` requires, so an outdated calculation can never be used."""
        from frappe.utils import nowdate

        from thinknxg_estate.core import lease_settlement as ls

        ls.termination_context(self)
        end = getdate(tenancy_end_date or nowdate())
        if end < getdate(self.start_date):
            frappe.throw(_("Tenancy End Date cannot be before the lease Start Date."))
        pd = ls.validate_posting_date(self.company, posting_date) if posting_date else None
        s = ls.compute_settlement(self, end, pd, charges, apply_charge_to_tenant)
        s["warnings"] = []
        if end > getdate(self.end_date):
            s["warnings"].append(_("Tenancy End Date is after the Schedule End Date; no rent is scheduled beyond it."))
        return s

    @frappe.whitelist()
    def get_outstanding_rent(self, upto_date=None):
        """Unpaid rent due on/before upto_date (Calculate Amount button).

        Counts every unpaid installment, whatever its status - including Invoiced and
        Partially Paid - and only the unpaid balance of each.
        """
        from frappe.utils import nowdate

        from thinknxg_estate.core import lease_settlement as ls

        if not self.rent_schedule:
            return 0
        return ls.compute_settlement(self, upto_date or nowdate())["rent_outstanding"]
