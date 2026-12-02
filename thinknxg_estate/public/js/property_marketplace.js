// Marketplace buttons on Property and Unit forms (thinkNXG Estate Marketplace).
(function () {
	const PKGS = ["Featured Listing - 7 Days", "Featured Listing - 30 Days", "Premium Listing - 30 Days",
		"Spotlight Listing - 7 Days", "Homepage Featured - 7 Days", "Top Search Placement - 15 Days"];
	function setup(frm) {
		if (frm.is_new()) return;
		frappe.call({ method: "thinknxg_estate.marketplace.api.publication_for", args: { doctype: frm.doctype, name: frm.doc.name } })
			.then((r) => {
				const m = r.message || {};
				if (!m.enabled) return;
				const pub = m.publication;
				const open = pub && m.is_open;   // an Archived (Sold / Rented) offer is history: offering again starts a new listing
				const group = __("Marketplace");
				const publish = (txn) => frappe.call({ method: "thinknxg_estate.marketplace.api.publish", freeze: true,
					args: { doctype: frm.doctype, name: frm.doc.name, transaction_type: txn } }).then((x) => {
					const res = x.message || {};
					if (res.error) frappe.msgprint({ title: __("Marketplace"), message: res.error, indicator: "orange" });
					else frappe.show_alert({ message: __("Marketplace: {0}", [res.status]) + ((res.warnings || []).length ? " — " + res.warnings[0] : ""), indicator: res.status === "Published" ? "green" : "orange" });
					frm.reload_doc();
				});
				frm.add_custom_button(open ? __("Sync now") : (pub ? __("Publish again for rent") : __("Publish for rent")),
					() => publish(open ? null : "Rent"), group);
				if (!open) frm.add_custom_button(pub ? __("Publish again for sale") : __("Publish for sale"), () => publish("Sale"), group);
				if (pub) {
					if (pub.marketplace_url) frm.add_web_link(pub.marketplace_url, __("View on marketplace"));
					// what the marketplace itself last reported for this listing
					frm.dashboard.add_comment(__("Marketplace: {0}{1}", [pub.marketplace_status || pub.status,
						pub.last_error ? " — " + pub.last_error : ""]), pub.marketplace_status === "Published" ? "green" : "orange", true);
				}
				if ((m.history || []).length) {
					const rows = m.history.map((h) => `<a href="/desk/marketplace-publication/${encodeURIComponent(h.name)}">${frappe.utils.escape_html(h.name)}</a> (${frappe.utils.escape_html(h.marketplace_status || h.status)})`);
					frm.dashboard.add_comment(__("Earlier marketplace listings: {0}", [rows.join(", ")]), "blue", true);
				}
				if (open) {
					frm.add_custom_button(__("Refresh status"), () => refresh(frm, pub, true), group);
					frm.add_custom_button(__("Feature"), () => frappe.prompt({ fieldname: "package", fieldtype: "Select", options: PKGS.join("\n"),
						label: __("Placement (paid with featured credits)"), reqd: 1 }, (v) => frappe.call({ method: "thinknxg_estate.marketplace.api.feature",
						args: { publication: pub.name, package: v.package }, freeze: true }).then(() => { frappe.show_alert(__("Featured")); frm.reload_doc(); })), group);
					frm.add_custom_button(__("Unpublish"), () => frappe.confirm(__("Take this off the marketplace?"), () =>
						frappe.call({ method: "thinknxg_estate.marketplace.api.unpublish", args: { publication: pub.name } }).then(() => frm.reload_doc())), group);
					if (pub.marketplace_listing) refresh(frm, pub, false);
				}
			});
	}
	// Ask the marketplace for the listing's state; the form shows its answer, never an assumption.
	function refresh(frm, pub, loud) {
		frappe.call({ method: "thinknxg_estate.marketplace.api.refresh_status", args: { publication: pub.name } }).then((r) => {
			const res = r.message || {};
			if (res.error && loud) frappe.msgprint({ title: __("Marketplace"), message: res.error, indicator: "orange" });
			else if (res.changed) frm.reload_doc();
			else if (loud) frappe.show_alert({ message: __("Marketplace: {0}", [res.marketplace_status || res.status]), indicator: "green" });
		});
	}
	frappe.ui.form.on("Property", { refresh: setup });
	frappe.ui.form.on("Unit", { refresh: setup });
})();
