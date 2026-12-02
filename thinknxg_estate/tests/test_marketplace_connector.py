"""Connector intake tests: webhook signature checks, idempotent lead intake and duplicate-contact matching.

    bench --site <erp-site> run-tests --app thinknxg_estate --module thinknxg_estate.tests.test_marketplace_connector
"""

import json
import time
import uuid

import frappe
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from thinknxg_estate.marketplace import api, leads, publisher, signing

PATH = "/api/method/thinknxg_estate.marketplace.api.receive"


# Shared with thinkNXG Estate Marketplace (thinknxg_estate_marketplace/tests/unit/test_pure.py): if either
# side changes how requests are signed, one of the two vector tests fails.
VECTOR = ("vector-secret", "POST", "/api/method/x.y", 1700000000, "nonce-1", b'{"a":1}',
          "c9e9ef8514665eba46bcc493b4c0788bd55cfafd55f1bd80f5983dcd94cc292f")


class TestSigningVector(IntegrationTestCase):
	def test_matches_marketplace(self):
		*args, expected = VECTOR
		self.assertEqual(signing.sign(*args), expected)


class TestConnectorIntake(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Marketplace Connector Settings")
		self._saved = (s.enabled, s.installation_id)
		self.secret = "test-webhook-secret-" + uuid.uuid4().hex
		self.installation = "TEST-INST-" + uuid.uuid4().hex[:6]
		frappe.db.set_single_value("Marketplace Connector Settings", {"enabled": 1, "installation_id": self.installation})
		from frappe.utils.password import set_encrypted_password

		set_encrypted_password("Marketplace Connector Settings", "Marketplace Connector Settings", self.secret,
		                       "webhook_secret")

	def tearDown(self):
		frappe.local.request = None
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def deliver(self, payload, secret=None, nonce=None, key=None, ts=None):
		body = json.dumps(payload).encode()
		ts = ts or int(time.time())
		nonce = nonce or uuid.uuid4().hex
		sig = signing.sign(secret or self.secret, "POST", PATH, ts, nonce, body)
		env = EnvironBuilder(method="POST", path=PATH, data=body, headers={
			"Content-Type": "application/json", "X-TNXG-Key": key or self.installation,
			"X-TNXG-Timestamp": str(ts), "X-TNXG-Nonce": nonce, "X-TNXG-Signature": sig}).get_environ()
		frappe.local.request = Request(env)
		frappe.local.response = frappe._dict()
		result = api.receive()
		return frappe.local.response.get("http_status_code", 200), result

	def lead_payload(self, uid=None, phone=None, email=None):
		return {"event": "lead.created", "lead_uid": uid or uuid.uuid4().hex, "lead_type": "Enquiry",
		        "message": "Is it still available?",
		        "contact": {"full_name": "Test Visitor", "phone": phone or "+9689" + str(uuid.uuid4().int)[:7],
		                    "email": email or f"{uuid.uuid4().hex[:8]}@example.com"},
		        "listing": {"title": "Test listing", "url": "https://market.example/listing/test"}}

	def test_bad_signature_is_refused(self):
		status, result = self.deliver(self.lead_payload(), secret="wrong")
		self.assertEqual(status, 401)
		self.assertFalse(result["ok"])

	def test_wrong_installation_is_refused(self):
		status, _ = self.deliver(self.lead_payload(), key="SOMEONE-ELSE")
		self.assertEqual(status, 401)

	def test_stale_timestamp_is_refused(self):
		status, _ = self.deliver(self.lead_payload(), ts=int(time.time()) - 3600)
		self.assertEqual(status, 401)

	def test_lead_created_once(self):
		payload = self.lead_payload()
		status, first = self.deliver(payload)
		self.assertEqual(status, 200)
		self.assertFalse(first["duplicate"])
		self.assertTrue(frappe.db.exists("RE Lead", first["erp_lead"]))
		# same lead, new delivery (new nonce): the Lead Link makes it idempotent
		_, second = self.deliver(payload)
		self.assertTrue(second["duplicate"])
		self.assertEqual(second["erp_lead"], first["erp_lead"])
		self.assertEqual(frappe.db.count("RE Lead", {"marketplace_lead_uid": payload["lead_uid"]}), 1)

	def test_replayed_nonce_returns_first_response(self):
		payload = self.lead_payload()
		nonce = uuid.uuid4().hex
		_, first = self.deliver(payload, nonce=nonce)
		_, again = self.deliver(payload, nonce=nonce)
		self.assertEqual(again, json.loads(json.dumps(first, default=str)))

	def test_existing_contact_is_matched(self):
		phone = "+9689" + str(uuid.uuid4().int)[:7]
		first = leads.intake(self.lead_payload(phone=phone))
		second = leads.intake(self.lead_payload(phone=phone))
		self.assertFalse(first["matched_existing"])
		self.assertTrue(second["matched_existing"])
		self.assertEqual(second["erp_lead"], first["erp_lead"])

	def test_lead_without_contact_is_rejected(self):
		payload = self.lead_payload()
		payload["contact"] = {"full_name": "No contact", "phone": "12", "email": ""}
		self.assertRaises(frappe.ValidationError, leads.intake, payload)


class FakeHub:
	"""Behaves like the marketplace for the calls the connector makes: one listing per offer, a nonce it has
	seen is answered from its log, an Archived (Sold / Rented) listing is never reactivated."""

	def __init__(self):
		self.listings = {}    # name -> dict
		self.nonces = {}
		self.calls = []

	def current(self, src):
		for row in reversed(list(self.listings.values())):
			if row["source"] == src and not row.get("retired"):
				return row

	def call(self, endpoint, body=None, nonce=None, publication=None):
		self.calls.append((endpoint, nonce))
		if nonce and nonce in self.nonces:
			return self.nonces[nonce]
		body = body or {}
		if endpoint == "listing_status":
			return {"listings": [{"name": r["name"], "status": r["status"], "url": f"https://market.example/{r['name']}",
			                      "source_doctype": r["source"][0], "source_name": r["source"][1]}
			                     for r in self.listings.values()
			                     if not body.get("sources") or {"doctype": r["source"][0], "name": r["source"][1]}
			                     in body["sources"]]}
		src = (body["source"]["doctype"], body["source"]["name"])
		row = self.current(src)
		created = False
		if row and row["status"] == "Archived":
			if not body.get("available", True):
				return self._r(row, False)
			row["retired"] = True
			row = None
		if row is None:
			if not body.get("available", True):
				return {"ok": True, "listing": None, "status": "Not Published", "created": False}
			row = {"name": f"MP-{len(self.listings) + 1:07d}", "source": src, "status": "Draft", "price": None}
			self.listings[row["name"]] = row
			created = True
		row["price"] = body.get("price")
		if not body.get("available", True):
			row["status"] = "Archived"
		elif row["status"] in ("Draft", "Unpublished"):
			row["status"] = "Published"
		out = self._r(row, created)
		if nonce:
			self.nonces[nonce] = out
		return out

	@staticmethod
	def _r(row, created):
		return {"ok": True, "listing": row["name"], "status": row["status"], "created": created,
		        "is_public": int(row["status"] == "Published"), "url": f"https://market.example/listing/{row['name']}"}


class TestRepublication(IntegrationTestCase):
	"""Rented / Sold -> Archived -> offered again must give a new, Published listing with the history kept."""

	def setUp(self):
		from unittest.mock import patch

		frappe.set_user("Administrator")
		self.hub = FakeHub()
		frappe.db.set_single_value("Marketplace Connector Settings", {"enabled": 1})
		patcher = patch("thinknxg_estate.marketplace.client.call", self.hub.call)
		patcher.start()
		self.addCleanup(patcher.stop)
		company = frappe.db.get_value("Company", {}) or self.skipTest("needs a company")
		tag = uuid.uuid4().hex[:6]
		self.prop = frappe.get_doc({"doctype": "Property", "property_name": f"Republish Tower {tag}",
		                            "property_type": "Apartment Building", "ownership_type": "Company",
		                            "country": "Oman", "company": company, "city": "Muscat", "area": "Qurum",
		                            "latitude": 23.6, "longitude": 58.4,
		                            "notes": "<p>Sea-facing tower with gym, pool and covered parking.</p>"}).insert()
		self.unit = frappe.get_doc({"doctype": "Unit", "property": self.prop.name, "unit_no": f"RP-{tag}",
		                            "unit_title": f"Two bedroom apartment {tag}", "unit_type": "2BR", "bedrooms": 2,
		                            "bathrooms": 2, "area_sqm": 120, "status": "Vacant",
		                            "charges": [{"charge_type": "Rent", "description": "Rent", "amount": 7800,
		                                         "frequency": "Annual"}]}).insert()

	def tearDown(self):
		frappe.db.rollback()

	def pubs(self):
		return frappe.get_all("Marketplace Publication", filters={"unit": self.unit.name},
		                      fields=["name", "status", "marketplace_status", "marketplace_listing"],
		                      order_by="creation asc, name asc")

	def publish(self):
		return api.publish("Unit", self.unit.name, "Rent")

	def set_status(self, status):
		frappe.db.set_value("Unit", self.unit.name, "status", status)

	def test_rented_then_new_rental(self):
		first = self.publish()
		self.assertEqual(first["status"], "Published")
		self.set_status("Occupied")                       # Rented
		self.assertEqual(publisher.sync(first["publication"])["status"], "Archived")
		old = frappe.get_doc("Marketplace Publication", first["publication"])
		self.assertEqual((old.status, old.marketplace_status), ("Archived", "Archived"))
		self.set_status("Vacant")                         # New rental, same content as the first offer
		again = self.publish()
		self.assertEqual(again["status"], "Published")
		self.assertNotEqual(again["publication"], first["publication"])
		self.assertNotEqual(again["listing"], first["listing"])
		new = frappe.get_doc("Marketplace Publication", again["publication"])
		self.assertEqual((new.status, new.marketplace_status, new.marketplace_listing),
		                 ("Published", "Published", again["listing"]))
		# the first offer is untouched
		old.reload()
		self.assertEqual((old.status, old.marketplace_listing), ("Archived", first["listing"]))
		self.assertEqual(len(self.pubs()), 2)
		self.assertEqual(publisher.current("Unit", self.unit.name), new.name)

	def test_identical_content_after_rented_does_not_replay_a_stale_published(self):
		"""The marketplace answers a repeated nonce from its log. A nonce built from the content made the second,
		identical publication return the first answer: Published, for a listing that had ended."""
		first = self.publish()
		self.set_status("Occupied")
		publisher.sync(first["publication"])
		self.set_status("Vacant")
		self.publish()
		upserts = [n for e, n in self.hub.calls if e == "upsert_listing"]
		self.assertEqual(len(upserts), 3)
		self.assertEqual(upserts, [None, None, None], "the connector must not derive a nonce from the content")

	def test_sold_then_new_sale(self):
		first = api.publish("Unit", self.unit.name, "Sale")
		self.set_status("Sold")
		publisher.sync(first["publication"])
		self.assertEqual(frappe.db.get_value("Marketplace Publication", first["publication"], "status"), "Archived")
		self.set_status("Vacant")
		again = api.publish("Unit", self.unit.name, "Sale")
		self.assertEqual(again["status"], "Published")
		self.assertNotEqual(again["publication"], first["publication"])
		self.assertEqual(frappe.db.get_value("Marketplace Publication", first["publication"], "marketplace_listing"),
		                 first["listing"])

	def test_repeated_publish_does_not_duplicate(self):
		first = self.publish()
		self.set_status("Occupied")
		publisher.sync(first["publication"])
		self.set_status("Vacant")
		a, b, c = self.publish(), self.publish(), self.publish()
		self.assertEqual({a["publication"], b["publication"], c["publication"]}, {a["publication"]})
		self.assertEqual({a["listing"], b["listing"], c["listing"]}, {a["listing"]})
		self.assertEqual(len(self.pubs()), 2)
		self.assertEqual(len(self.hub.listings), 2)

	def test_publishing_a_rented_record_opens_nothing_new(self):
		first = self.publish()
		self.set_status("Occupied")
		publisher.sync(first["publication"])
		calls = len(self.hub.calls)
		a, b = self.publish(), self.publish()           # still rented: nothing to offer
		self.assertEqual((a["status"], b["status"]), ("Archived", "Archived"))
		self.assertTrue(a["warnings"])
		self.assertEqual(len(self.pubs()), 1)
		self.assertEqual(self.pubs()[0].status, "Archived")
		self.assertEqual(len(self.hub.calls), calls, "no marketplace call for a record that is not available")
		self.assertEqual(len(self.hub.listings), 1)

	def test_status_comes_from_the_marketplace_answer(self):
		first = self.publish()
		# the owner marks it Rented on the marketplace; the ERP has not been told yet
		self.hub.listings[first["listing"]]["status"] = "Archived"
		res = publisher.refresh(first["publication"])
		self.assertTrue(res["changed"])
		self.assertEqual(frappe.db.get_value("Marketplace Publication", first["publication"], "status"), "Archived")

	def test_publish_after_unseen_archive_keeps_history(self):
		"""Marked Rented on the marketplace only. The ERP, still showing Published, publishes again: the
		marketplace opens a new listing and the ERP keeps the earlier one as an Archived publication."""
		first = self.publish()
		self.hub.listings[first["listing"]]["status"] = "Archived"
		again = self.publish()
		self.assertEqual(again["status"], "Published")
		self.assertNotEqual(again["listing"], first["listing"])
		statuses = sorted((p.marketplace_listing, p.status) for p in self.pubs())
		self.assertEqual(statuses, sorted([(first["listing"], "Archived"), (again["listing"], "Published")]))

	def test_status_webhook_updates_the_right_publication(self):
		first = self.publish()
		self.set_status("Occupied")
		publisher.sync(first["publication"])
		self.set_status("Vacant")
		again = self.publish()
		api._apply_status_event({"marketplace_listing": first["listing"], "status": "Archived",
		                         "source_doctype": "Unit", "source_name": self.unit.name})
		# an old listing's event never touches the current offer
		self.assertEqual(frappe.db.get_value("Marketplace Publication", again["publication"], "status"), "Published")
		api._apply_status_event({"marketplace_listing": again["listing"], "status": "Pending Review",
		                         "source_doctype": "Unit", "source_name": self.unit.name})
		self.assertEqual(frappe.db.get_value("Marketplace Publication", again["publication"], "status"),
		                 "Pending Review")


class TestClientNonce(IntegrationTestCase):
	def test_every_request_has_its_own_nonce(self):
		from unittest.mock import patch

		from frappe.utils.password import set_encrypted_password

		from thinknxg_estate.marketplace import client

		frappe.set_user("Administrator")
		frappe.db.set_single_value("Marketplace Connector Settings", {"enabled": 1, "hub_url": "https://market.example",
		                                                              "api_key": "mpk_test"})
		set_encrypted_password("Marketplace Connector Settings", "Marketplace Connector Settings", "secret-1",
		                       "api_secret")
		sent = []

		class Reply:
			status_code = 200
			text = "{}"

			def json(self):
				return {"message": {"ok": True}}

		def post(url, data=None, headers=None, timeout=None, allow_redirects=True):
			sent.append((headers["X-TNXG-Nonce"], allow_redirects))
			return Reply()

		with patch("requests.post", post):
			client.call("upsert_listing", {"source": {"doctype": "Unit", "name": "U"}})
			client.call("upsert_listing", {"source": {"doctype": "Unit", "name": "U"}})   # identical body
		frappe.db.rollback()
		self.assertEqual(len(sent), 2)
		self.assertNotEqual(sent[0][0], sent[1][0])
		self.assertEqual([r for _n, r in sent], [False, False], "a redirect would turn the POST into a GET")
