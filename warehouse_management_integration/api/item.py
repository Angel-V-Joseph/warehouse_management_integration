# Copyright (c) 2026, Angel and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import cint


@frappe.whitelist()
def get_leaf_warehouses(warehouse_group):
	"""Retrieves all leaf warehouses (is_group = 0) under the specified warehouse group."""
	if not warehouse_group:
		return []

	group_wh = frappe.db.get_value(
		"Warehouse",
		warehouse_group,
		["name", "lft", "rgt", "is_group"],
		as_dict=True,
	)

	if not group_wh:
		return []

	if group_wh.is_group:
		leaf_warehouses = frappe.get_all(
			"Warehouse",
			filters={
				"lft": (">", group_wh.lft),
				"rgt": ("<", group_wh.rgt),
				"is_group": 0,
				"disabled": 0,
			},
			pluck="name",
			order_by="name asc",
		)
		return leaf_warehouses
	else:
		return [group_wh.name]


@frappe.whitelist()
def get_storage_warehouses_query(doctype, txt, searchfield, start, page_len, filters):
	"""Standard search query for Default Storage Warehouse Link field.
	Filters results to only leaf warehouses belonging to the selected warehouse_group.
	"""
	warehouse_group = None
	if isinstance(filters, dict):
		warehouse_group = filters.get("warehouse_group")

	conditions = ["is_group = 0", "disabled = 0"]
	params = {
		"txt": f"%{txt}%",
		"start": cint(start),
		"page_len": cint(page_len) or 20,
	}

	if warehouse_group:
		group_wh = frappe.db.get_value(
			"Warehouse", warehouse_group, ["lft", "rgt"], as_dict=True
		)
		if group_wh:
			conditions.append("lft > %(lft)s AND rgt < %(rgt)s")
			params["lft"] = group_wh.lft
			params["rgt"] = group_wh.rgt
		else:
			return []

	where_clause = " AND ".join(conditions)

	return frappe.db.sql(
		f"""
		SELECT name, warehouse_name, parent_warehouse
		FROM `tabWarehouse`
		WHERE {where_clause}
		  AND (name LIKE %(txt)s OR warehouse_name LIKE %(txt)s)
		ORDER BY name ASC
		LIMIT %(start)s, %(page_len)s
	""",
		params,
	)


@frappe.whitelist()
def get_item_default_storage_warehouse(item_code, company=None, warehouse_group=None):
	"""Returns the default storage warehouse (leaf bin) for the item.

	1. If warehouse_group is provided:
	   - Look for row in Item Storage Location where warehouse_group matches.
	   - If warehouse_group is a leaf warehouse, also check its parent group.
	2. If company is provided:
	   - Look for row where company matches.
	3. Fallback to the first row in Item Storage Location for this item.

	Ordering:
	- is_default DESC (explicit default checked)
	- priority ASC (1 = highest priority, then 2, 3...)
	- idx ASC
	"""
	if not item_code:
		return None

	order_by = "is_default desc, priority asc, idx asc"

	# 1. Try matching with warehouse_group
	if warehouse_group:
		wh_data = frappe.db.get_value(
			"Warehouse", warehouse_group, ["is_group", "parent_warehouse"], as_dict=True
		)
		possible_groups = [warehouse_group]
		if wh_data and wh_data.parent_warehouse:
			possible_groups.append(wh_data.parent_warehouse)

		target = frappe.db.get_value(
			"Item Storage Location",
			{
				"parent": item_code,
				"warehouse_group": ["in", possible_groups],
			},
			"default_storage_warehouse",
			order_by=order_by,
		)
		if target:
			return target

	# 2. Try matching with company
	if company:
		target = frappe.db.get_value(
			"Item Storage Location",
			{"parent": item_code, "company": company},
			"default_storage_warehouse",
			order_by=order_by,
		)
		if target:
			return target

	# 3. Fallback to first row
	target = frappe.db.get_value(
		"Item Storage Location",
		{"parent": item_code},
		"default_storage_warehouse",
		order_by=order_by,
	)
	return target


@frappe.whitelist()
def get_item_storage_locations(item_code, company=None, warehouse_group=None):
	"""Returns all configured storage locations for an item ordered by priority."""
	if not item_code:
		return []

	order_by = "is_default desc, priority asc, idx asc"

	# 1. Try with company and warehouse_group filters
	filters = {"parent": item_code}
	if company:
		filters["company"] = company
	if warehouse_group:
		filters["warehouse_group"] = warehouse_group

	locations = frappe.get_all(
		"Item Storage Location",
		filters=filters,
		fields=[
			"name",
			"company",
			"warehouse_group",
			"default_storage_warehouse",
			"priority",
			"is_default",
			"idx",
		],
		order_by=order_by,
	)

	# 2. Fallback: if company filter yielded no locations, query without company filter
	if not locations and company:
		fallback_filters = {"parent": item_code}
		if warehouse_group:
			fallback_filters["warehouse_group"] = warehouse_group
		locations = frappe.get_all(
			"Item Storage Location",
			filters=fallback_filters,
			fields=[
				"name",
				"company",
				"warehouse_group",
				"default_storage_warehouse",
				"priority",
				"is_default",
				"idx",
			],
			order_by=order_by,
		)

	return locations


@frappe.whitelist()
def get_item_next_priority_storage_warehouse(item_code, company=None, exclude_warehouses=None):
	"""Returns the next priority storage location for an item, excluding already used warehouses."""
	if not item_code:
		return None

	if isinstance(exclude_warehouses, str):
		try:
			exclude_warehouses = frappe.parse_json(exclude_warehouses)
		except Exception:
			exclude_warehouses = [exclude_warehouses]
	if not exclude_warehouses:
		exclude_warehouses = []

	locations = get_item_storage_locations(item_code, company=company)
	# 1. Find the first location not in exclude_warehouses
	for loc in locations:
		wh = loc.default_storage_warehouse
		if wh and wh not in exclude_warehouses:
			return wh

	# 2. Fallback: if all configured locations were used, return the last or first location
	if locations:
		return locations[-1].default_storage_warehouse or locations[0].default_storage_warehouse

	return None


def validate_item_warehouses(doc, method=None):
	"""Server-side validation hook for Item doc:
	Validates each row in custom_storage_locations:
	1. Allows multiple storage locations for an item with priority assignment.
	2. Validates that warehouse_group is a group warehouse (is_group = 1).
	3. Validates that default_storage_warehouse is a leaf warehouse (is_group = 0).
	4. Validates that default_storage_warehouse is a descendant of warehouse_group.
	5. Prevents duplicate storage locations for the same warehouse group.
	6. Ensures at most one default location per warehouse group.
	7. Normalizes priority to positive integer.
	"""
	storage_locations = doc.get("custom_storage_locations", [])
	if not storage_locations:
		return

	locations_seen = set()
	default_groups_seen = set()

	for row in storage_locations:
		if not row.warehouse_group:
			continue

		# Normalize priority
		if not row.get("priority") or cint(row.get("priority")) < 1:
			row.priority = cint(row.idx) or 1
		else:
			row.priority = cint(row.priority)

		loc_key = (row.warehouse_group, row.default_storage_warehouse)
		if row.default_storage_warehouse and loc_key in locations_seen:
			frappe.throw(
				_(
					"Row {0}: Duplicate entry for Storage Warehouse <b>{1}</b> under Warehouse Group <b>{2}</b>."
				).format(row.idx, row.default_storage_warehouse, row.warehouse_group)
			)
		locations_seen.add(loc_key)

		# Ensure only one default per warehouse group
		if row.get("is_default"):
			if row.warehouse_group in default_groups_seen:
				frappe.throw(
					_(
						"Row {0}: Only one default storage warehouse is allowed per Warehouse Group <b>{1}</b>."
					).format(row.idx, row.warehouse_group)
				)
			default_groups_seen.add(row.warehouse_group)

		is_group = frappe.db.get_value("Warehouse", row.warehouse_group, "is_group")
		if not is_group:
			frappe.throw(
				_(
					"Row {0}: Warehouse Group <b>{1}</b> must be a Group Warehouse (is_group = 1)."
				).format(row.idx, row.warehouse_group)
			)

		if row.default_storage_warehouse:
			is_leaf_group = frappe.db.get_value(
				"Warehouse", row.default_storage_warehouse, "is_group"
			)
			if is_leaf_group:
				frappe.throw(
					_(
						"Row {0}: Storage Warehouse <b>{1}</b> must be a Leaf Warehouse (cannot be a group)."
					).format(row.idx, row.default_storage_warehouse)
				)

			group_wh = frappe.db.get_value(
				"Warehouse", row.warehouse_group, ["lft", "rgt"], as_dict=True
			)
			leaf_wh = frappe.db.get_value(
				"Warehouse",
				row.default_storage_warehouse,
				["lft", "rgt"],
				as_dict=True,
			)

			if group_wh and leaf_wh:
				if not (leaf_wh.lft > group_wh.lft and leaf_wh.rgt < group_wh.rgt):
					frappe.throw(
						_(
							"Row {0}: Storage Warehouse <b>{1}</b> does not belong to the selected Warehouse Group <b>{2}</b>."
						).format(
							row.idx,
							row.default_storage_warehouse,
							row.warehouse_group,
						)
					)
