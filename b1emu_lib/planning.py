"""Project open inventory movements and calculate warehouse MRP recommendations."""

from collections import defaultdict
from datetime import date
from graphlib import TopologicalSorter

from .production import DISASSEMBLY, _order_date
from .state import _MAX_ENTRY, _as_number, _invalid, _quantity


_BUY = "bom_Buy"
_MAKE = "bom_Make"
ITEM_PLAN_FIELDS = {
    "ProcurementMethod": "procurement_method", "LeadTime": "lead_time",
    "MinOrderQuantity": "minimum_order_quantity", "OrderMultiple": "order_multiple",
}


def set_item_plan(db, company, item, payload):
    updates = {}
    for field, column in ITEM_PLAN_FIELDS.items():
        if field not in payload:
            continue
        value = payload[field]
        if field == "ProcurementMethod":
            if value not in (_BUY, _MAKE):
                raise _invalid(f"ProcurementMethod must be {_BUY} or {_MAKE}.")
        elif field == "LeadTime":
            if type(value) is not int or not 0 <= value <= _MAX_ENTRY:
                raise _invalid("LeadTime must be a nonnegative 32-bit number of calendar days.")
        else:
            value = _quantity(value, allow_zero=True)
        updates[column] = value
    if updates:
        assignments = ", ".join(f"{column} = ?" for column in updates)
        db.execute(f"UPDATE items SET {assignments} WHERE company = ? AND code = ?", (*updates.values(), company, item))


def item_plan_fields(row):
    return {field: _as_number(row[column]) if field in {"MinOrderQuantity", "OrderMultiple"} else row[column]
            for field, column in ITEM_PLAN_FIELDS.items() if row[column] is not None}


def _open_flows(db, company, item=None):
    """Yield inventory-unit supply (positive) and demand (negative)."""
    open_orders = """SELECT line.item_code, line.warehouse_code, COALESCE(terms.due_date, header.doc_date) AS flow_date,
                            COALESCE(line.remaining_inventory_quantity, line.remaining) * {direction} AS quantity
                     FROM {table}_lines line JOIN {table} header USING (company, entry)
                     LEFT JOIN finance_document_terms terms ON terms.company = header.company
                          AND terms.document = header.entry AND terms.entity = '{entity}'
                     WHERE line.company = :company AND line.remaining > 0
                       AND NOT header.cancelled AND NOT header.manually_closed {inventory_only}"""
    rows = db.execute(f"""
        WITH production AS (
            SELECT *, COALESCE(start_date, MIN(posting_date, due_date)) AS start,
                   CASE order_type WHEN :disassembly THEN -1 ELSE 1 END AS direction
            FROM production_orders WHERE company = :company AND status IN ('boposPlanned', 'boposReleased')
        ), flows AS (
            {open_orders.format(table="purchase_orders", entity="PurchaseOrders", direction=1, inventory_only="")}
            UNION ALL
            {open_orders.format(table="sales_orders", entity="Orders", direction=-1, inventory_only="")}
            UNION ALL
            {open_orders.format(table="sales_return_requests", entity="ReturnRequest", direction=1,
                                inventory_only="AND NOT line.without_inventory_movement")}
            UNION ALL
            SELECT item_code, warehouse_code, CASE direction WHEN -1 THEN start ELSE due_date END,
                   direction * (planned_quantity - completed_quantity - rejected_quantity)
            FROM production
            UNION ALL
            SELECT line.item_code, line.warehouse_code,
                   CASE WHEN line.byproduct OR order_header.direction = -1 THEN due_date ELSE start END,
                   CASE WHEN line.byproduct THEN 1 ELSE -order_header.direction END
                   * (line.planned_quantity - line.issued_quantity)
            FROM production_order_lines line JOIN production order_header USING (company, entry)
        )
        SELECT * FROM flows WHERE quantity <> 0 AND (:item IS NULL OR item_code = :item)
    """, {"company": company, "item": item, "disassembly": DISASSEMBLY})
    yield from rows


def availability(db, company, item=None):
    balances = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    for code, warehouse, _, quantity in _open_flows(db, company, item):
        field = "Ordered" if quantity > 0 else "Committed"
        balances[code][warehouse][field] += abs(quantity)
    return {
        code: {warehouse: {name: _as_number(value) for name, value in quantities.items()}
               for warehouse, quantities in warehouses.items()}
        for code, warehouses in balances.items()
    }


def material_requirements(db, company, through):
    through = _order_date(through, "ThroughDate")
    events = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    for item, warehouse, due, quantity in _open_flows(db, company):
        if due <= through:
            events[item][warehouse][due] += quantity
    stock = {(item, warehouse): int(quantity) for item, warehouse, quantity in db.execute(
        "SELECT item_code, warehouse_code, quantity FROM inventory WHERE company = ?", (company,),
    )}
    items = {row["code"]: row for row in db.execute("SELECT * FROM items WHERE company = ?", (company,))}
    trees = defaultdict(list)
    graph = TopologicalSorter()
    for item in sorted(events):
        graph.add(item)
    for row in db.execute("""SELECT tree.code, tree.quantity AS parent_quantity, line.*
                             FROM product_trees tree LEFT JOIN product_tree_lines line
                             ON line.company = tree.company AND line.code = tree.code AND NOT line.byproduct
                             WHERE tree.company = ? ORDER BY tree.code, line.line_number""", (company,)):
        components = trees[row["code"]]
        if row["item_code"] is not None:
            components.append(row)
            graph.add(row["item_code"], row["code"])

    recommendations = []
    for item in graph.static_order():
        settings = items[item]
        components = trees.get(item, ())
        procurement = settings["procurement_method"] or (_MAKE if item in trees else _BUY)
        multiple = settings["order_multiple"] or 1
        minimum = settings["minimum_order_quantity"] or 0
        lead = settings["lead_time"] or 0
        for warehouse, quantities in sorted(events[item].items()):
            available = stock.get((item, warehouse), 0)
            for due, change in sorted(quantities.items()):
                available += change
                if available >= 0:
                    continue
                quantity = ((max(-available, minimum) + multiple - 1) // multiple) * multiple
                available += quantity
                start = date.fromordinal(max(1, date.fromisoformat(due).toordinal() - lead)).isoformat()
                make = procurement == _MAKE
                recommendation = {"ItemCode": item, "WarehouseCode": warehouse, "DueDate": due, "StartDate": start,
                                  "Quantity": _as_number(quantity), "OrderType": "ProductionOrder" if make else "PurchaseOrder"}
                recommendations.append(recommendation)
                if not make:
                    continue
                if item not in trees:
                    recommendation["MissingBillOfMaterials"] = True
                for component in components:
                    parent_quantity = component["parent_quantity"]
                    dependent = ((component["quantity"] * quantity + parent_quantity // 2) // parent_quantity
                                 + (component["additional_quantity"] or 0))
                    events[component["item_code"]][component["warehouse"] or warehouse][start] -= dependent
    return {"ThroughDate": through, "Recommendations": sorted(
        recommendations, key=lambda row: (row["DueDate"], row["ItemCode"], row["WarehouseCode"]),
    )}
