"""Connector endpoints: the signed webhook the marketplace calls, and desk actions."""

import json
import time

import frappe
from frappe import _
from frappe.utils import cint, cstr, now_datetime

from thinknxg_estate.marketplace import client, leads, publisher, signing

DESK_ROLES = {"System Manager", "RE Manager", "Property Manager", "Leasing Manager", "RE Sales Manager"}


def _require_desk():
	if not DESK_ROLES & set(frappe.get_roles()):
		frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def receive():
	"""Webhook from the marketplace (lead.created, listing.status_changed). HMAC verified, idempotent."""
	req = frappe.request
	s = client.settings()
	secret = s.get_password("webhook_secret", raise_exception=False)
	headers = req.headers
	body = req.get_data()
	if not (cint(s.enabled) and secret and cstr(headers.get("X-TNXG-Key")) == cstr(s.installation_id)
	        and signing.verify(secret, headers.get("X-TNXG-Signature"), req.method, req.path,
	                           headers.get("X-TNXG-Timestamp"), cstr(headers.get("X-TNXG-Nonce")), body)):
		frappe.local.response.http_status_code = 401
		return {"ok": False}
	nonce = cstr(headers.get("X-TNXG-Nonce"))[:140]
	started = time.monotonic()
	frappe.set_user("Administrator")
	data = json.loads(body or b"{}")
	previous = frappe.db.get_value("Marketplace Connector Log", {"nonce": "in:" + nonce}, "response")
	if previous:
		return json.loads(previous)
	if data.get("event") == "lead.created":
		result = leads.intake(data)
	elif data.get("event") == "listing.status_changed":
		result = {"publication": _apply_status_event(data)}
	else:
		result = {"ignored": data.get("event")}
	frappe.get_doc({"doctype": "Marketplace Connector Log", "direction": "Inbound", "operation": cstr(data.get("event")),
	                "status": "Success", "http_status": 200, "nonce": "in:" + nonce,
	                "duration_ms": int((time.monotonic() - started) * 1000),
	                "response": json.dumps(result, default=str)}).insert(ignore_permissions=True)
	if not frappe.flags.in_test:
		frappe.db.commit()
	return result


def _apply_status_event(data):
	"""A listing changed state on the marketplace. Each listing belongs to one publication; an event for a listing
	this ERP has not recorded yet (it arrives while the publish call is still being answered) is attached to the
	record's newest publication that has no listing."""
	listing = data.get("marketplace_listing")
	pub = frappe.db.get_value("Marketplace Publication", {"marketplace_listing": listing}) if listing else None
	if not pub:
		filters = {"unit": data.get("source_name")} if data.get("source_doctype") == "Unit" else \
			{"property": data.get("source_name"), "publish": "Property"}
		pub = frappe.db.get_value("Marketplace Publication", {**filters, "marketplace_listing": ["is", "not set"],
		                                                       "status": ["!=", "Archived"]}, order_by="creation desc")
	if not pub:
		return None
	updates = {"marketplace_status": data.get("status"), "status": publisher.erp_status(data.get("status")),
	           "moderation_notes": data.get("notes"), "expires_on": data.get("expires_on") or None}
	if listing:
		updates.update(marketplace_listing=listing, marketplace_url=data.get("url"))
	frappe.db.set_value("Marketplace Publication", pub, updates)
	return pub


@frappe.whitelist(methods=["POST"])
def test_connection():
	_require_desk()
	s = client.settings()
	webhook = frappe.utils.get_url("/api/method/thinknxg_estate.marketplace.api.receive")
	res = client.call("handshake", {"webhook_url": webhook, "lead_delivery": s.lead_delivery or "Push and Pull"})
	s.db_set({"connection_status": _("Connected to {0}").format(res.get("account_name")),
	          "last_handshake_on": now_datetime(), "plan": (res.get("entitlements") or {}).get("plan_name"),
	          "entitlements": json.dumps(res.get("entitlements"), indent=1),
	          "installation_id": res.get("installation_id") or s.installation_id})
	return res


@frappe.whitelist(methods=["POST"])
def publish(doctype, name, transaction_type=None):
	_require_desk()
	pub = publisher.get_or_create(doctype, name, transaction_type)
	if pub.status == publisher.TERMINAL:
		# the last offer ended and the record is still rented or sold: nothing to publish, nothing is changed
		return {"publication": pub.name, "ok": True, "status": pub.status, "listing": pub.marketplace_listing,
		        "warnings": [_("This property is not available (rented or sold), so nothing was published.")]}
	pub.db_set({"status": "Queued", "auto_sync": 1})
	result = publisher.sync(pub.name)
	return {"publication": pub.name, **(result or {})}


@frappe.whitelist(methods=["POST"])
def bulk_publish(doctype, names, transaction_type=None):
	_require_desk()
	names = frappe.parse_json(names) if isinstance(names, str) else names
	return publisher.bulk(names[:500], doctype, transaction_type)


@frappe.whitelist(methods=["POST"])
def unpublish(publication, reason="Withdrawn"):
	_require_desk()
	return publisher.unpublish(publication, reason)


@frappe.whitelist(methods=["POST"])
def feature(publication, package):
	_require_desk()
	return publisher.feature(publication, package)


@frappe.whitelist(methods=["POST"])
def refresh_status(publication):
	"""Ask the marketplace for the listing's current state (the answer, not a guess, decides what the form shows)."""
	_require_desk()
	try:
		return publisher.refresh(publication)
	except client.HubError as e:
		return {"changed": False, "error": cstr(e)}


@frappe.whitelist()
def publication_for(doctype, name):
	_require_desk()
	fields = ["name", "status", "marketplace_url", "marketplace_status", "featured_level", "last_error", "expires_on",
	          "marketplace_listing", "transaction_type"]
	rows = publisher.history(doctype, name)
	current = publisher.current(doctype, name)
	pub = frappe.db.get_value("Marketplace Publication", current or (rows[0].name if rows else None), fields,
	                          as_dict=True) if rows else None
	ent = frappe.db.get_single_value("Marketplace Connector Settings", "entitlements")
	return {"publication": pub, "is_open": bool(current),
	        "history": [r for r in rows if not pub or r.name != pub.name],
	        "enabled": cint(frappe.db.get_single_value("Marketplace Connector Settings", "enabled")),
	        "entitlements": json.loads(ent) if ent else None}
