"""Query the declared Phase 2 OData subset over a company-scoped read."""

import operator
import re
from datetime import date, time
from urllib.parse import parse_qsl, quote, urlencode

from .valuation import JOURNAL_TYPES, METHODS
from .finance_api import FINANCE_ENTITIES, TERM_FIELDS


class QueryError(ValueError):
    """An unsupported or malformed query option."""


_MOVEMENT_FIELDS = {
    "DocEntry": "integer",
    "DocNum": "integer",
    "DocDate": "date",
    "DocumentStatus": "status",
    "UpdateDate": "date",
    "UpdateTime": "time",
}
_DOCUMENT_FIELDS = {
    **_MOVEMENT_FIELDS,
    **TERM_FIELDS,
    "CardCode": "string",
    "Comments": "string",
    "Cancelled": "yes_no",
    "CancelStatus": "cancel_status",
    "DocumentLines": "collection",
}
_COUNT_FIELDS = {
    "DocumentEntry": "integer",
    "DocumentNumber": "integer",
    "CountDate": "date",
    "CountTime": "time",
}
_NUMBER_FIELDS = {
    "DocEntry": "integer", "ItemCode": "string", "ItemDescription": "string", "SystemNumber": "integer",
    "ManufacturingDate": "date", "ExpirationDate": "date",
}
_FIELDS = {
    **{entity: definition[2] for entity, definition in FINANCE_ENTITIES.items()},
    "BusinessPartners": {"CardCode": "string", "CardName": "string", "CardType": "card_type"},
    "Warehouses": {"WarehouseCode": "string", "WarehouseName": "string", "EnableBinLocations": "yes_no",
                   "DefaultBin": "integer", "DefaultBinEnforced": "yes_no", "StockAccount": "string"},
    "BinLocations": {"AbsEntry": "integer", "BinCode": "string", "Warehouse": "string"},
    "BatchNumberDetails": {**_NUMBER_FIELDS, "Batch": "string"},
    "SerialNumberDetails": {**_NUMBER_FIELDS, "SerialNumber": "string"},
    "JournalEntries": {"JdtNum": "integer", "OriginalJournal": "journal_type", "Original": "integer",
                       "BaseReference": "string", "ReferenceDate": "date", "JournalEntryLines": "collection"},
    "MaterialRevaluation": {"DocEntry": "integer", "DocNum": "integer", "DocDate": "date", "RevalType": "string",
                            "Comments": "string", "JournalMemo": "string", "Reference1": "string", "Reference2": "string",
                            "TransNum": "integer", "MaterialRevaluationLines": "collection"},
    "Items": {
        "ItemCode": "string", "ItemName": "string", "ItemWarehouseInfoCollection": "collection",
        "UoMGroupEntry": "integer", "InventoryUoMEntry": "integer",
        "DefaultPurchasingUoMEntry": "integer", "DefaultSalesUoMEntry": "integer",
        "ManageBatchNumbers": "yes_no", "ManageSerialNumbers": "yes_no",
        "CostAccountingMethod": "inventory_method", "AvgStdPrice": "number",
        "ProcurementMethod": "procurement_method", "LeadTime": "integer",
        "MinOrderQuantity": "number", "OrderMultiple": "number",
    },
    "UnitOfMeasurements": {
        "AbsEntry": "integer", "Code": "string", "Name": "string", "InternationalSymbol": "string",
    },
    "UnitOfMeasurementGroups": {
        "AbsEntry": "integer", "Code": "string", "Name": "string",
        "BaseUoM": "integer", "UoMGroupDefinitionCollection": "collection",
    },
    "PurchaseOrders": _DOCUMENT_FIELDS,
    "PurchaseDeliveryNotes": _DOCUMENT_FIELDS,
    "InventoryGenEntries": {**_MOVEMENT_FIELDS, "DocumentLines": "collection", "Comments": "string"},
    "InventoryGenExits": {**_MOVEMENT_FIELDS, "DocumentLines": "collection", "Comments": "string"},
    "PurchaseReturns": {**_MOVEMENT_FIELDS, "CardCode": "string", "DocumentLines": "collection"},
    "StockTransfers": {
        **_MOVEMENT_FIELDS, "FromWarehouse": "string", "ToWarehouse": "string",
        "StockTransferLines": "collection",
    },
    "InventoryCountings": {
        **_COUNT_FIELDS, "DocumentStatus": "count_status", "InventoryCountingLines": "collection",
    },
    "InventoryPostings": {**_COUNT_FIELDS, "PostingDate": "date", "InventoryPostingLines": "collection"},
    "Orders": _DOCUMENT_FIELDS,
    "DeliveryNotes": _DOCUMENT_FIELDS,
    "Invoices": _DOCUMENT_FIELDS,
    "Returns": _DOCUMENT_FIELDS,
    "ReturnRequest": _DOCUMENT_FIELDS,
    "CreditNotes": _DOCUMENT_FIELDS,
    "PurchaseInvoices": _DOCUMENT_FIELDS,
    "PurchaseCreditNotes": _DOCUMENT_FIELDS,
    "ProductTrees": {"TreeCode": "string", "TreeType": "tree_type", "Quantity": "number",
                     "ProductTreeLines": "collection"},
    "ProductionOrders": {
        "AbsoluteEntry": "integer", "DocumentNumber": "integer", "ItemNo": "string",
        "Warehouse": "string", "PostingDate": "date", "DueDate": "date", "StartDate": "date", "UpdateDate": "date",
        "UpdateTime": "time", "PlannedQuantity": "number", "CompletedQuantity": "number",
        "RejectedQuantity": "number",
        "ProductionOrderType": "production_type", "ProductionOrderStatus": "production_status",
        "UoMEntry": "integer", "InventoryUOM": "string",
        "ClosingDate": "date", "TransactionNumber": "integer",
        "ProductionOrderLines": "collection",
    },
}
_ENUMS = {
    "status": ("SAPB1.BoStatus", {"bost_Open", "bost_Close"}),
    "card_type": ("SAPB1.BoCardTypes", {"cSupplier", "cCustomer"}),
    "yes_no": ("SAPB1.BoYesNoEnum", {"tNO", "tYES"}),
    "journal_type": ("SAPB1.TransTypesEnum", set(JOURNAL_TYPES.values())),
    "inventory_method": ("SAPB1.BoInventorySystem", {label for label, _ in METHODS.values()}),
    "cancel_status": ("SAPB1.CancelStatusEnum", {"csNo", "csYes", "csCancellation"}),
    "count_status": ("SAPB1.CountingDocumentStatusEnum", {"cdsOpen", "cdsClosed"}),
    "production_type": ("SAPB1.BoProductionOrderTypeEnum", {"bopotSpecial", "bopotStandard", "bopotDisassembly"}),
    "procurement_method": ("SAPB1.BoProcurementMethod", {"bom_Buy", "bom_Make"}),
    "tree_type": ("SAPB1.BoItemTreeTypes", {"iProductionTree"}),
    "production_status": ("SAPB1.BoProductionOrderStatusEnum", {"boposPlanned", "boposReleased", "boposClosed"}),
}
_COMPARE = {
    "eq": operator.eq, "ne": operator.ne, "gt": operator.gt,
    "ge": operator.ge, "lt": operator.lt, "le": operator.le,
}
_TOKEN = re.compile(r"'(?:[^']|'')*'|[()]|[A-Za-z0-9_.:+-]+")
_INTEGER = re.compile(r"-?[0-9]{1,10}")
_NUMBER = re.compile(r"-?[0-9]{1,10}(?:\.[0-9]{1,6})?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME = re.compile(r"[0-9]{2}:[0-9]{2}:[0-9]{2}")


def _literal(token, kind):
    if token == "null":
        return None
    try:
        if kind == "date" and _DATE.fullmatch(token):
            return date.fromisoformat(token).isoformat()
        if kind == "time" and _TIME.fullmatch(token):
            return time.fromisoformat(token).isoformat()
        if kind == "integer" and _INTEGER.fullmatch(token):
            number = int(token)
            if -(2**31) <= number < 2**31:
                return number
        if kind == "number" and _NUMBER.fullmatch(token):
            return float(token)
        if (kind == "string" or kind in _ENUMS) and token.startswith("'"):
            value = token[1:-1].replace("''", "'")
            if kind == "string" or value in _ENUMS[kind][1]:
                return value
    except ValueError:
        pass
    raise QueryError(f"Expected a valid {kind} literal.")


def _filter_tokens(expression):
    offset = 0
    tokens = []
    while offset < len(expression):
        if expression[offset].isspace():
            offset += 1
            continue
        match = _TOKEN.match(expression, offset)
        if not match or len(tokens) == 128:
            raise QueryError("Invalid or overly complex filter.")
        tokens.append(match.group())
        offset = match.end()
    return tokens


class _Filter:
    def __init__(self, expression, fields, *, legacy_literals=False):
        self.tokens = _filter_tokens(expression)
        self.fields = fields
        self.offset = 0
        self.legacy_literals = legacy_literals

    def _peek(self):
        return self.tokens[self.offset] if self.offset < len(self.tokens) else ""

    def _take(self):
        token = self._peek()
        if not token:
            raise QueryError("Incomplete filter expression.")
        self.offset += 1
        return token

    def parse(self):
        predicate = self._expression(0)
        if self._peek():
            raise QueryError("Unexpected filter token.")
        return predicate

    def _expression(self, depth):
        if depth > 16:
            raise QueryError("Filter groups are nested too deeply.")
        groups = [self._conjunction(depth)]
        while self._peek() == "or":
            self._take()
            groups.append(self._conjunction(depth))
        return lambda row: any(group(row) for group in groups)

    def _conjunction(self, depth):
        comparisons = [self._term(depth)]
        while self._peek() == "and":
            self._take()
            comparisons.append(self._term(depth))
        return lambda row: all(comparison(row) for comparison in comparisons)

    def _term(self, depth):
        field = self._take()
        if field == "(":
            predicate = self._expression(depth + 1)
            if self._take() != ")":
                raise QueryError("Expected a closing filter parenthesis.")
            return predicate

        kind = self.fields.get(field)
        if kind is None or kind == "collection":
            raise QueryError(f"Field {field!r} is not filterable.")
        operation = self._take()
        if operation not in _COMPARE:
            raise QueryError(f"Unsupported comparison {operation!r}.")
        token = self._take()
        if kind in _ENUMS and token == _ENUMS[kind][0]:
            token = self._take()
        if self.legacy_literals and kind in ("date", "time"):
            if kind == "date" and token == "datetime":
                token = self._take()
                if not token.startswith("'"):
                    raise QueryError("A datetime literal requires single quotes.")
            if token.startswith("'"):
                token = token[1:-1]
        value = _literal(token, kind)
        compare = _COMPARE[operation]

        def matches(row):
            actual = row.get(field)
            if operation in {"eq", "ne"}:
                return compare(actual, value)
            return actual is not None and value is not None and compare(actual, value)

        return matches


def _parse_options(query, allowed):
    if len(query) > 8192 or re.search(r"%(?![0-9a-fA-F]{2})", query):
        raise QueryError("Invalid or oversized query string.")
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                          errors="strict", max_num_fields=len(allowed))
    except ValueError as error:
        raise QueryError("Malformed or unsupported query options.") from error
    options = {}
    for name, value in pairs:
        if name not in allowed or name in options or not value.strip():
            raise QueryError(f"Unsupported, empty, or repeated query option {name!r}.")
        options[name] = value
    return options


def _projection(expression, fields):
    selected = [part.strip() for part in expression.split(",")]
    if len(set(selected)) != len(selected) or any(name not in fields for name in selected):
        raise QueryError("Select requires distinct supported top-level fields.")
    return selected


def _ordering(expression, fields, key):
    order = {}
    for term in expression.split(",") if expression else ():
        parts = term.split()
        if not 1 <= len(parts) <= 2:
            raise QueryError("Orderby requires a scalar field and optional asc or desc.")
        field = parts[0]
        direction = parts[1] if len(parts) == 2 else "asc"
        if field not in fields or fields[field] == "collection" or field in order:
            raise QueryError("Orderby requires distinct supported scalar fields.")
        if direction not in {"asc", "desc"}:
            raise QueryError("Unsupported orderby direction.")
        order[field] = direction == "desc"
    order.setdefault(key, False)
    return order


def _page_value(options, name, default):
    if name not in options:
        return default
    raw = options[name]
    if not re.fullmatch(r"[0-9]{1,10}", raw) or int(raw) >= 2**31:
        raise QueryError(f"{name} requires a nonnegative Int32 value.")
    return int(raw)


def apply_query(entity, query, rows, *, page_size=20, keyed=False, fields=None, legacy_literals=False):
    """Return the projected result and an encoded continuation query, if any."""
    fields = _FIELDS[entity] if fields is None else fields
    allowed = {"$select"} if keyed else {"$select", "$filter", "$orderby", "$skip", "$top"}
    options = _parse_options(query, allowed)
    selected = _projection(options["$select"], fields) if "$select" in options else None
    if keyed:
        return ({name: rows.get(name) for name in selected} if selected else rows), None

    order = _ordering(options.get("$orderby", ""), fields, next(iter(fields)))
    skip = _page_value(options, "$skip", 0)
    top = _page_value(options, "$top", None)
    if "$filter" in options:
        matches = _Filter(options["$filter"], fields, legacy_literals=legacy_literals).parse()
        rows = [row for row in rows if matches(row)]
    else:
        rows = list(rows)
    for field, descending in reversed(order.items()):
        rows.sort(key=lambda row: (row.get(field) is not None, row.get(field)), reverse=descending)
    limit = len(rows) if top is None else top
    size = min(page_size, limit) if page_size else limit
    page = rows[skip:skip + size]
    next_query = None
    if len(page) < limit and skip + len(page) < len(rows):
        options["$skip"] = skip + len(page)
        if top is not None:
            options["$top"] = top - len(page)
        next_query = urlencode(options, safe="$", quote_via=quote)
    if selected:
        page = [{name: row.get(name) for name in selected} for row in page]
    return page, next_query
