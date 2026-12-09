"""Manual local-currency business partner reconciliation of posted control lines."""

import json

from .finance_setup import check_period, iso
from .state import _MAX_ENTRY, _as_number, _fields, _invalid, _missing, _modification_time, _quantity, _required_text
from .valuation import OBJECT_TYPES, represent_journal

TABLE = ("finance_reconciliations", "entry")
ENTITY = "InternalReconciliations"
GET_OPEN = "InternalReconciliationsService_GetOpenTransactions"
CANCEL = "InternalReconciliationsService_Cancel"
SCHEMA = """
CREATE TABLE IF NOT EXISTS finance_reconciliations (
    company TEXT NOT NULL, entry INTEGER NOT NULL, recon_date TEXT NOT NULL, cancellation_date TEXT,
    PRIMARY KEY (company, entry)
);
CREATE TABLE IF NOT EXISTS finance_reconciliation_lines (
    company TEXT NOT NULL, entry INTEGER NOT NULL, line INTEGER NOT NULL, entity TEXT NOT NULL,
    document INTEGER NOT NULL, amount TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (company, entry, line), FOREIGN KEY (company, entry) REFERENCES finance_reconciliations (company, entry)
);
CREATE INDEX IF NOT EXISTS finance_reconciliation_documents ON finance_reconciliation_lines (company, entity, document);
"""


def reconciled(db, company, entity, entry, as_of=None):
    rows = db.execute("""SELECT l.amount FROM finance_reconciliation_lines l JOIN finance_reconciliations r USING (company, entry)
                         WHERE l.company = ? AND l.entity = ? AND l.document = ? AND (? IS NULL OR r.recon_date <= ?)
                         AND (r.cancellation_date IS NULL OR r.cancellation_date > ?)""",
                      (company, entity, entry, as_of, as_of, as_of))
    return sum(int(row["amount"]) for row in rows)


def later_dates(db, company, entity, document, date):
    return {row["recon_date"] for row in db.execute("""SELECT r.recon_date FROM finance_reconciliation_lines l
            JOIN finance_reconciliations r USING (company, entry) WHERE l.company = ? AND l.entity = ?
            AND l.document = ? AND r.recon_date > ?""", (company, entity, document, date))}


def _valid_id(value, field, *, zero=False):
    if type(value) is str and value.isascii() and value.isdigit() and len(value) <= 10:
        value = int(value)
    if type(value) is not int or not (0 if zero else 1) <= value <= _MAX_ENTRY:
        raise _invalid(f"{field} must be a valid transaction identifier.")
    return value


def _local_currency(db, company, currency):
    if currency is None:
        return True
    return db.execute("SELECT 1 FROM finance_currencies WHERE company = ? AND code = ? AND local",
                      (company, currency)).fetchone() is not None


def _matching_line(db, company, journal):
    accounts = db.execute("SELECT account FROM finance_journal_parties WHERE company = ? AND entry = ?",
                          (company, journal["entry"])).fetchall()
    if len(accounts) != 1:
        return None
    return next((row for row in represent_journal(db, company, journal)["JournalEntryLines"]
                 if row["AccountCode"] == accounts[0]["account"]), None)


def _open_row(db, company, journal, *, as_of=None):
    from .finance import FINANCIAL_DOCUMENTS, PAYMENTS, _paid, _terms
    from .trade import TABLES

    account_line = _matching_line(db, company, journal)
    if account_line is None or as_of and as_of < journal["posting_date"]:
        return None
    entity, document = journal["entity"], journal["document"]
    if entity in FINANCIAL_DOCUMENTS:
        header = db.execute(f"SELECT cancelled FROM {TABLES[entity]} WHERE company = ? AND entry = ?",
                            (company, document)).fetchone()
        terms = _terms(db, company, entity, document)
        if terms is None or not _local_currency(db, company, terms["currency"]):
            return None
        cancelled = terms["cancellation_date"]
        if header["cancelled"] and (not as_of or not cancelled or cancelled <= as_of):
            return None
        paid, _ = _paid(db, company, entity, document, as_of=as_of)
        open_amount = int(terms["local_net"]) + int(terms["local_tax"]) - paid
    elif entity in PAYMENTS:
        table, _ = PAYMENTS[entity]
        row = db.execute(f"SELECT data, cancellation_date FROM {table} WHERE company = ? AND entry = ?",
                         (company, document)).fetchone()
        if row["cancellation_date"] and (not as_of or row["cancellation_date"] <= as_of):
            return None
        data = json.loads(row["data"])
        if not _local_currency(db, company, data.get("DocCurrency")):
            return None
        open_amount = data["_LocalOnAccount"] - reconciled(db, company, entity, document, as_of)
    else:
        return None
    if open_amount <= 0:
        return None
    return open_amount, {"CashDiscount": None, "CreditOrDebit": "codDebit" if account_line["Debit"] else "codCredit",
                         "ReconcileAmount": _as_number(open_amount), "Selected": "tNO", "ShortName": account_line["ShortName"],
                         "SrcObjTyp": str(OBJECT_TYPES[entity]), "SrcObjAbs": document,
                         "TransId": journal["entry"], "TransRowId": account_line["Line_ID"]}


def create(store, db, company, payload):
    from .finance import settlement_dates

    _fields(payload, ("CardOrAccount", "ReconDate", "InternalReconciliationOpenTransRows"))
    if payload["CardOrAccount"] != "coaCard":
        raise _invalid("Reconciliation requires a business partner.")
    date = iso(payload["ReconDate"], "ReconDate")
    check_period(db, company, ENTITY, date)
    lines = payload["InternalReconciliationOpenTransRows"]
    if not isinstance(lines, list) or not lines:
        raise _invalid("InternalReconciliationOpenTransRows must contain reconciliation rows.")
    result, seen = [], set()
    card = None
    debit = credit = 0
    for line in lines:
        _fields(line, ("TransId", "TransRowId", "ReconcileAmount"), ("CashDiscount", "CreditOrDebit", "Selected",
                                                                   "ShortName", "SrcObjTyp", "SrcObjAbs"))
        selected = line.get("Selected", "tYES")
        if selected == "tNO":
            continue
        if selected != "tYES" or line.get("CashDiscount") not in (None, 0):
            raise _invalid("Selected must be tYES or tNO and CashDiscount must be empty or zero.")
        journal_id = _valid_id(line["TransId"], "TransId")
        journal_line = _valid_id(line["TransRowId"], "TransRowId", zero=True)
        if journal_id in seen:
            raise _invalid("Each journal transaction can only be selected once.")
        seen.add(journal_id)
        journal = db.execute("SELECT * FROM journal_entries WHERE company = ? AND entry = ?", (company, journal_id)).fetchone()
        if journal is None or journal["posting_date"] > date:
            raise _invalid("Each transaction must exist and post on or before ReconDate.")
        opened = _open_row(db, company, journal)
        amount = _quantity(line["ReconcileAmount"])
        if not opened or opened[0] < amount or opened[1]["TransRowId"] != journal_line:
            raise _invalid("Each row must identify a local-currency business partner line with enough open balance.")
        for event in settlement_dates(db, company, journal["entity"], journal["document"], date):
            historical = _open_row(db, company, journal, as_of=event)
            if not historical or historical[0] < amount:
                raise _invalid("The reconciliation would exceed a historical open balance.")
        row = opened[1]
        for field in ("CreditOrDebit", "ShortName", "SrcObjTyp", "SrcObjAbs"):
            if field in line and str(line[field]) != str(row[field]):
                raise _invalid(f"{field} does not match the posted control line.")
        card = card or row["ShortName"]
        if card != row["ShortName"]:
            raise _invalid("Reconciliation rows must belong to a single business partner.")
        if row["CreditOrDebit"] == "codDebit":
            debit += amount
        else:
            credit += amount
        result.append((journal["entity"], journal["document"], str(amount),
                       json.dumps({**row, "Selected": "tYES", "ReconcileAmount": _as_number(amount)})))
    if not debit or credit != debit:
        raise _invalid("Reconciliation requires equal positive debit and credit amounts.")
    entry = store._next_entry(db, company, TABLE[0])
    db.execute("INSERT INTO finance_reconciliations VALUES (?, ?, ?, NULL)", (company, entry, date))
    db.executemany("INSERT INTO finance_reconciliation_lines VALUES (?, ?, ?, ?, ?, ?, ?)",
                   ((company, entry, line, *values) for line, values in enumerate(result)))
    return entry


def represent(db, company, row):
    lines = [(int(line["amount"]), json.loads(line["data"])) for line in db.execute(
        "SELECT amount, data FROM finance_reconciliation_lines WHERE company = ? AND entry = ? ORDER BY line",
        (company, row["entry"]))]
    return {"ReconNum": row["entry"], "ReconDate": row["recon_date"], "CardOrAccount": "coaCard",
            "Canceled": "tYES" if row["cancellation_date"] else "tNO", "CancellationDate": row["cancellation_date"],
            "Total": _as_number(sum(amount for amount, line in lines if line["CreditOrDebit"] == "codDebit")),
            "InternalReconciliationOpenTransRows": [line for _, line in lines]}


def service_action(store, db, company, action, payload):
    if action == CANCEL:
        _fields(payload, ("InternalReconciliationParams",))
        args = payload["InternalReconciliationParams"]
        _fields(args, ("ReconNum",))
        entry = _valid_id(args["ReconNum"], "ReconNum")
        row = store._find(db, company, *TABLE, entry)
        if row is None:
            raise _missing(ENTITY, entry)
        if row["cancellation_date"]:
            raise _invalid("This reconciliation is already cancelled.")
        date = _modification_time()[0]
        if date < row["recon_date"]:
            raise _invalid("The cancellation date precedes the reconciliation.")
        check_period(db, company, ENTITY, date)
        db.execute("UPDATE finance_reconciliations SET cancellation_date = ? WHERE company = ? AND entry = ?", (date, company, entry))
        return None
    _fields(payload, ("InternalReconciliationOpenTransParams",))
    args = payload["InternalReconciliationOpenTransParams"]
    _fields(args, ("CardOrAccount", "InternalReconciliationBPs", "ReconDate"))
    if args["CardOrAccount"] != "coaCard":
        raise _invalid("Reconciliation requires business partners.")
    date = iso(args["ReconDate"], "ReconDate")
    selected = args["InternalReconciliationBPs"]
    if not isinstance(selected, list) or not selected:
        raise _invalid("InternalReconciliationBPs must select at least one business partner.")
    codes = set()
    for row in selected:
        _fields(row, ("BPCode",))
        code = _required_text(row, "BPCode")
        store._require_master(db, company, "BusinessPartners", code)
        codes.add(code)
    rows = db.execute("""SELECT j.*, p.card_code FROM journal_entries j JOIN finance_journal_parties p USING (company, entry)
                         WHERE j.company = ? AND j.posting_date <= ? ORDER BY j.entry""", (company, date)).fetchall()
    open_rows = []
    for journal in rows:
        if journal["card_code"] in codes:
            opened = _open_row(db, company, journal, as_of=date)
            if opened:
                open_rows.append(opened[1])
    return {"CardOrAccount": "coaCard", "ReconDate": date, "InternalReconciliationOpenTransRows": open_rows}
