"""Lease renewal: draft with rent increase, two-way link, hand-over, deposit carry-over.

bench --site SITE run-tests --app thinknxg_estate --module thinknxg_estate.tests.test_lease_renewal
"""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_months, flt, getdate, nowdate

from thinknxg_estate.core import lease_renewal as lr
from thinknxg_estate.core import tasks
from thinknxg_estate.tests.test_estate_integration import make_lease, make_tenant, make_unit


class TestLeaseRenewal(IntegrationTestCase):
	def _lease(self, tag, mobile, **kw):
		_, _, unit = make_unit(tag)
		tenant = make_tenant(tag, mobile)
		lease = make_lease(tenant, unit, rent=1200, deposit=100, **kw)
		lease.reload()
		frappe.db.set_value("Security Deposit", lease.security_deposit, {"docstatus": 1, "status": "Held"})
		return lease

	def _renew(self, lease, **kw):
		return frappe.get_doc("Lease Contract", lease.renew(**kw))

	def _rent(self, doc):
		return sum(flt(c.amount) for c in doc.charges if c.charge_type == "Rent")

	def test_percent_increase_links_and_draft(self):
		old = self._lease("RN1", "+96890000201")
		new = self._renew(old, increase_type="Percent", increase_value=10)
		self.assertEqual(new.docstatus, 0)
		self.assertEqual(new.renewed_from, old.name)
		self.assertEqual(frappe.db.get_value("Lease Contract", old.name, "renewed_to"), new.name)
		self.assertEqual(getdate(new.start_date), add_days(old.end_date, 1))
		self.assertAlmostEqual(self._rent(new), 1320, places=1)

	def test_amount_increase_and_longer_term_rebased(self):
		old = self._lease("RN2", "+96890000202")
		start = add_days(old.end_date, 1)
		new = self._renew(old, start_date=start, end_date=add_days(add_months(start, 24), -1),
		                  increase_type="Amount", increase_value=120)
		# annual 1200 + 120 = 1320 per year, two years
		self.assertAlmostEqual(self._rent(new), 2640, places=1)

	def test_decrease_allowed(self):
		old = self._lease("RN3", "+96890000203")
		new = self._renew(old, increase_type="Percent", increase_value=-5)
		self.assertAlmostEqual(self._rent(new), 1140, places=1)

	def test_rejections(self):
		old = self._lease("RN4", "+96890000204")
		with self.assertRaises(frappe.ValidationError):
			old.renew(start_date=add_days(old.end_date, -10))
		self._renew(old)
		with self.assertRaises(frappe.ValidationError):
			old.renew()
		draft = make_lease(make_tenant("RN4b", "+96890000214"), make_unit("RN4b")[2], submit=False)
		with self.assertRaises(frappe.ValidationError):
			draft.renew()

	def test_deposit_carry_over_same_amount(self):
		old = self._lease("RN5", "+96890000205")
		new = self._renew(old, security_deposit_amount=100, carry_over_deposit=1)
		new.submit()
		new.reload()
		self.assertEqual(new.security_deposit, old.security_deposit)
		self.assertEqual(frappe.db.get_value("Security Deposit", old.security_deposit, "lease_contract"), new.name)

	def test_new_deposit_when_amount_changes(self):
		old = self._lease("RN6", "+96890000206")
		new = self._renew(old, security_deposit_amount=150, carry_over_deposit=0)
		new.submit()
		new.reload()
		self.assertNotEqual(new.security_deposit, old.security_deposit)
		self.assertEqual(frappe.db.get_value("Security Deposit", old.security_deposit, "lease_contract"), old.name)

	def test_future_start_keeps_old_lease_live_then_handover(self):
		old = self._lease("RN7", "+96890000207")
		new = self._renew(old)
		new.submit()
		unit = old.unit
		self.assertEqual(frappe.db.get_value("Unit", unit, "current_lease"), old.name)
		self.assertIn(frappe.db.get_value("Lease Contract", old.name, "status"), ("Active", "Expiring"))
		lr.activate_renewals(new.start_date)
		self.assertEqual(frappe.db.get_value("Lease Contract", old.name, "status"), "Renewed")
		self.assertEqual(frappe.db.get_value("Unit", unit, "current_lease"), new.name)

	def test_cancel_renewal_releases_old(self):
		old = self._lease("RN8", "+96890000208")
		new = self._renew(old)
		new.submit()
		new.cancel()
		self.assertFalse(frappe.db.get_value("Lease Contract", old.name, "renewed_to"))
		self.assertEqual(frappe.db.get_value("Unit", old.unit, "current_lease"), old.name)
		self._renew(old)
