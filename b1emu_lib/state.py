"""Persistent business state for the Service Layer profile."""

import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock

from .profiles import EVENTS, POLL, SQL

_UNITS = 1_000_000
_MAX_QUANTITY = Decimal("999999999.999999")
_MAX_ENTRY = (1 << 31) - 1
_DECIMAL_STRING = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_RESOURCES = {
    "BusinessPartners": ("business_partners", "code"),
    "Warehouses": ("warehouses", "code"),
    "Items": ("items", "code"),
    "BinLocations": ("bin_locations", "entry"),
    "BatchNumberDetails": ("batch_number_details", "entry"),
    "SerialNumberDetails": ("serial_number_details", "entry"),
    "JournalEntries": ("journal_entries", "entry"),
    "MaterialRevaluation": ("material_revaluations", "entry"),
    "InventoryGenEntries": ("inventory_gen_entries", "entry"),
    "InventoryGenExits": ("inventory_gen_exits", "entry"),
    "StockTransfers": ("stock_transfers", "entry"),
    "InventoryCountings": ("inventory_countings", "entry"),
    "InventoryPostings": ("inventory_postings", "entry"),
    "ProductionOrders": ("production_orders", "entry"),
    "ProductTrees": ("product_trees", "code"),
}
_MASTER_FIELDS = {
    "BusinessPartners": ("CardCode", "CardName"),
    "Warehouses": ("WarehouseCode", "WarehouseName"),
    "Items": ("ItemCode", "ItemName"),
}
_PURCHASE_DOCUMENTS = {"PurchaseOrders", "PurchaseDeliveryNotes"}
_COUNT_DOCUMENTS = {"InventoryCountings", "InventoryPostings"}

_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS business_partners (
    company TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (company, code)
);

CREATE TABLE IF NOT EXISTS warehouses (
    company TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (company, code)
);

CREATE TABLE IF NOT EXISTS items (
    company TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (company, code)
);

CREATE TABLE IF NOT EXISTS inventory (
    company TEXT NOT NULL,
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    quantity TEXT NOT NULL,
    PRIMARY KEY (company, item_code, warehouse_code),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
);
"""

_MIGRATIONS = {
    "valuation_settings": {"method": "TEXT NOT NULL DEFAULT 'moving-average'"},
    "valuation_entries": {"method": "TEXT NOT NULL DEFAULT 'A'", "offset_value": "TEXT",
                          "tracking": "INTEGER", "reval_layer": "INTEGER"},
    "items": {"management": "TEXT NOT NULL DEFAULT '' CHECK (management IN ('', 'batch', 'serial'))",
              "procurement_method": "TEXT CHECK (procurement_method IN ('bom_Buy', 'bom_Make'))",
              "lead_time": "INTEGER CHECK (lead_time >= 0)",
              "minimum_order_quantity": "INTEGER CHECK (minimum_order_quantity >= 0)",
              "order_multiple": "INTEGER CHECK (order_multiple >= 0)"},
    "warehouses": {
        "bin_enabled": "INTEGER NOT NULL DEFAULT 0 CHECK (bin_enabled IN (0, 1))",
        "default_bin": "INTEGER",
        "enforce_default_bin": "INTEGER NOT NULL DEFAULT 0 CHECK (enforce_default_bin IN (0, 1))",
        "stock_account": "TEXT",
    },
    "business_partners": {
        "card_type": "TEXT NOT NULL DEFAULT 'cSupplier' CHECK (card_type IN ('cSupplier', 'cCustomer'))",
    },
    "inventory": {"revision": "INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)"},
    "inventory_gen_entries_lines": {"base_entry": "INTEGER", "base_line": "INTEGER",
                                    "transaction_type": "TEXT CHECK (transaction_type IN ('botrntComplete', 'botrntReject'))"},
    "inventory_gen_exits_lines": {"base_entry": "INTEGER", "base_line": "INTEGER"},
    "inventory_gen_exits": {"backflush_receipt": "INTEGER"},
    "inventory_gen_entries": {"backflush_issue": "INTEGER"},
    "production_orders": {
        "order_type": "TEXT NOT NULL DEFAULT 'bopotSpecial' CHECK (order_type IN ('bopotSpecial', 'bopotStandard'))",
        "start_date": "TEXT",
        "uom_entry": "INTEGER",
        "uom_code": "TEXT",
    },
    "production_order_lines": {
        "byproduct": "INTEGER NOT NULL DEFAULT 0 CHECK (byproduct IN (0, 1))",
        "issue_method": "TEXT NOT NULL DEFAULT 'im_Manual' CHECK (issue_method IN ('im_Manual', 'im_Backflush'))",
        "bom_component_quantity": "INTEGER",
        "bom_parent_quantity": "INTEGER",
        "additional_quantity": "INTEGER CHECK (additional_quantity >= 0)",
        "uom_entry": "INTEGER",
        "uom_code": "TEXT",
    },
    "product_tree_lines": {"additional_quantity": "INTEGER CHECK (additional_quantity >= 0)", "uom_code": "TEXT",
                           "byproduct": "INTEGER NOT NULL DEFAULT 0 CHECK (byproduct IN (0, 1))"},
}


class StateError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _invalid(message):
    return StateError(400, "VALIDATION", message)


def _missing(entity, key):
    return StateError(404, "NOT_FOUND", f"{entity} key {key!r} was not found.")


def _resource(entity):
    if entity in _RESOURCES:
        return _RESOURCES[entity]
    from .finance import PAYMENTS
    from .finance_setup import TABLES as FINANCE_SETUP_TABLES
    from .landed_costs import TABLES as LANDED_COST_TABLES
    from .reconciliation import ENTITY as RECONCILIATION_ENTITY, TABLE as RECONCILIATION_TABLE
    from .trade import TABLES
    from .uom import TABLES as UOM_TABLES

    for resources in (PAYMENTS, FINANCE_SETUP_TABLES, LANDED_COST_TABLES):
        if entity in resources:
            return resources[entity]
    if entity == RECONCILIATION_ENTITY:
        return RECONCILIATION_TABLE
    if entity in UOM_TABLES:
        return UOM_TABLES[entity], "entry"
    if entity in TABLES:
        return TABLES[entity], "entry"
    raise StateError(404, "NOT_FOUND", f"Unknown entity set {entity!r}.")


def _validate_key(entity, key_column, key):
    if key_column == "entry":
        if type(key) is not int or not -_MAX_ENTRY - 1 <= key <= _MAX_ENTRY:
            raise _invalid("A document key must be a signed 32-bit integer.")
        if key <= 0:
            raise _missing(entity, key)
    elif not isinstance(key, str):
        raise _invalid("A master data key must be a string.")


def _fields(data, required, optional=()):
    if not isinstance(data, dict):
        raise _invalid("Expected a JSON object.")
    missing = set(required) - data.keys()
    if missing:
        raise _invalid(f"Missing field(s): {', '.join(sorted(missing))}.")
    unknown = data.keys() - set(required) - set(optional)
    if unknown:
        raise _invalid(f"Unsupported field(s): {', '.join(sorted(map(str, unknown)))}.")


def _required_text(data, field):
    value = data[field]
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{field} must be a nonempty string.")
    _validate_unicode(value, field)
    return value


def _validate_unicode(value, field):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid(f"{field} must be valid Unicode text.") from None


def _quantity(value, *, allow_zero=False, maximum=_MAX_QUANTITY):
    if type(value) is float:
        value = str(value)
    elif type(value) not in (int, Decimal) and not (
        isinstance(value, str) and _DECIMAL_STRING.fullmatch(value)
    ):
        raise _invalid("Quantity must be a number or a decimal string.")
    try:
        quantity = Decimal(value)
    except InvalidOperation:
        raise _invalid("Quantity must be a valid decimal number.") from None
    if not quantity.is_finite() or not 0 <= quantity <= maximum or (not allow_zero and quantity == 0):
        minimum = "nonnegative" if allow_zero else "positive"
        raise _invalid(f"Quantity must be {minimum} and at most {maximum}.")
    if quantity.as_tuple().exponent < -6:
        raise _invalid("Quantity must have at most six fractional digits.")
    numerator, denominator = quantity.as_integer_ratio()
    return numerator * (_UNITS // denominator)


def _as_number(units):
    whole, fractional = divmod(units, _UNITS)
    return units / _UNITS if fractional else whole


def _date(data, default):
    if "DocDate" not in data:
        return default
    value = data["DocDate"]
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise _invalid("DocDate must be an ISO calendar date in YYYY-MM-DD format.")


def _modification_time():
    now = datetime.now(timezone.utc)
    return now.date().isoformat(), now.time().isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path, *, profile=POLL):
        from .allocations import SCHEMA as ALLOCATION_SCHEMA
        from .cost_recalculation import SCHEMA as COST_RECALCULATION_SCHEMA
        from .gross_profit import SCHEMA as GROSS_PROFIT_SCHEMA
        from .finance import SCHEMA as FINANCE_SCHEMA, migrate_terms
        from .finance_setup import SCHEMA as FINANCE_SETUP_SCHEMA
        from .landed_costs import SCHEMA as LANDED_COST_SCHEMA
        from .document_extensions import SCHEMA as DOCUMENT_EXTENSION_SCHEMA
        from .counting import migrate_counts
        from .movements import MOVEMENT_SCHEMA, migrate_transfers
        from .number_valuation import SCHEMA as NUMBER_COST_SCHEMA
        from .production import SCHEMA as PRODUCTION_SCHEMA, migrate_orders
        from .production_settlement import SCHEMA as PRODUCTION_SETTLEMENT_SCHEMA
        from .purchase_adjustments import SCHEMA as PURCHASE_COST_SCHEMA
        from .revaluation import SCHEMA as REVALUATION_SCHEMA
        from .reconciliation import SCHEMA as RECONCILIATION_SCHEMA
        from .resource_capacity import SCHEMA as RESOURCE_CAPACITY_SCHEMA
        from .sales_reversals import SCHEMA as SALES_REVERSAL_SCHEMA
        from .trade import migrate_trade
        from .uom import LINE_COLUMNS, SCHEMA as UOM_SCHEMA
        from .valuation import SCHEMA as VALUATION_SCHEMA

        extension_schema = ""
        self._record_partner_created = None
        if profile == SQL:
            from .sql_queries import SCHEMA

            extension_schema = SCHEMA
        elif profile == EVENTS:
            from .webhooks import SCHEMA, record_event

            extension_schema = SCHEMA
            self._record_partner_created = record_event

        self._lock = Lock()
        self._db = sqlite3.connect(db_path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.executescript(
                _SCHEMA + MOVEMENT_SCHEMA + PRODUCTION_SCHEMA + UOM_SCHEMA + ALLOCATION_SCHEMA +
                VALUATION_SCHEMA + NUMBER_COST_SCHEMA + PURCHASE_COST_SCHEMA + REVALUATION_SCHEMA +
                COST_RECALCULATION_SCHEMA + PRODUCTION_SETTLEMENT_SCHEMA + GROSS_PROFIT_SCHEMA +
                SALES_REVERSAL_SCHEMA + DOCUMENT_EXTENSION_SCHEMA + FINANCE_SCHEMA + FINANCE_SETUP_SCHEMA +
                LANDED_COST_SCHEMA + RESOURCE_CAPACITY_SCHEMA + RECONCILIATION_SCHEMA + extension_schema
            )
            migrations = {
                **_MIGRATIONS,
                "inventory_gen_entries_lines": {**_MIGRATIONS["inventory_gen_entries_lines"], **LINE_COLUMNS},
                "inventory_gen_exits_lines": {**_MIGRATIONS["inventory_gen_exits_lines"], **LINE_COLUMNS},
                "stock_transfers_lines": LINE_COLUMNS,
            }
            with self._transaction(write=True) as db:
                for table, additions in migrations.items():
                    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                    for column, declaration in additions.items():
                        if column not in columns:
                            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
                migrate_trade(db)
                migrate_terms(db)
                migrate_counts(db)
                migrate_transfers(db)
                migrate_orders(db)
        except sqlite3.Error:
            self._db.close()
            raise

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, *, write=False):
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield self._db

    def create(self, company, entity, payload):
        from . import finance, finance_setup, landed_costs, reconciliation
        from .uom import TABLES as UOM_TABLES, create_uom

        table, key_column = _resource(entity)
        with self._transaction(write=True) as db:
            if entity in _MASTER_FIELDS:
                key = self._create_master(db, company, entity, table, payload)
                if entity == "BusinessPartners" and self._record_partner_created is not None:
                    self._record_partner_created(db, company, key)
            elif entity == "InventoryCountings":
                from .counting import create_count

                key = create_count(self, db, company, payload)
            elif entity == "InventoryPostings":
                from .counting import create_posting

                key = create_posting(self, db, company, payload)
            elif entity == "MaterialRevaluation":
                from .revaluation import create_revaluation

                key = create_revaluation(self, db, company, payload)
            elif entity == "ProductionOrders":
                from .production import create_order
                from .resource_capacity import capture_order

                key = create_order(self, db, company, payload)
                capture_order(db, company, key)
            elif entity == "ProductTrees":
                from .production import create_tree

                key = create_tree(self, db, company, payload)
            elif entity == "BinLocations":
                from .allocations import create_bin

                key = create_bin(self, db, company, payload)
            elif entity in {"BatchNumberDetails", "SerialNumberDetails"}:
                raise StateError(405, "405", "Numbers are created by incoming stock movements.")
            elif entity == "JournalEntries":
                raise StateError(405, "405", "Inventory journals are created by posted stock documents.")
            elif entity in UOM_TABLES:
                key = create_uom(self, db, company, entity, payload)
            elif entity in finance.PAYMENTS:
                key = finance.create_payment(self, db, company, entity, payload)
            elif entity in finance_setup.TABLES:
                key = finance_setup.create(self, db, company, entity, payload)
            elif entity in landed_costs.TABLES:
                key = landed_costs.create(self, db, company, entity, payload)
            elif entity == reconciliation.ENTITY:
                key = reconciliation.create(self, db, company, payload)
            elif entity not in _RESOURCES:
                from .document_extensions import extract, save
                from .trade import create_trade

                clean, extensions = extract(db, company, entity, payload)
                key = create_trade(self, db, company, entity, clean)
                save(db, company, entity, key, extensions)
            else:
                from .movements import create_movement

                key = create_movement(self, db, company, entity, table, payload)
            row = self._find(db, company, table, key_column, key)
            return self._represent(db, company, entity, row)

    def get(self, company, entity, key):
        table, key_column = _resource(entity)
        _validate_key(entity, key_column, key)
        with self._transaction() as db:
            row = self._find(db, company, table, key_column, key)
            if row is None:
                raise _missing(entity, key)
            return self._represent(db, company, entity, row)

    def list(self, company, entity):
        with self._transaction() as db:
            return self._list(db, company, entity)

    def snapshot(self, company, entities, *, include_reporting_data=False):
        """Read several collections from one committed company snapshot."""
        with self._transaction() as db:
            result = {entity: self._list(db, company, entity) for entity in entities}
            if include_reporting_data:
                for table in ("allocated_stock", "allocation_log", "allocation_log_positions", "valuation_entries",
                              "inventory_costs", "journal_lines", "journal_entries", "fifo_layers", "fifo_layer_movements",
                              "number_costs", "finance_rates"):
                    result[table] = db.execute(f"SELECT * FROM {table} WHERE company = ?", (company,)).fetchall()
            return result

    def configure_valuation(self, company, mode, scope, accounts, *, method="moving-average"):
        from .valuation import configure

        with self._transaction(write=True) as db:
            configure(db, company, mode, scope, accounts, method)

    def finance_action(self, company, action, payload):
        from .finance import aging
        from .finance_setup import exchange_rate
        from . import reconciliation

        with self._transaction(write=action in ("SBOBobService_SetCurrencyRate", reconciliation.CANCEL)) as db:
            if action == "b1emu_Aging":
                return aging(db, company, payload)
            if action in (reconciliation.GET_OPEN, reconciliation.CANCEL):
                return reconciliation.service_action(self, db, company, action, payload)
            return exchange_rate(self, db, company, action, payload)

    def material_requirements(self, company, through):
        from .planning import material_requirements

        with self._transaction() as db:
            return material_requirements(db, company, through)

    def recalculate_costs(self, company, mode, *, date=None, apply=False):
        from .cost_recalculation import recalculate

        with self._transaction(write=True) as db:
            result = recalculate(self, db, company, mode, date)
            if not apply:
                db.rollback()
            return {**result, "Applied": apply}

    def configure_gross_profit(self, company, base):
        from .gross_profit import configure

        with self._transaction(write=True) as db:
            configure(db, company, base)

    def set_gross_profit_price(self, company, base, item, price):
        from .gross_profit import set_reference

        with self._transaction(write=True) as db:
            set_reference(self, db, company, base, item, price)

    def _list(self, db, company, entity):
        table, key_column = _resource(entity)
        rows = db.execute(
            f"SELECT * FROM {table} WHERE company = ? ORDER BY {key_column}", (company,)
        )
        if entity == "Items":
            from .planning import availability

            planned = availability(db, company)
            return [self._represent(db, company, entity, row, planned=planned.get(row["code"], {})) for row in rows]
        return [self._represent(db, company, entity, row) for row in rows]

    def configure_document_extensions(self, company, entity, profile):
        from .document_extensions import configure

        with self._transaction(write=True) as db:
            configure(db, company, entity, profile)

    def document_extensions(self, company, entity):
        from .document_extensions import read_profile
        from .trade import TABLES

        if entity not in TABLES:
            return {}
        with self._transaction() as db:
            return read_profile(db, company, entity)

    def configure_resource_capacity(self, company, profile):
        from .resource_capacity import configure

        with self._transaction(write=True) as db:
            configure(self, db, company, profile)

    def resource_capacity_plan(self, company, from_date, through_date, direction):
        from .resource_capacity import plan

        with self._transaction() as db:
            return plan(db, company, from_date, through_date, direction)

    def patch(self, company, entity, key, payload):
        from . import finance_setup, landed_costs

        table, key_column = _resource(entity)
        if entity in finance_setup.TABLES or entity == "LandedCostsCodes":
            _validate_key(entity, key_column, key)
            with self._transaction(write=True) as db:
                if entity == "LandedCostsCodes":
                    landed_costs.patch_code(db, company, key, payload)
                else:
                    finance_setup.patch(self, db, company, entity, key, payload)
            return
        if entity == "Warehouses":
            from .allocations import patch_warehouse_bin

            _validate_key(entity, key_column, key)
            with self._transaction(write=True) as db:
                patch_warehouse_bin(db, company, key, payload)
            return
        if entity == "Items":
            from .planning import ITEM_PLAN_FIELDS, set_item_plan
            from .uom import ITEM_FIELDS, patch_item_uom
            from .valuation import ITEM_VALUATION_FIELDS, configure_item

            _validate_key(entity, key_column, key)
            _fields(payload, (), (*ITEM_FIELDS, *ITEM_VALUATION_FIELDS, *ITEM_PLAN_FIELDS))
            if not payload:
                raise _invalid("Specify one or more item fields.")
            with self._transaction(write=True) as db:
                if self._find(db, company, "items", "code", key) is None:
                    raise _missing(entity, key)
                uom = {field: payload[field] for field in ITEM_FIELDS if field in payload}
                if uom:
                    patch_item_uom(self, db, company, key, uom)
                if any(field in payload for field in ITEM_VALUATION_FIELDS):
                    configure_item(self, db, company, key, payload)
                set_item_plan(db, company, key, payload)
            return
        if entity == "ProductTrees":
            from .production import patch_tree

            with self._transaction(write=True) as db:
                patch_tree(db, company, key, payload)
            return
        if entity == "ProductionOrders":
            from .production import patch_order

            _validate_key(entity, key_column, key)
            with self._transaction(write=True) as db:
                patch_order(self, db, company, key, payload)
            return
        if entity not in _PURCHASE_DOCUMENTS:
            raise StateError(405, "405", "Method not allowed.")
        _validate_key(entity, key_column, key)
        _fields(payload, ("Comments",))
        comments = payload["Comments"]
        if comments is not None:
            if not isinstance(comments, str):
                raise _invalid("Comments must be a string or null.")
            _validate_unicode(comments, "Comments")
        with self._transaction(write=True) as db:
            update_date, update_time = _modification_time()
            updated = db.execute(
                f"""UPDATE {table} SET comments = ?, update_date = ?, update_time = ?
                    WHERE company = ? AND entry = ?""",
                (comments, update_date, update_time, company, key),
            )
            if updated.rowcount == 0:
                raise _missing(entity, key)

    def action(self, company, entity, key, action):
        from . import finance, landed_costs

        table, key_column = _resource(entity)
        if not (
            entity == "PurchaseOrders" and action in ("Close", "Cancel")
            or entity == "PurchaseDeliveryNotes" and action == "Cancel"
            or entity == "InventoryCountings" and action == "Close"
            or entity == "ReturnRequest" and action in ("Close", "Cancel", "Reopen")
            or entity in ("Returns", "CreditNotes") and action == "Cancel"
            or entity in finance.PAYMENTS and action in ("Cancel", "CancelbyCurrentSystemDate")
            or entity == "LandedCosts" and action in ("CloseLandedCost", "CancelLandedCost")
        ):
            raise StateError(405, "405", "Method not allowed.")
        _validate_key(entity, key_column, key)
        with self._transaction(write=True) as db:
            if entity == "InventoryCountings":
                from .counting import close_count

                close_count(self, db, company, key)
                return
            row = self._find(db, company, table, key_column, key)
            if row is None:
                raise _missing(entity, key)
            from .trade import cancel_receipt, cancel_sales_reversal, close_order, request_action

            if entity == "PurchaseOrders":
                close_order(db, company, row, action)
            elif entity == "ReturnRequest":
                request_action(db, company, row, action)
            elif entity in ("Returns", "CreditNotes"):
                cancellation = cancel_sales_reversal(self, db, company, entity, row)
                return self._represent(db, company, entity, cancellation)
            elif entity in finance.PAYMENTS:
                finance.cancel_payment(self, db, company, entity, row, action)
            elif entity == "LandedCosts":
                landed_costs.action(self, db, company, row, action)
            else:
                cancel_receipt(self, db, company, row)

    @staticmethod
    def _find(db, company, table, key_column, key):
        return db.execute(
            f"SELECT * FROM {table} WHERE company = ? AND {key_column} = ?", (company, key)
        ).fetchone()

    def _require_master(self, db, company, entity, key):
        table, key_column = _resource(entity)
        row = self._find(db, company, table, key_column, key)
        if row is None:
            raise _invalid(f"{entity} key {key!r} does not exist in this company.")
        return row

    @staticmethod
    def _next_entry(db, company, table):
        row = db.execute(
            f"SELECT MAX(entry) FROM {table} WHERE company = ?", (company,)
        ).fetchone()
        entry = (row[0] or 0) + 1
        if entry > _MAX_ENTRY:
            raise StateError(409, "DOCUMENT_SEQUENCE_EXHAUSTED", "No document keys remain in this sequence.")
        return entry

    def _create_master(self, db, company, entity, table, data):
        from .allocations import BIN_FLAG, ITEM_FLAGS, flag, item_management
        from .planning import ITEM_PLAN_FIELDS, set_item_plan
        from .uom import ITEM_FIELDS, assign_item_uom
        from .valuation import ITEM_VALUATION_FIELDS, account_code, configure_item

        code_field, name_field = _MASTER_FIELDS[entity]
        fields = (code_field, name_field)
        if entity == "BusinessPartners":
            fields += ("CardType",)
        optional = (*ITEM_FIELDS, *ITEM_FLAGS, *ITEM_VALUATION_FIELDS, *ITEM_PLAN_FIELDS) if entity == "Items" else ()
        if entity == "Warehouses":
            optional = (BIN_FLAG, "StockAccount")
        _fields(data, fields, optional)
        code = _required_text(data, code_field)
        name = _required_text(data, name_field)
        if entity == "BusinessPartners" and data["CardType"] not in ("cSupplier", "cCustomer"):
            raise _invalid("CardType must be cSupplier or cCustomer.")
        if self._find(db, company, table, "code", code) is not None:
            raise StateError(409, "DUPLICATE_KEY", f"{entity} key {code!r} already exists.")
        if entity == "BusinessPartners":
            db.execute(
                "INSERT INTO business_partners (company, code, name, card_type) VALUES (?, ?, ?, ?)",
                (company, code, name, data["CardType"]),
            )
        elif entity == "Items":
            db.execute("INSERT INTO items (company, code, name, management) VALUES (?, ?, ?, ?)",
                       (company, code, name, item_management(data)))
            if any(field in data for field in ITEM_VALUATION_FIELDS):
                configure_item(self, db, company, code, data)
            set_item_plan(db, company, code, data)
        else:
            account = account_code(data["StockAccount"]) if "StockAccount" in data else None
            db.execute("INSERT INTO warehouses (company, code, name, bin_enabled, stock_account) VALUES (?, ?, ?, ?, ?)",
                       (company, code, name, flag(data, BIN_FLAG), account))
        if entity == "Items" and ITEM_FIELDS.keys() & data.keys():
            assign_item_uom(self, db, company, code, data, new_item=True)
        return code

    @staticmethod
    def _stock_position(db, company, item_code, warehouse_code):
        balance = db.execute(
            """SELECT quantity, revision FROM inventory
               WHERE company = ? AND item_code = ? AND warehouse_code = ?""",
            (company, item_code, warehouse_code),
        ).fetchone()
        return (int(balance["quantity"]), balance["revision"]) if balance else (0, 0)

    def _change_stock(self, db, company, item_code, warehouse_code, delta, *, allocated=False,
                      posting=None, inbound_value=None, carried_layers=(), positions=()):
        if delta == 0:
            return
        if not allocated:
            from .allocations import stock_modes

            if any(stock_modes(db, company, item_code, warehouse_code)):
                raise _invalid("This workflow requires explicit allocations for managed items or bin-enabled warehouses.")
        quantity, revision = self._stock_position(db, company, item_code, warehouse_code)
        total = quantity + delta
        if total < 0:
            raise _invalid(f"Insufficient stock for item {item_code!r} in warehouse {warehouse_code!r}.")
        from .valuation import change_value

        movement_value = change_value(self, db, company, item_code, warehouse_code, delta, posting,
                                      inbound_value, carried_layers, positions)
        # Integer text lets cumulative balances exceed SQLite's 64-bit integer range.
        db.execute(
            """INSERT INTO inventory (company, item_code, warehouse_code, quantity, revision)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (company, item_code, warehouse_code)
               DO UPDATE SET quantity = excluded.quantity, revision = excluded.revision""",
            (company, item_code, warehouse_code, str(total), revision + 1),
        )
        return movement_value

    def _represent(self, db, company, entity, row, *, planned=None):
        from . import finance, finance_setup, landed_costs, reconciliation
        from .uom import TABLES as UOM_TABLES, item_fields, represent_uom

        if entity in finance.PAYMENTS:
            return finance.represent_payment(db, company, entity, row)
        if entity in finance_setup.TABLES:
            return finance_setup.represent(row)
        if entity in landed_costs.TABLES:
            return landed_costs.represent(db, company, entity, row)
        if entity == reconciliation.ENTITY:
            return reconciliation.represent(db, company, row)
        if entity in UOM_TABLES:
            return represent_uom(db, company, entity, row)
        if entity == "ProductTrees":
            from .production import represent_tree

            return represent_tree(db, company, row)
        if entity == "BinLocations":
            return {"AbsEntry": row["entry"], "BinCode": row["code"], "Warehouse": row["warehouse"]}
        if entity in {"BatchNumberDetails", "SerialNumberDetails"}:
            item = self._require_master(db, company, "Items", row["item"])
            field = "Batch" if entity == "BatchNumberDetails" else "SerialNumber"
            return {"DocEntry": row["entry"], "ItemCode": row["item"], "ItemDescription": item["name"],
                    "SystemNumber": row["system_number"], field: row["number"],
                    "ManufacturingDate": row["manufacture_date"], "ExpirationDate": row["expiry_date"]}
        if entity == "JournalEntries":
            from .valuation import represent_journal

            return represent_journal(db, company, row)
        if entity == "MaterialRevaluation":
            from .revaluation import represent_revaluation

            return represent_revaluation(db, company, row)
        if entity in _MASTER_FIELDS:
            code_field, name_field = _MASTER_FIELDS[entity]
            result = {code_field: row["code"], name_field: row["name"]}
            if entity == "BusinessPartners":
                result["CardType"] = row["card_type"]
            elif entity == "Items":
                from .planning import item_plan_fields
                from .valuation import item_valuation_fields

                result["ItemWarehouseInfoCollection"] = self._warehouse_balances(db, company, row["code"], planned)
                result.update(item_fields(db, company, row["code"]))
                result.update(item_plan_fields(row))
                result.update(item_valuation_fields(db, company, row["code"], row["management"]))
                result.update(ManageBatchNumbers="tYES" if row["management"] == "batch" else "tNO",
                              ManageSerialNumbers="tYES" if row["management"] == "serial" else "tNO")
            else:
                result["EnableBinLocations"] = "tYES" if row["bin_enabled"] else "tNO"
                result["DefaultBin"] = row["default_bin"]
                result["DefaultBinEnforced"] = "tYES" if row["enforce_default_bin"] else "tNO"
                if row["stock_account"] is not None:
                    result["StockAccount"] = row["stock_account"]
            return result

        if entity in _COUNT_DOCUMENTS:
            from .counting import represent_count

            return represent_count(db, company, entity, row)
        if entity == "ProductionOrders":
            from .production import represent_order

            return represent_order(self, db, company, row)
        if entity not in _RESOURCES:
            from .document_extensions import represent
            from .trade import represent_trade

            return represent(db, company, entity, row, represent_trade(db, company, entity, row))
        from .movements import represent_movement

        table, _ = _resource(entity)
        return represent_movement(db, company, entity, table, row)

    @staticmethod
    def _warehouse_balances(db, company, item_code, planned):
        from .planning import availability
        from .valuation import stock_cost

        if planned is None:
            planned = availability(db, company, item_code).get(item_code, {})
        rows = db.execute(
            """SELECT warehouses.code, inventory.quantity
               FROM warehouses LEFT JOIN inventory
               ON inventory.company = warehouses.company
               AND inventory.warehouse_code = warehouses.code
               AND inventory.item_code = ?
               WHERE warehouses.company = ? ORDER BY warehouses.code""",
            (item_code, company),
        )
        return [
            {"WarehouseCode": row["code"], "InStock": _as_number(int(row["quantity"] or 0)),
             **planned.get(row["code"], {}),
             **stock_cost(db, company, item_code, row["code"])}
            for row in rows
        ]
