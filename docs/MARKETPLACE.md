# thinkNXG Estate Marketplace

The **Estate Marketplace** module publishes Properties and Units to
[thinkNXG Estate Marketplace](https://github.com/thinknxg/thinkNXG-Estate-Marketplace) — a multi-publisher
property portal — and brings the leads it generates into Estate CRM as RE Leads. It works like the
Property Finder / Bayut feeds, but through a signed API: the marketplace validates each property immediately
and reports the result back on the record.

Code: `thinknxg_estate/marketplace/` · DocTypes: `thinknxg_estate/estate_marketplace/`

| DocType | |
|---|---|
| Marketplace Connector Settings | Marketplace address, API key/secret, webhook secret, installation ID, lead delivery mode, publishing defaults, default agent, category and location maps |
| Marketplace Publication | One per offer (listing) of a Unit or Property, so a record that was rented or sold and offered again has several, the earlier ones *Archived*: transaction type, status, marketplace listing and URL, moderation notes, featured level, expiry, overrides (title, price, currency, category, description), last error |
| Marketplace Lead Link | One per marketplace lead (unique UID) → RE Lead; makes intake idempotent |
| Marketplace Category Map, Location Map | Child tables of the settings |
| Marketplace Connector Log | Every call to and from the marketplace |

RE Lead has a **Marketplace** section (`marketplace_lead_uid`, `marketplace_listing_url`).

## Connect

1. The company needs a marketplace account on a plan that includes thinkNXG Estate ERP publishing.
   In the marketplace portal → *Integrations*, create an installation with this site's `https://` address.
   The portal shows the installation ID, API key, API secret and webhook secret **once**.
2. Here: **Marketplace Connector Settings** → enable, enter the marketplace address and the four values,
   choose lead delivery (*Push*, *Pull* or *Push and Pull*), set defaults → **Test connection**.
   The status becomes *Connected* and the plan's limits are shown.

## Publish

* **Property / Unit form → Marketplace**: *Publish for rent*, *Publish for sale*, *Sync now*, *Feature*
  (spends featured credits on the marketplace), *Unpublish*, *Refresh status*, *View on marketplace*.
* **Offering a property again.** When a unit is Occupied (or a property Sold) the marketplace listing is archived.
  Make it available again and press **Publish again for rent / sale**: a *new* listing is created and the
  earlier one stays on the marketplace as history. The form lists the earlier listings. Pressing the button
  while the record is still rented or sold changes nothing.
* The status on the form is what the marketplace reported for that listing (on publishing, on *Refresh status*,
  when the form opens, hourly, and by status webhook), never an assumption.
* **Property / Unit list → Actions → Publish to marketplace (rent / sale)** for many records at once
  (the plan must include bulk publishing).
* With *Sync Changes Automatically*, saving a published Unit or Property re-sends it when its content
  changed (price, details, photos, availability). The marketplace updates the same listing — never a duplicate.
* A Unit that becomes Occupied, or a Property with a current lease, is taken off the marketplace as *Rented*;
  a sold Property as *Sold*.

What is sent: category, title, description, price and period, currency, location (country/city/area or a
mapped path), coordinates (or area only with *Hide Exact Location*), bedrooms, bathrooms, area, furnishing,
parking, permit number, completion status, amenities, public photos and the default agent.
**Tenants, leases, owners, KYC, finance and private files are never sent.**

## Leads

Enquiries, viewing requests and rental applications for published listings arrive as signed webhooks
(`/api/method/thinknxg_estate.marketplace.api.receive`) or are pulled every 15 minutes. Each becomes an
RE Lead with source *thinkNXG Marketplace*, unit of interest, interest type, the enquiry text, preferred
viewing time and the listing link. A lead from someone already in the CRM (same mobile or email, not
disqualified) is added to that RE Lead as a comment instead of creating a duplicate. Redelivered leads are
ignored.

## Scheduled jobs

| When | Job |
|---|---|
| every 15 min | `marketplace.leads.pull` (when lead delivery includes Pull) |
| hourly | `marketplace.publisher.retry_failed`, `marketplace.publisher.refresh_statuses` |

## Sites that used the standalone connector app

Earlier test deployments ran this as a separate app, `thinknxg_estate_connector`. Remove it from the bench
without uninstalling (`bench --site SITE remove-from-installed-apps thinknxg_estate_connector`, then delete it
from `sites/apps.txt` and `apps/`) and run `bench --site SITE migrate`. Patch
`v1_4.adopt_marketplace_connector` moves its DocTypes and data into this module and replaces its RE Lead
custom fields with the standard ones (values kept).

## Tests

```bash
bench --site TEST_SITE run-tests --app thinknxg_estate --module thinknxg_estate.tests.test_marketplace_connector
```

`thinknxg_estate/tests/e2e_marketplace.py` holds the ERP-side steps of the cross-site end-to-end run kept in the
marketplace repository (`scripts/e2e/run.sh`).
