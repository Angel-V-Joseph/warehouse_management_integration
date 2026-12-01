# Copyright (c) 2026, Angel and contributors
# For license information, please see license.txt

import frappe
from warehouse_management_integration.api.item import (
	get_item_default_storage_warehouse,
)


def set_purchase_order_storage_locations(doc, method=None):
	"""Sets target warehouse for items in Purchase Order based on Item Master
	storage locations (Item Storage Location) using highest priority / default bin.
	"""
	if not doc.get("items"):
		return

	for row in doc.items:
		if not row.item_code:
			continue

		target_storage_wh = get_item_default_storage_warehouse(
			item_code=row.item_code,
			company=doc.company,
		)

		if target_storage_wh:
			# If target warehouse is empty or is a group warehouse, assign the target storage location
			if not row.warehouse or frappe.db.get_value(
				"Warehouse", row.warehouse, "is_group"
			):
				row.warehouse = target_storage_wh
