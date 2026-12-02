"""Publishing Units and Properties to the marketplace, and keeping them in sync."""

import hashlib
import json

import frappe
from frappe import _
from frappe.utils import cint, cstr, now_datetime

from thinknxg_estate.marketplace import client, payload

ACTIVE = ("Queued", "Published", "Pending Review", "Not Published", "Failed")
TERMINAL = "Archived"  # the offer ended (Sold / Rented): this publication is history and is never reused

# What the marketplace reports -> what the Publication shows. Only the marketplace's own answer sets these.
HUB_TO_ERP = {"Published": "Published", "Pending Review": "Pending Review", "Draft": "Not Published",
              "Rejected": "Not Published", "Unpublished": "Unpublished", "Archived": "Archived",
              "Expired": "Not Published", "Suspended": "Not Published"}


def erp_status(hub_status, listing=True):
	if not listing:
		return "Not Published"
	return HUB_TO_ERP.get(hub_status, "Not Published")


def _source_filters(doctype, name):
	if doctype == "Unit":
		return {"publish": "Unit", "unit": name}
	return {"publish": "Property", "property": name}


def history(doctype, name):
	"""Every publication of the record, newest first. A Unit or Property can be offered many times over the years;
	each offer is its own publication and its own marketplace listing."""
	return frappe.get_all("Marketplace Publication", filters=_source_filters(doctype, name),
	                      fields=["name", "status", "transaction_type", "marketplace_listing", "marketplace_url",
	                              "marketplace_status", "expires_on", "creation", "last_error"],
	                      order_by="creation desc, name desc")


def current(doctype, name):
	"""The publication that owns the record now: the newest one that is not Archived."""
	for row in history(doctype, name):
		if row.status != TERMINAL and row.marketplace_status != TERMINAL:
			return row.name
	return None


def get_or_create(doctype, name, transaction_type=None):
	"""The record's open publication, or a new one when its last offer ended (Archived)."""
	if doctype not in ("Unit", "Property"):
		frappe.throw(_("Only Units and Properties can be published."))
	prop = frappe.db.get_value("Unit", name, "property") if doctype == "Unit" else name
	# serialise concurrent publish clicks / jobs for the same record so they cannot both start a new offer
	frappe.db.get_value(doctype, name, "name", for_update=True)
	existing = current(doctype, name)
	if existing:
		pub = frappe.get_doc("Marketplace Publication", existing)
		if transaction_type and pub.transaction_type != transaction_type:
			pub.transaction_type = transaction_type
			pub.save(ignore_permissions=True)
		return pub
	s = client.settings()
	transaction_type = transaction_type or s.default_transaction_type or "Rent"
	past = history(doctype, name)
	if past:
		# the last offer ended (Archived). While the record is still rented or sold there is nothing new to offer.
		prop_doc = frappe.get_doc("Property", prop)
		unit_doc = frappe.get_doc("Unit", name) if doctype == "Unit" else None
		if not payload.availability(prop_doc, unit_doc, transaction_type)[0]:
			return frappe.get_doc("Marketplace Publication", past[0].name)
	pub = frappe.get_doc({
		"doctype": "Marketplace Publication", "publish": doctype, "unit": name if doctype == "Unit" else None,
		"property": prop, "transaction_type": transaction_type,
		"auto_sync": 1, "status": "Draft",
	})
	pub.insert(ignore_permissions=True)
	return pub


def payload_hash(data):
	return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def sync(publication):
	pub = frappe.get_doc("Marketplace Publication", publication) if isinstance(publication, str) else publication
	s = client.settings()
	if not cint(s.enabled):
		frappe.throw(_("Enable the marketplace connector first."))
	data = payload.build(pub, s)
	digest = payload_hash(data)
	updates = {"title": data["title"], "last_synced_on": now_datetime()}
	try:
		# Every sync is a new request with its own nonce. The marketplace replays the stored answer of a nonce it has
		# already seen, so a nonce derived from the content would hand back an old "Published" after the listing has
		# since ended (Rented / Sold) and the same content is published again. The upsert is idempotent by itself:
		# the marketplace compares the payload and changes nothing when it is unchanged.
		result = client.call("upsert_listing", data, publication=pub.name)
	except client.HubError as e:
		updates.update(status="Failed", last_error=cstr(e)[:1000], sync_attempts=cint(pub.sync_attempts) + 1)
		pub.db_set(updates)
		return {"ok": False, "error": cstr(e), "code": e.code}
	listing = result.get("listing")
	status = erp_status(result.get("status"), bool(listing))
	if pub.marketplace_listing and listing and listing != pub.marketplace_listing:
		# the marketplace started a new listing for this record (its earlier one ended there first): keep the
		# earlier offer as an Archived publication of its own, so the history stays complete
		_keep_history(pub)
	updates.update(status=status, marketplace_listing=listing, marketplace_url=result.get("url"),
	               marketplace_status=result.get("status"), featured_level=cint(result.get("featured_level")),
	               expires_on=result.get("expires_on"), last_payload_hash=digest, sync_attempts=0,
	               last_error=result.get("error"), moderation_notes=result.get("moderation_notes"),
	               warnings="\n".join(result.get("warnings") or []) or None)
	pub.db_set(updates)
	return result


def _keep_history(pub):
	frappe.get_doc({
		"doctype": "Marketplace Publication", "publish": pub.publish, "unit": pub.unit, "property": pub.property,
		"transaction_type": pub.transaction_type, "title": pub.title, "status": TERMINAL, "auto_sync": 0,
		"marketplace_listing": pub.marketplace_listing, "marketplace_url": pub.marketplace_url,
		"marketplace_status": TERMINAL, "expires_on": pub.expires_on, "last_synced_on": pub.last_synced_on,
	}).insert(ignore_permissions=True)


def unpublish(publication, reason="Withdrawn"):
	pub = frappe.get_doc("Marketplace Publication", publication)
	src = {"doctype": pub.publish, "name": pub.unit if pub.publish == "Unit" else pub.property}
	result = client.call("unpublish", {"source": src, "reason": reason}, publication=pub.name)
	pub.db_set({"status": erp_status(result.get("status"), True) if result.get("status") else "Unpublished",
	            "marketplace_status": result.get("status"), "auto_sync": 0})
	return result


def feature(publication, package):
	pub = frappe.get_doc("Marketplace Publication", publication)
	src = {"doctype": pub.publish, "name": pub.unit if pub.publish == "Unit" else pub.property}
	result = client.call("feature_listing", {"source": src, "package": package}, publication=pub.name)
	pub.db_set({"featured_level": cint(result.get("featured_level"))})
	return result


def bulk(names, doctype="Unit", transaction_type=None):
	"""Publish many records in one signed bulk request (needs a plan with bulk publishing)."""
	pubs = [get_or_create(doctype, n, transaction_type) for n in names]
	s = client.settings()
	items = [payload.build(p, s) for p in pubs]
	out = []
	for start in range(0, len(items), 100):
		res = client.call("bulk_upsert", {"items": items[start:start + 100]})
		for pub, r in zip(pubs[start:start + 100], res.get("results") or []):
			if r.get("ok") or r.get("listing"):
				pub.db_set({"status": erp_status(r.get("status"), bool(r.get("listing"))),
					"marketplace_listing": r.get("listing"), "marketplace_url": r.get("url"),
					"marketplace_status": r.get("status"), "last_synced_on": now_datetime(),
					"last_error": r.get("error")})
			else:
				pub.db_set({"status": "Failed", "last_error": cstr(r.get("error"))[:1000]})
			out.append({"publication": pub.name, **r})
	return out


def on_source_update(doc, method=None):
	"""Unit / Property saved: re-sync its publications in the background."""
	if not cint(frappe.db.get_single_value("Marketplace Connector Settings", "enabled")) or \
			not cint(frappe.db.get_single_value("Marketplace Connector Settings", "auto_sync")):
		return
	filters = {"unit": doc.name} if doc.doctype == "Unit" else {"property": doc.name}
	for name in frappe.get_all("Marketplace Publication", filters={**filters, "auto_sync": 1,
	                                                               "status": ["in", ACTIVE]}, pluck="name"):
		frappe.enqueue("thinknxg_estate.marketplace.publisher.sync", queue="short", publication=name,
		               job_id=f"mp_pub_{name}", deduplicate=True, enqueue_after_commit=True)


def retry_failed():
	for name in frappe.get_all("Marketplace Publication", filters={"status": "Failed", "sync_attempts": ["<", 10],
	                                                               "auto_sync": 1}, pluck="name", limit=200):
		sync(name)
		frappe.db.commit()


def _apply_listing_row(row):
	"""Set a publication from the marketplace's own report of one of its listings. Returns the publication name."""
	pub = frappe.db.get_value("Marketplace Publication", {"marketplace_listing": row["name"]})
	if not pub:
		return None
	frappe.db.set_value("Marketplace Publication", pub, {
		"status": erp_status(row["status"]), "marketplace_status": row["status"], "marketplace_url": row.get("url"),
		"featured_level": cint(row.get("featured_level")), "expires_on": row.get("expires_on") or None,
		"moderation_notes": row.get("moderation_notes")})
	return pub


def refresh_statuses():
	"""Scheduled: ask the marketplace for every listing of this installation and show what it answers."""
	if not cint(frappe.db.get_single_value("Marketplace Connector Settings", "enabled")):
		return
	try:
		res = client.call("listing_status", {"sources": []})
	except client.HubError:
		return
	for row in res.get("listings") or []:
		_apply_listing_row(row)
	frappe.db.commit()


def refresh(publication):
	"""Ask the marketplace for one publication's listing (Refresh status). Returns what changed."""
	pub = frappe.get_doc("Marketplace Publication", publication)
	if not pub.marketplace_listing:
		return {"changed": False}
	src = {"doctype": pub.publish, "name": pub.unit if pub.publish == "Unit" else pub.property}
	res = client.call("listing_status", {"sources": [src]}, publication=pub.name)
	before = (pub.status, pub.marketplace_status)
	for row in res.get("listings") or []:
		_apply_listing_row(row)
	pub.reload()
	return {"changed": before != (pub.status, pub.marketplace_status), "status": pub.status,
	        "marketplace_status": pub.marketplace_status}
