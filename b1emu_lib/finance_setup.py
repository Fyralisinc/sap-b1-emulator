"""Company-scoped tax, exchange-rate, and posting-period setup."""

import json
import re

from .state import StateError, _UNITS, _as_number, _date, _fields, _invalid, _missing, _quantity, _required_text
from .valuation import rounded_ratio

TABLES = {"Currencies": ("finance_currencies", "code"), "VatGroups": ("finance_vat_groups", "code"),
          "PostingPeriods": ("finance_periods", "code")}
SCHEMA = """
CREATE TABLE IF NOT EXISTS finance_currencies (
    company TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL, local INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (company, code)
);
CREATE UNIQUE INDEX IF NOT EXISTS finance_one_local ON finance_currencies (company) WHERE local = 1;
CREATE TABLE IF NOT EXISTS finance_rates (
    company TEXT NOT NULL, currency TEXT NOT NULL, rate_date TEXT NOT NULL, rate INTEGER NOT NULL,
    PRIMARY KEY (company, currency, rate_date),
    FOREIGN KEY (company, currency) REFERENCES finance_currencies (company, code)
);
CREATE TABLE IF NOT EXISTS finance_vat_groups (
    company TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (company, code)
);
CREATE TABLE IF NOT EXISTS finance_periods (
    company TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
    PRIMARY KEY (company, code)
);
"""
PERIOD_STATUSES = {"ltUnlocked": "N", "ltUnlockedExceptSales": "S", "ltPeriodClosing": "C", "ltLocked": "Y"}
SALES = {"Orders", "DeliveryNotes", "Invoices", "CreditNotes", "ReturnRequest", "Returns"}
_FIELDS = {
    "Currencies": (("Code", "Name"), ("DocumentsCode", "InternationalDescription", "IsLocalCurrency")),
    "VatGroups": (("Code", "Name", "TaxAccount", "VatGroups_Lines"), ("Category",)),
    "PostingPeriods": (("Code", "Name", "PostingDateFrom", "PostingDateTo"),
                       ("DueDateFrom", "DueDateTo", "TaxDateFrom", "TaxDateTo", "PeriodStatus")),
}


def iso(value, field, *, compact=False):
    if compact and isinstance(value, str) and re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    try:
        return _date({"DocDate": value}, None)
    except StateError:
        raise _invalid(f"{field} must be an ISO calendar date in YYYY-MM-DD format.") from None


def create(store, db, company, entity, payload):
    required, optional = _FIELDS[entity]
    _fields(payload, required, optional)
    code = _required_text(payload, "Code")
    table, key = TABLES[entity]
    if store._find(db, company, table, key, code) is not None:
        raise _invalid(f"{entity} code {code!r} already exists.")
    _save(db, company, entity, dict(payload))
    return code


def patch(store, db, company, entity, code, payload):
    required, optional = _FIELDS[entity]
    fields = set(required + optional) - {"Code", "IsLocalCurrency"}
    _fields(payload, (), fields)
    table, key = TABLES[entity]
    row = store._find(db, company, table, key, code)
    if row is None:
        raise _missing(entity, code)
    _save(db, company, entity, {**json.loads(row["data"]), **payload})


def _save(db, company, entity, data):
    code = data["Code"]
    _required_text(data, "Name")
    if entity == "Currencies":
        if not re.fullmatch(r"[A-Z][A-Z0-9]{0,2}", code):
            raise _invalid("Currency Code must have up to three uppercase letters or digits.")
        local = data.get("IsLocalCurrency", "tNO")
        if local not in ("tYES", "tNO"):
            raise _invalid("IsLocalCurrency must be tYES or tNO.")
        if local == "tYES" and db.execute("SELECT 1 FROM finance_currencies WHERE company = ? AND local AND code <> ?",
                                         (company, code)).fetchone():
            raise _invalid("The company already has a local currency.")
        for field in ("DocumentsCode", "InternationalDescription"):
            if field in data:
                _required_text(data, field)
        data["IsLocalCurrency"] = local
        db.execute("""INSERT INTO finance_currencies VALUES (?, ?, ?, ?) ON CONFLICT (company, code)
                      DO UPDATE SET data = excluded.data""", (company, code, json.dumps(data), local == "tYES"))
    elif entity == "VatGroups":
        _required_text(data, "TaxAccount")
        category = data.get("Category")
        if category not in (None, "bovcInputTax", "bovcOutputTax"):
            raise _invalid("Category must be bovcInputTax or bovcOutputTax.")
        rates = data["VatGroups_Lines"]
        if not isinstance(rates, list) or not rates:
            raise _invalid("VatGroups_Lines must contain at least one effective rate.")
        effective = {}
        for row in rates:
            _fields(row, ("Effectivefrom", "Rate"))
            date = iso(row["Effectivefrom"], "Effectivefrom", compact=True)
            if date in effective:
                raise _invalid("Effective VAT dates must be unique in the group.")
            effective[date] = _as_number(_quantity(row["Rate"], allow_zero=True, maximum=100))
        data["VatGroups_Lines"] = [{"Effectivefrom": date, "Rate": rate} for date, rate in sorted(effective.items())]
        db.execute("""INSERT INTO finance_vat_groups VALUES (?, ?, ?) ON CONFLICT (company, code)
                      DO UPDATE SET data = excluded.data""", (company, code, json.dumps(data)))
    else:
        start = iso(data["PostingDateFrom"], "PostingDateFrom")
        end = iso(data["PostingDateTo"], "PostingDateTo")
        status = data.get("PeriodStatus", "ltUnlocked")
        if not isinstance(status, str) or status not in PERIOD_STATUSES:
            raise _invalid("Invalid PeriodStatus.")
        if end < start:
            raise _invalid("PostingDateTo must be on or after PostingDateFrom.")
        if db.execute("SELECT 1 FROM finance_periods WHERE company = ? AND code <> ? AND start <= ? AND end >= ?",
                      (company, code, end, start)).fetchone():
            raise _invalid("Posting periods cannot overlap.")
        data["PeriodStatus"] = status
        for kind in ("DueDate", "TaxDate"):
            lower, upper = f"{kind}From", f"{kind}To"
            for field in (lower, upper):
                if field in data:
                    data[field] = iso(data[field], field)
            if lower in data and upper in data and data[lower] > data[upper]:
                raise _invalid(f"{upper} must be on or after {lower}.")
        db.execute("""INSERT INTO finance_periods VALUES (?, ?, ?, ?, ?) ON CONFLICT (company, code)
                      DO UPDATE SET data = excluded.data, start = excluded.start, end = excluded.end""",
                   (company, code, json.dumps(data), start, end))


def represent(row):
    return json.loads(row["data"])


def check_period(db, company, entity, posting, *, due=None, tax=None):
    if not db.execute("SELECT 1 FROM finance_periods WHERE company = ? LIMIT 1", (company,)).fetchone():
        return
    row = db.execute("SELECT data FROM finance_periods WHERE company = ? AND start <= ? AND end >= ?",
                     (company, posting, posting)).fetchone()
    if row is None:
        raise _invalid("Posting date is outside the configured posting periods.")
    period = json.loads(row["data"])
    status = period["PeriodStatus"]
    if status == "ltLocked" or (status == "ltUnlockedExceptSales" and entity in SALES):
        raise _invalid("The posting period does not permit this document.")
    for name, date in (("DueDate", due), ("TaxDate", tax)):
        if date and ((name + "From" in period and date < period[name + "From"])
                     or (name + "To" in period and date > period[name + "To"])):
            raise _invalid(f"{name} is outside the configured posting period range.")


def currency_rate(db, company, data, date):
    local = db.execute("SELECT code FROM finance_currencies WHERE company = ? AND local", (company,)).fetchone()
    local = local["code"] if local else None
    currency = _required_text(data, "DocCurrency") if "DocCurrency" in data else local
    if "DocRate" in data and not currency:
        raise _invalid("DocRate requires a configured document currency.")
    if currency == local:
        if "DocRate" in data and _quantity(data["DocRate"]) != _UNITS:
            raise _invalid("The rate for local currency must equal 1.")
        return currency, _UNITS
    if local is None:
        raise _invalid("Configure the local currency before using foreign currency.")
    if not db.execute("SELECT 1 FROM finance_currencies WHERE company = ? AND code = ?", (company, currency)).fetchone():
        raise _invalid(f"Currency {currency!r} does not exist in this company.")
    if "DocRate" in data:
        return currency, _quantity(data["DocRate"])
    row = db.execute("SELECT rate FROM finance_rates WHERE company = ? AND currency = ? AND rate_date = ?",
                     (company, currency, date)).fetchone()
    if row is None:
        raise _invalid(f"No exchange rate exists for {currency!r} on {date}.")
    return currency, row["rate"]


def exchange_rate(store, db, company, action, payload):
    write = action == "SBOBobService_SetCurrencyRate"
    date_field = "RateDate" if write else "Date"
    required = ("Currency", date_field, "Rate") if write else ("Currency", date_field)
    _fields(payload, required)
    currency = _required_text(payload, "Currency").upper()
    row = store._require_master(db, company, "Currencies", currency)
    date = iso(payload[date_field], date_field, compact=True)
    if write:
        rate = _quantity(payload["Rate"])
        if row["local"] and rate != _UNITS:
            raise _invalid("The rate for local currency must equal 1.")
        db.execute("""INSERT INTO finance_rates VALUES (?, ?, ?, ?) ON CONFLICT (company, currency, rate_date)
                      DO UPDATE SET rate = excluded.rate""", (company, currency, date, rate))
        return None
    return {"value": _as_number(currency_rate(db, company, {"DocCurrency": currency}, date)[1])}


def converted(amount, rate):
    return (1 if amount >= 0 else -1) * rounded_ratio(abs(amount) * rate, _UNITS)


def tax_rate(db, company, code, date, *, sales):
    row = db.execute("SELECT data FROM finance_vat_groups WHERE company = ? AND code = ?", (company, code)).fetchone()
    if row is None:
        raise _invalid(f"VAT group {code!r} does not exist in this company.")
    data = json.loads(row["data"])
    category = "bovcOutputTax" if sales else "bovcInputTax"
    if data.get("Category") not in (None, category):
        raise _invalid("The VAT group category does not match the document type.")
    for rate in reversed(data["VatGroups_Lines"]):
        if rate["Effectivefrom"] <= date:
            return _quantity(rate["Rate"], allow_zero=True), data["TaxAccount"]
    raise _invalid(f"No VAT rate for {code!r} is effective on {date}.")
