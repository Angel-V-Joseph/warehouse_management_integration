// Copyright (c) 2026, Angel and contributors
// For license information, please see license.txt

frappe.ui.form.on("Purchase Order", {
	setup: function (frm) {
		// Filter Target Warehouse to leaf warehouses of the company
		frm.set_query("warehouse", "items", function () {
			return {
				filters: {
					is_group: 0,
					disabled: 0,
					company: frm.doc.company || undefined,
				},
			};
		});
	},
});

frappe.ui.form.on("Purchase Order Item", {
	item_code: function (frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		if (!row.item_code) return;

		// Use frappe.after_ajax to ensure standard get_item_details has completed,
		// then apply the Item Master's configured Storage Location based on priority.
		frappe.after_ajax(function () {
			frappe.call({
				method: "warehouse_management_integration.api.item.get_item_default_storage_warehouse",
				args: {
					item_code: row.item_code,
					company: frm.doc.company,
				},
				callback: function (r) {
					if (r && r.message) {
						frappe.model.set_value(cdt, cdn, "warehouse", r.message);
					}
				},
			});
		});
	},
});
