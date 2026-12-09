"""Source attribution and receiving costs for A/R returns and credit notes."""

import json
from collections import defaultdict
from dataclasses import dataclass, replace

from .allocations import _number_allocations
from .number_valuation import share
from .state import _UNITS, _invalid, _quantity
from .valuation import (
    ACCOUNTS, LayerPiece, _add_journal, _item_cost_config, _settings, effective_method, inventory_unit_cost,
    receipt_value,
)

REVERSALS = {"Returns", "CreditNotes"}
REQUEST = "ReturnRequest"
SCHEMA = """
CREATE TABLE IF NOT EXISTS sales_extended_bases (
    company TEXT NOT NULL, entity TEXT NOT NULL, document INTEGER NOT NULL, line_number INTEGER NOT NULL,
    base_entity TEXT NOT NULL, base_document INTEGER NOT NULL, base_line INTEGER NOT NULL,
    PRIMARY KEY (company, entity, document, line_number)
);
CREATE INDEX IF NOT EXISTS sales_extended_bases_source
    ON sales_extended_bases (company, base_entity, base_document, base_line);
CREATE TABLE IF NOT EXISTS sales_return_number_effects (
    company TEXT NOT NULL, entity TEXT NOT NULL, document INTEGER NOT NULL, line_number INTEGER NOT NULL,
    tracking INTEGER NOT NULL, purchased TEXT NOT NULL, amount TEXT NOT NULL,
    PRIMARY KEY (company, entity, document, line_number, tracking)
);
CREATE TABLE IF NOT EXISTS sales_reversal_cancellations (
    company TEXT NOT NULL, entity TEXT NOT NULL, document INTEGER NOT NULL,
    PRIMARY KEY (company, entity, document)
);
CREATE TABLE IF NOT EXISTS sales_source_slices (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    base_entity TEXT NOT NULL,
    base_document INTEGER NOT NULL,
    base_line INTEGER NOT NULL,
    piece INTEGER NOT NULL,
    start INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    PRIMARY KEY (company, entity, document, line_number, piece, start)
);
CREATE INDEX IF NOT EXISTS sales_source_slices_base
    ON sales_source_slices (company, base_entity, base_document, base_line, piece, start);
"""


@dataclass(frozen=True)
class Piece:
    quantity: int
    value: int = 0
    tracking: int = 0
    sequence: int = 0
    origin: int = 0
    method: str = ""
    original_quantity: int = 0
    start: int = 0
    layer: int = 0

    def slice(self, start, quantity):
        return replace(self, quantity=quantity, start=self.start + start,
                       original_quantity=self.original_quantity or self.quantity)

    def share(self, value):
        total = self.original_quantity or self.quantity
        return share(value, self.start + self.quantity, total) - share(value, self.start, total)


def physical_pieces(db, company, entity, entry, line, quantity):
    """Read physical cost pieces, falling back to allocations for unvalued stock."""
    rows = db.execute("""SELECT entry, quantity, value, tracking, method FROM valuation_entries
                         WHERE company = ? AND entity = ? AND document = ? AND line_number = ?
                         AND quantity <> 0 ORDER BY entry""", (company, entity, entry, line)).fetchall()
    allocations = db.execute("""SELECT p.tracking, SUM(ABS(p.quantity)) AS quantity
                                FROM allocation_log l JOIN allocation_log_positions p
                                  ON p.company = l.company AND p.log_entry = l.entry
                                WHERE l.company = ? AND l.entity = ? AND l.document = ? AND l.line_number = ?
                                  AND p.tracking > 0 GROUP BY p.tracking ORDER BY p.tracking""",
                             (company, entity, entry, line)).fetchall()
    pieces = []
    for row in rows:
        method = row["method"]
        if method == "F":
            layers = db.execute("""SELECT ABS(m.quantity) AS quantity, m.value, m.layer, l.origin_sequence
                                   FROM fifo_layer_movements m JOIN fifo_layers l
                                   ON l.company = m.company AND l.entry = m.layer
                                   WHERE m.company = ? AND m.sequence = ?
                                   ORDER BY l.origin_sequence, m.layer""", (company, row["entry"]))
            pieces.extend(Piece(layer["quantity"], abs(int(layer["value"])), sequence=row["entry"],
                                origin=layer["origin_sequence"], method=method, layer=layer["layer"]) for layer in layers)
        else:
            pieces.append(Piece(abs(row["quantity"]), abs(int(row["value"])), row["tracking"] or 0,
                                row["entry"], method=method))
    if allocations and pieces and not pieces[0].tracking:
        # Tracking is independent of the valuation method. Intersect physical number
        # quantities with the cost pieces so both constraints survive partial copies.
        result = []
        allocation_index = offset = used = 0
        for piece in pieces:
            while offset < piece.quantity:
                allocation = allocations[allocation_index]
                size = min(piece.quantity - offset, allocation["quantity"] - used)
                result.append(replace(piece.slice(offset, size), tracking=allocation["tracking"]))
                offset += size
                used += size
                if used == allocation["quantity"]:
                    allocation_index += 1
                    used = 0
            offset = 0
        return result
    if pieces:
        return pieces
    if allocations:
        return [Piece(row["quantity"], tracking=row["tracking"]) for row in allocations]
    return [Piece(quantity)]


def source_pieces(db, company, entity, document, line, quantity):
    links = db.execute("""SELECT * FROM sales_source_slices WHERE company = ? AND entity = ?
                          AND document = ? AND line_number = ? ORDER BY piece, start""",
                       (company, entity, document, line)).fetchall()
    if not links:
        return physical_pieces(db, company, entity, document, line, quantity)
    first = links[0]
    base = (first["base_entity"], first["base_document"], first["base_line"])
    read = source_pieces if base[0] == "Invoices" else physical_pieces
    sources = read(db, company, *base, 0)
    if not sources[0].quantity:
        # The original physical line may predate valuation and allocation history.
        table = {"DeliveryNotes": "delivery_notes_lines", "Invoices": "sales_invoices_lines",
                 "Returns": "sales_returns_lines"}[first["base_entity"]]
        original = db.execute(f"""SELECT COALESCE(inventory_quantity, quantity) FROM {table}
                                  WHERE company = ? AND entry = ? AND line_num = ?""",
                              (company, first["base_document"], first["base_line"])).fetchone()
        sources = [Piece(original[0])]
    return [sources[row["piece"]].slice(row["start"], row["quantity"]) for row in links]


def _reserve(db, company, target, source, pieces, quantity, selected):
    claimed = defaultdict(list)
    for row in db.execute("""SELECT s.piece, s.start, s.quantity FROM sales_source_slices s
                             LEFT JOIN sales_reversal_cancellations c USING (company, entity, document)
                             WHERE s.company = ? AND s.base_entity = ? AND s.base_document = ? AND s.base_line = ?
                             AND c.document IS NULL ORDER BY s.piece, s.start""",
                          (company, *source)):
        claimed[row["piece"]].append((row["start"], row["quantity"]))
    remaining = quantity
    slices, saved = [], []
    for index, piece in enumerate(pieces):
        wanted = selected.get(piece.tracking, 0) if selected is not None else remaining
        cursor = 0
        for start, used in (*claimed[index], (piece.quantity, 0)):
            take = min(wanted, start - cursor)
            if take:
                slices.append(piece.slice(cursor, take))
                saved.append((company, *target, *source, index, cursor, take))
                wanted -= take
                remaining -= take
                if selected is not None:
                    selected[piece.tracking] -= take
            cursor = start + used
            if not wanted:
                break
        if not remaining:
            break
    if remaining:
        raise _invalid("The requested quantity or numbers exceed the available stock attribution on the base line.")
    db.executemany("INSERT INTO sales_source_slices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", saved)
    return slices


def _seed_delivery_copies(db, company, delivery, pieces):
    rows = db.execute("""SELECT i.entry, i.line_num, COALESCE(i.inventory_quantity, i.quantity) AS quantity
                         FROM sales_invoices_lines i WHERE i.company = ? AND i.base_entry = ? AND i.base_line = ?
                         AND NOT EXISTS (
                             SELECT 1 FROM sales_source_slices s WHERE s.company = i.company AND s.entity = 'Invoices'
                             AND s.document = i.entry AND s.line_number = i.line_num
                         ) ORDER BY i.entry, i.line_num""", (company, *delivery[1:])).fetchall()
    for row in rows:
        _reserve(db, company, ("Invoices", row["entry"], row["line_num"]), delivery, pieces, row["quantity"], None)


def reserve_source(store, db, company, posting, item, line, base_entity, base, quantity, direction):
    source = (base_entity, base["entry"], base["line_num"])
    base_quantity = base["inventory_quantity"] if base["inventory_quantity"] is not None else base["quantity"]
    if base_entity == "Invoices" and base["base_entry"] is not None:
        delivery = ("DeliveryNotes", base["base_entry"], base["base_line"])
        raw = db.execute("""SELECT COALESCE(inventory_quantity, quantity) FROM delivery_notes_lines
                            WHERE company = ? AND entry = ? AND line_num = ?""", (company, *delivery[1:])).fetchone()
        _seed_delivery_copies(db, company, delivery, physical_pieces(db, company, *delivery, raw[0]))
    # A return has its own receipt valuation. A delivery-based invoice shares the delivery.
    pieces = (physical_pieces(db, company, *source, base_quantity) if base_entity != "Invoices"
              else source_pieces(db, company, *source, base_quantity))
    if base_entity == "DeliveryNotes":
        _seed_delivery_copies(db, company, source, pieces)
    selected = None
    kind = store._require_master(db, company, "Items", item)["management"]
    if kind and direction > 0:
        allocations, _ = _number_allocations(store, db, company, item, kind, line, quantity, posting.line, incoming=False)
        selected = dict(allocations)
    return _reserve(db, company, (posting.entity, posting.document, posting.line), source, pieces, quantity, selected)


def extended_base(db, company, entity, document, line):
    return db.execute("""SELECT base_entity, base_document, base_line FROM sales_extended_bases
                         WHERE company = ? AND entity = ? AND document = ? AND line_number = ?""",
                      (company, entity, document, line)).fetchone()


def reserved_by_requests(db, company, entity, line):
    return db.execute("""SELECT COALESCE(SUM(r.quantity -
                                CASE WHEN h.manually_closed THEN r.remaining ELSE 0 END), 0),
                                COALESCE(SUM(COALESCE(r.inventory_quantity, r.quantity) -
                                CASE WHEN h.manually_closed THEN COALESCE(r.remaining_inventory_quantity, r.remaining)
                                ELSE 0 END), 0)
                         FROM sales_extended_bases b JOIN sales_return_requests_lines r
                           ON r.company = b.company AND r.entry = b.document AND r.line_num = b.line_number
                         JOIN sales_return_requests h ON h.company = r.company AND h.entry = r.entry
                         WHERE b.company = ? AND b.entity = 'ReturnRequest' AND NOT h.cancelled
                           AND b.base_entity = ? AND b.base_document = ? AND b.base_line = ?""",
                      (company, entity, line["entry"], line["line_num"])).fetchone()


def return_valuation(store, db, company, item, warehouse, line, quantity, pieces):
    settings = _settings(db, company)
    if settings is None:
        return None, ()
    kind = store._require_master(db, company, "Items", item)["management"]
    method = effective_method(settings, _item_cost_config(db, company, item), kind)
    if method == "standard":
        return None, ()
    if "ReturnCost" in line:
        return receipt_value(_quantity(line["ReturnCost"], allow_zero=True), quantity), ()
    if method == "serial-batch":
        return None, ()
    if pieces:
        amount = sum(piece.share(piece.value) for piece in pieces)
        layers = tuple(LayerPiece(0, piece.origin, piece.quantity, piece.share(piece.value))
                       for piece in pieces) if method == "fifo" else ()
        return amount, layers
    if method == "fifo":
        location = warehouse if settings["scope"] == "warehouse" else ""
        layer = db.execute("""SELECT open_quantity, open_value FROM fifo_layers WHERE company = ? AND item = ?
                              AND location = ? AND open_quantity > 0 ORDER BY origin_sequence, entry LIMIT 1""",
                           (company, item, location)).fetchone()
        return (share(int(layer["open_value"]), quantity, layer["open_quantity"]) if layer else 0), ()
    return receipt_value(inventory_unit_cost(db, company, item, warehouse) or 0, quantity), ()


def post_sales_amount(store, db, company, posting, price, quantity, *, cancellation=False):
    settings = _settings(db, company)
    if settings is None or price is None:
        return
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    amount = receipt_value(price, quantity)
    if (posting.entity == "CreditNotes") != cancellation:
        amount = -amount
    _add_journal(store, db, company, posting, ((accounts["ar-clearing"], amount),
                                             (accounts["sales-revenue"], -amount)))
