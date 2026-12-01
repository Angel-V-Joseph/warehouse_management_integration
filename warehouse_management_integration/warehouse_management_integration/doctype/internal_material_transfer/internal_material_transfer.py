# Copyright (c) 2026, Angel and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_link_to_form


class InternalMaterialTransfer(Document):
	def validate(self):
		self.validate_warehouse_groups()
		self.validate_material_request()
		self.set_default_transit_warehouse()
		self.validate_and_calculate_items()

	def validate_warehouse_groups(self):
		if not self.source_warehouse_group:
			frappe.throw(_("Please select a Source Warehouse Group."))

		if not self.target_warehouse_group:
			frappe.throw(_("Please select a Target Warehouse Group."))

		if self.source_warehouse_group == self.target_warehouse_group:
			frappe.throw(_("Source Warehouse Group and Target Warehouse Group cannot be the same."))

		# Verify source is a group warehouse
		src_is_group = frappe.db.get_value("Warehouse", self.source_warehouse_group, "is_group")
		if not src_is_group:
			frappe.throw(
				_("Source Warehouse '{0}' must be a Group Warehouse (is_group = 1).").format(
					self.source_warehouse_group
				)
			)

		# Verify target is a group warehouse
		tgt_is_group = frappe.db.get_value("Warehouse", self.target_warehouse_group, "is_group")
		if not tgt_is_group:
			frappe.throw(
				_("Target Warehouse '{0}' must be a Group Warehouse (is_group = 1).").format(
					self.target_warehouse_group
				)
			)

	def validate_material_request(self):
		if not self.material_request:
			frappe.throw(_("Please select a Material Request."))

		mr = frappe.db.get_value(
			"Material Request",
			self.material_request,
			["docstatus", "material_request_type", "company"],
			as_dict=True,
		)
		if not mr:
			frappe.throw(_("Material Request {0} not found.").format(self.material_request))

		if mr.docstatus != 1:
			frappe.throw(_("Material Request {0} must be submitted.").format(self.material_request))

		if mr.material_request_type != "Material Transfer":
			frappe.throw(
				_("Material Request {0} must be of type 'Material Transfer'.").format(
					self.material_request
				)
			)

		per_ordered = flt(frappe.db.get_value("Material Request", self.material_request, "per_ordered"))
		if per_ordered >= 100.0:
			frappe.throw(
				_("Material Request {0} has already been fully transferred (100% completed).").format(
					self.material_request
				)
			)

		if mr.company and not self.company:
			self.company = mr.company

	def set_default_transit_warehouse(self):
		if not self.in_transit_warehouse:
			transit_wh = frappe.db.get_value(
				"Warehouse",
				{"warehouse_type": "Transit", "company": self.company, "disabled": 0},
				"name",
			)
			if transit_wh:
				self.in_transit_warehouse = transit_wh

	def validate_and_calculate_items(self):
		if not self.items:
			frappe.throw(_("Please add items to transfer."))

		# Cache descendant leaf warehouses for source_warehouse_group
		group_node = frappe.db.get_value(
			"Warehouse", self.source_warehouse_group, ["lft", "rgt"], as_dict=True
		)
		valid_leaf_bins = set()
		if group_node:
			valid_leaf_bins = set(
				frappe.db.get_list(
					"Warehouse",
					filters={
						"lft": [">=", group_node.lft],
						"rgt": ["<=", group_node.rgt],
						"is_group": 0,
						"disabled": 0,
					},
					pluck="name",
				)
			)

		total_transfer_qty = 0.0

		for row in self.items:
			row.target_warehouse_group = self.target_warehouse_group
			row.requested_qty = flt(row.requested_qty)
			row.transfer_qty = flt(row.transfer_qty)
			row.available_qty = flt(row.available_qty)
			row.difference_qty = row.transfer_qty - row.requested_qty

			if row.transfer_qty > 0:
				if not row.source_bin:
					frappe.throw(
						_("Row {0}: Source Bin is required for item {1} when Transfer Qty > 0.").format(
							row.idx, row.item_code
						)
					)

				bin_is_group = frappe.db.get_value("Warehouse", row.source_bin, "is_group")
				if bin_is_group:
					frappe.throw(
						_(
							"Row {0}: Source Bin '{1}' cannot be a Group Warehouse. It must be a leaf bin."
						).format(row.idx, row.source_bin)
					)

				if valid_leaf_bins and row.source_bin not in valid_leaf_bins:
					frappe.throw(
						_(
							"Row {0}: Source Bin '{1}' does not belong to Source Warehouse Group '{2}'."
						).format(row.idx, row.source_bin, self.source_warehouse_group)
					)

				if row.transfer_qty > row.available_qty:
					frappe.throw(
						_(
							"Row {0}: Transfer Qty ({1}) cannot exceed Available Qty ({2}) in bin '{3}' for item {4}."
						).format(
							row.idx,
							row.transfer_qty,
							row.available_qty,
							row.source_bin,
							row.item_code,
						)
					)

				total_transfer_qty += row.transfer_qty

		# Validate that total transfer quantity for each MR item does not exceed remaining unfulfilled quantity
		mr_transfer_totals = {}
		for row in self.items:
			if row.material_request_item and row.transfer_qty > 0:
				mr_transfer_totals[row.material_request_item] = (
					mr_transfer_totals.get(row.material_request_item, 0.0) + flt(row.transfer_qty)
				)

		for mr_item_id, total_xfer in mr_transfer_totals.items():
			mr_item_info = frappe.db.get_value(
				"Material Request Item",
				mr_item_id,
				["item_code", "qty", "ordered_qty"],
				as_dict=True,
			)
			if mr_item_info:
				allowed_pending = max(0.0, flt(mr_item_info.qty) - flt(mr_item_info.ordered_qty))
				if total_xfer > allowed_pending:
					frappe.throw(
						_(
							"Total Transfer Qty ({0}) for item '{1}' cannot be greater than remaining requested quantity ({2}) in Material Request {3} (Total Requested: {4}, Already Transferred: {5})."
						).format(
							total_xfer,
							mr_item_info.item_code,
							allowed_pending,
							self.material_request,
							mr_item_info.qty,
							mr_item_info.ordered_qty,
						)
					)

		if self.docstatus == 1 and total_transfer_qty <= 0:
			frappe.throw(_("Cannot submit transfer when total Transfer Qty is 0."))

	def on_submit(self):
		self.db_set("status", "Submitted")
		self.make_stock_entry()

	def make_stock_entry(self):
		"""Creates and submits an ERPNext Stock Entry (Material Transfer)."""
		if self.stock_entry:
			frappe.msgprint(_("Stock Entry {0} is already created.").format(self.stock_entry))
			return

		se = frappe.new_doc("Stock Entry")
		se.purpose = "Material Transfer"
		se.stock_entry_type = "Material Transfer"
		se.company = self.company
		se.posting_date = self.posting_date
		se.material_request = self.material_request

		# Transit warehouse handling
		if self.in_transit_warehouse:
			se.add_to_transit = 1
			se.to_warehouse = self.in_transit_warehouse

		has_items = False
		for row in self.items:
			if flt(row.transfer_qty) > 0:
				has_items = True
				se.append(
					"items",
					{
						"item_code": row.item_code,
						"item_name": row.item_name,
						"description": row.description or row.item_name,
						"qty": flt(row.transfer_qty),
						"transfer_qty": flt(row.transfer_qty),
						"stock_uom": row.stock_uom,
						"uom": row.stock_uom,
						"conversion_factor": 1.0,
						"s_warehouse": row.source_bin,
						"t_warehouse": self.in_transit_warehouse if self.in_transit_warehouse else None,
						"material_request": self.material_request,
						"material_request_item": row.material_request_item,
					},
				)

		if not has_items:
			frappe.throw(_("No items with Transfer Qty > 0 to create Stock Entry."))

		se.insert()
		se.submit()

		self.db_set("stock_entry", se.name)
		self.db_set("status", "Transferred")

		link = get_link_to_form("Stock Entry", se.name)
		frappe.msgprint(
			_("Stock Entry {0} (Material Transfer) created and submitted successfully.").format(link),
			alert=True,
		)

	def on_cancel(self):
		if self.stock_entry:
			se_docstatus = frappe.db.get_value("Stock Entry", self.stock_entry, "docstatus")
			if se_docstatus == 1:
				se = frappe.get_doc("Stock Entry", self.stock_entry)
				se.flags.ignore_links = True
				se.cancel()
		self.db_set("status", "Cancelled")


@frappe.whitelist()
def get_items_from_material_request(
	material_request, source_warehouse_group, target_warehouse_group=None, current_doc=None
):
	"""
	Fetches items from Material Request and finds available stock in leaf warehouses
	under source_warehouse_group. If stock is spread across multiple bins, creates
	multiple rows splitting the transfer qty accordingly.
	"""
	if not material_request or not source_warehouse_group:
		return []

	# Get all leaf warehouses under source_warehouse_group
	group_node = frappe.db.get_value(
		"Warehouse", source_warehouse_group, ["lft", "rgt"], as_dict=True
	)
	if not group_node:
		frappe.throw(_("Source Warehouse Group '{0}' not found.").format(source_warehouse_group))

	leaf_warehouses = frappe.db.get_list(
		"Warehouse",
		filters={
			"lft": [">=", group_node.lft],
			"rgt": ["<=", group_node.rgt],
			"is_group": 0,
			"disabled": 0,
		},
		pluck="name",
		order_by="name asc",
	)

	if not leaf_warehouses:
		frappe.msgprint(
			_("No leaf storage bins found under Source Warehouse Group '{0}'.").format(
				source_warehouse_group
			),
			alert=True,
		)

	# Fetch Material Request Items
	mr_items = frappe.get_all(
		"Material Request Item",
		filters={"parent": material_request},
		fields=[
			"name",
			"item_code",
			"item_name",
			"description",
			"qty",
			"ordered_qty",
			"uom",
			"stock_uom",
			"warehouse",
		],
		order_by="idx asc",
	)

	result_rows = []

	for mr_item in mr_items:
		mr_qty = flt(mr_item.qty)
		already_ordered = flt(mr_item.ordered_qty)
		pending_qty = max(0.0, mr_qty - already_ordered)

		if pending_qty <= 0:
			continue

		requested_qty = pending_qty
		remaining_needed = requested_qty

		# Find available stock in leaf bins
		bins = []
		if leaf_warehouses:
			bins = frappe.get_all(
				"Bin",
				filters={
					"item_code": mr_item.item_code,
					"warehouse": ["in", leaf_warehouses],
				},
				fields=["warehouse", "actual_qty", "reserved_qty"],
				order_by="actual_qty desc",
			)

		available_bins = []
		for b in bins:
			avail = max(0.0, flt(b.actual_qty) - flt(b.reserved_qty))
			if avail > 0:
				available_bins.append({"warehouse": b.warehouse, "available_qty": avail})

		if available_bins:
			for b in available_bins:
				if remaining_needed <= 0:
					break

				alloc_transfer = min(b["available_qty"], remaining_needed)
				alloc_req = alloc_transfer
				remaining_needed -= alloc_transfer

				result_rows.append(
					{
						"item_code": mr_item.item_code,
						"item_name": mr_item.item_name,
						"description": mr_item.description,
						"material_request_item": mr_item.name,
						"source_bin": b["warehouse"],
						"target_warehouse_group": target_warehouse_group,
						"requested_qty": alloc_req,
						"available_qty": b["available_qty"],
						"transfer_qty": alloc_transfer,
						"difference_qty": 0.0,
						"stock_uom": mr_item.stock_uom or mr_item.uom,
						"conversion_factor": 1.0,
					}
				)

			# If there is remaining unfulfilled quantity after checking all bins
			if remaining_needed > 0:
				if result_rows and result_rows[-1]["item_code"] == mr_item.item_code:
					# Add the remaining shortfall to the last row's requested_qty
					result_rows[-1]["requested_qty"] += remaining_needed
					result_rows[-1]["difference_qty"] = (
						result_rows[-1]["transfer_qty"] - result_rows[-1]["requested_qty"]
					)
				else:
					# No bin was used yet
					result_rows.append(
						{
							"item_code": mr_item.item_code,
							"item_name": mr_item.item_name,
							"description": mr_item.description,
							"material_request_item": mr_item.name,
							"source_bin": leaf_warehouses[0] if leaf_warehouses else None,
							"target_warehouse_group": target_warehouse_group,
							"requested_qty": requested_qty,
							"available_qty": 0.0,
							"transfer_qty": 0.0,
							"difference_qty": -requested_qty,
							"stock_uom": mr_item.stock_uom or mr_item.uom,
							"conversion_factor": 1.0,
						}
					)
		else:
			# No available stock in any bin under this source group
			result_rows.append(
				{
					"item_code": mr_item.item_code,
					"item_name": mr_item.item_name,
					"description": mr_item.description,
					"material_request_item": mr_item.name,
					"source_bin": leaf_warehouses[0] if leaf_warehouses else None,
					"target_warehouse_group": target_warehouse_group,
					"requested_qty": requested_qty,
					"available_qty": 0.0,
					"transfer_qty": 0.0,
					"difference_qty": -requested_qty,
					"stock_uom": mr_item.stock_uom or mr_item.uom,
					"conversion_factor": 1.0,
				}
			)

	if not result_rows and mr_items:
		frappe.msgprint(
			_("All items in Material Request '{0}' have already been fully transferred.").format(
				material_request
			),
			indicator="orange",
			title=_("Already Transferred"),
		)

	return result_rows


@frappe.whitelist()
def get_target_warehouse_group_from_mr(material_request):
	"""Returns the parent group warehouse for the target warehouse in the Material Request."""
	if not material_request:
		return None

	target_wh = frappe.db.get_value("Material Request", material_request, "set_warehouse")
	if not target_wh:
		target_wh = frappe.db.get_value(
			"Material Request Item", {"parent": material_request}, "warehouse"
		)

	if target_wh:
		wh_data = frappe.db.get_value(
			"Warehouse", target_wh, ["is_group", "parent_warehouse"], as_dict=True
		)
		if wh_data:
			if wh_data.is_group:
				return target_wh
			elif wh_data.parent_warehouse:
				return wh_data.parent_warehouse

	return None


@frappe.whitelist()
def get_source_leaf_bins(doctype, txt, searchfield, start, page_len, filters):
	"""Filter query for source_bin: returns leaf warehouses under source_warehouse_group."""
	source_group = filters.get("source_warehouse_group") if filters else None
	if not source_group:
		return frappe.db.sql(
			"""
			SELECT name, warehouse_name
			FROM `tabWarehouse`
			WHERE is_group = 0 AND disabled = 0 AND name LIKE %(txt)s
			ORDER BY name ASC LIMIT %(page_len)s OFFSET %(start)s
			""",
			{"txt": f"%{txt}%", "page_len": page_len, "start": start},
		)

	group_node = frappe.db.get_value("Warehouse", source_group, ["lft", "rgt"], as_dict=True)
	if not group_node:
		return []

	return frappe.db.sql(
		"""
		SELECT name, warehouse_name
		FROM `tabWarehouse`
		WHERE lft >= %(lft)s AND rgt <= %(rgt)s AND is_group = 0 AND disabled = 0 AND name LIKE %(txt)s
		ORDER BY name ASC LIMIT %(page_len)s OFFSET %(start)s
		""",
		{
			"lft": group_node.lft,
			"rgt": group_node.rgt,
			"txt": f"%{txt}%",
			"page_len": page_len,
			"start": start,
		},
	)
