"""Financial document totals, payment applications, and historical open-item aging."""

import json
from collections import defaultdict
from datetime import date

from .finance_setup import SALES, check_period, converted, currency_rate, iso, tax_rate
from .number_valuation import share
from .reconciliation import later_dates as later_reconciliations, reconciled
from .state import _MAX_ENTRY, _UNITS, _as_number, _fields, _invalid, _modification_time, _quantity, _required_text
from .valuation import ACCOUNTS, OBJECT_TYPES, PRICE_FIELDS, Posting, _add_journal, _settings, receipt_value, rounded_ratio

PAYMENTS = {"IncomingPayments": ("incoming_payments", "entry"), "VendorPayments": ("vendor_payments", "entry")}
FINANCIAL_DOCUMENTS = {
    "Invoices": ("cCustomer", 1, "it_Invoice"), "CreditNotes": ("cCustomer", -1, "it_CredItnote"),
    "PurchaseInvoices": ("cSupplier", 1, "it_PurchaseInvoice"),
    "PurchaseCreditNotes": ("cSupplier", -1, "it_PurchaseCreditNote"),
}
TERMS_FIELDS = ("DocDueDate", "TaxDate", "DocCurrency", "DocRate")
SCHEMA = """
CREATE TABLE IF NOT EXISTS finance_document_terms (
    company TEXT NOT NULL, entity TEXT NOT NULL, document INTEGER NOT NULL, due_date TEXT NOT NULL,
    tax_date TEXT NOT NULL, currency TEXT, rate INTEGER NOT NULL, net TEXT NOT NULL,
    tax TEXT NOT NULL, local_net TEXT NOT NULL, local_tax TEXT NOT NULL, cancellation_date TEXT,
    PRIMARY KEY (company, entity, document)
);
CREATE TABLE IF NOT EXISTS finance_document_tax (
    company TEXT NOT NULL, entity TEXT NOT NULL, document INTEGER NOT NULL, line INTEGER NOT NULL,
    code TEXT NOT NULL, rate INTEGER NOT NULL, amount TEXT NOT NULL, local_amount TEXT NOT NULL, account TEXT NOT NULL,
    PRIMARY KEY (company, entity, document, line)
);
CREATE TABLE IF NOT EXISTS finance_service_lines (
    company TEXT NOT NULL, entity TEXT NOT NULL, document INTEGER NOT NULL, line INTEGER NOT NULL,
    expense_account TEXT NOT NULL, description TEXT, amount TEXT NOT NULL,
    PRIMARY KEY (company, entity, document, line)
);
CREATE TABLE IF NOT EXISTS incoming_payments (
    company TEXT NOT NULL, entry INTEGER NOT NULL, card_code TEXT NOT NULL, doc_date TEXT NOT NULL,
    data TEXT NOT NULL, cancellation_date TEXT, cancellation_entry INTEGER,
    PRIMARY KEY (company, entry), FOREIGN KEY (company, card_code) REFERENCES business_partners (company, code)
);
CREATE TABLE IF NOT EXISTS vendor_payments (
    company TEXT NOT NULL, entry INTEGER NOT NULL, card_code TEXT NOT NULL, doc_date TEXT NOT NULL,
    data TEXT NOT NULL, cancellation_date TEXT, cancellation_entry INTEGER,
    PRIMARY KEY (company, entry), FOREIGN KEY (company, card_code) REFERENCES business_partners (company, code)
);
CREATE TABLE IF NOT EXISTS finance_payment_applications (
    company TEXT NOT NULL, entity TEXT NOT NULL, payment INTEGER NOT NULL, document_entity TEXT NOT NULL,
    document INTEGER NOT NULL, amount TEXT NOT NULL, local_amount TEXT NOT NULL,
    PRIMARY KEY (company, entity, payment, document_entity, document)
);
CREATE INDEX IF NOT EXISTS applied_finance_document ON finance_payment_applications (company, document_entity, document);
CREATE TABLE IF NOT EXISTS finance_journal_parties (
    company TEXT NOT NULL, entry INTEGER NOT NULL, account TEXT NOT NULL, card_code TEXT NOT NULL,
    PRIMARY KEY (company, entry, account),
    FOREIGN KEY (company, card_code) REFERENCES business_partners (company, code)
);
"""


def _terms(db, company, entity, entry):
    return db.execute("SELECT * FROM finance_document_terms WHERE company = ? AND entity = ? AND document = ?",
                      (company, entity, entry)).fetchone()


def document_terms(db, company, entity, payload, date):
    due = iso(payload.get("DocDueDate", date), "DocDueDate")
    tax = iso(payload.get("TaxDate", date), "TaxDate")
    check_period(db, company, entity, date, due=due, tax=tax)
    currency, rate = currency_rate(db, company, payload, date)
    return due, tax, currency, rate


def record_line(db, company, posting, line, price, quantity, terms, *, base=None):
    _, tax_date, currency, rate = terms
    if base:
        base_entity, entry, number = base
        previous_terms = _terms(db, company, base_entity, entry)
        if previous_terms and previous_terms["currency"] != currency and not any(field in line for field in PRICE_FIELDS):
            raise _invalid("Specify a unit price when copying between document currencies.")
    amount = receipt_value(price, quantity) or 0
    tax, local_tax = 0, 0
    if "VatGroup" in line:
        code = _required_text(line, "VatGroup")
    elif base:
        previous_tax = db.execute("SELECT code FROM finance_document_tax WHERE company = ? AND entity = ? AND document = ? AND line = ?",
                                  (company, base_entity, entry, number)).fetchone()
        code = previous_tax["code"] if previous_tax else None
    else:
        code = None
    if code:
        percent, account = tax_rate(db, company, code, tax_date, sales=posting.entity in SALES)
        tax = rounded_ratio(amount * percent, 100 * _UNITS)
        local_tax = converted(tax, rate)
        db.execute("INSERT INTO finance_document_tax VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (company, posting.entity, posting.document, posting.line, code, percent, str(tax), str(local_tax), account))
    return amount, tax, converted(amount, rate), local_tax


def _accounts(db, company):
    settings = _settings(db, company)
    return {**ACCOUNTS, **(json.loads(settings["accounts"]) if settings is not None else {})}


def _set_journal_partner(db, company, posting, card, sales):
    account = _accounts(db, company)["ar-clearing" if sales else "ap-clearing"]
    db.execute("""INSERT OR REPLACE INTO finance_journal_parties
                  SELECT j.company, j.entry, l.account, ? FROM journal_entries j JOIN journal_lines l USING (company, entry)
                  WHERE j.company = ? AND j.entity = ? AND j.document = ? AND l.account = ?""",
               (card, company, posting.entity, posting.document, account))


def _commercial_lines(db, company, entity, entry, net, tax, *, reverse=False, service_accounts=None):
    category, sign, _ = FINANCIAL_DOCUMENTS[entity]
    sales = category == "cCustomer"
    sign = sign if sales else -sign
    if reverse:
        sign = -sign
    accounts = _accounts(db, company)
    control = accounts["ar-clearing" if sales else "ap-clearing"]
    lines = []
    if not sales and not reverse and service_accounts is None:
        already = db.execute("""SELECT balance FROM journal_entries JOIN journal_lines USING (company, entry)
                              WHERE company = ? AND entity = ? AND document = ? AND account = ?""",
                             (company, entity, entry, control)).fetchone()
        net -= sign * (int(already["balance"]) if already else 0)
    offsets = service_accounts or {accounts["sales-revenue" if sales else "purchase-expense"]: net}
    lines.append((control, sign * (net + tax)))
    lines.extend((account, -sign * amount) for account, amount in offsets.items())
    for row in db.execute("""SELECT account, local_amount FROM finance_document_tax
                             WHERE company = ? AND entity = ? AND document = ? ORDER BY line""", (company, entity, entry)):
        lines.append((row["account"], -sign * int(row["local_amount"])))
    return lines


def finish_document(store, db, company, posting, terms, totals, *, service_accounts=None):
    due, tax_date, currency, rate = terms
    entity, entry = posting.entity, posting.document
    net, tax, local_net, local_tax = totals
    db.execute("INSERT INTO finance_document_terms VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
               (company, entity, entry, due, tax_date, currency, rate, *(str(amount) for amount in totals)))
    if entity in FINANCIAL_DOCUMENTS:
        from .trade import TABLES

        _add_journal(store, db, company, posting,
                     _commercial_lines(db, company, entity, entry, local_net, local_tax, service_accounts=service_accounts))
        card = db.execute(f"SELECT card_code FROM {TABLES[entity]} WHERE company = ? AND entry = ?",
                          (company, entry)).fetchone()["card_code"]
        _set_journal_partner(db, company, posting, card, entity in SALES)


def create_service_invoice(store, db, company, entity, entry, date, terms, lines):
    if entity not in ("Invoices", "PurchaseInvoices"):
        raise _invalid("Service lines are supported on A/R and A/P invoices.")
    totals, accounts = [0, 0, 0, 0], defaultdict(int)
    for number, line in enumerate(lines):
        _fields(line, ("AccountCode", "LineTotal"), ("ItemDescription", "VatGroup"))
        account = _required_text(line, "AccountCode")
        description = _required_text(line, "ItemDescription") if "ItemDescription" in line else None
        amount = _quantity(line["LineTotal"])
        posting = Posting(entity, entry, number, date)
        amounts = record_line(db, company, posting, line, amount, _UNITS, terms)
        accounts[account] += amounts[2]
        for index, value in enumerate(amounts):
            totals[index] += value
        db.execute("INSERT INTO finance_service_lines VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (company, entity, entry, number, account, description, str(amount)))
    finish_document(store, db, company, Posting(entity, entry, 0, date), terms, totals, service_accounts=accounts)


def _paid(db, company, entity, entry, *, as_of=None):
    category = FINANCIAL_DOCUMENTS[entity][0]
    payment_entity = "IncomingPayments" if category == "cCustomer" else "VendorPayments"
    table, _ = PAYMENTS[payment_entity]
    records = db.execute(f"""SELECT a.amount, a.local_amount FROM finance_payment_applications a
                             JOIN {table} p ON p.company = a.company AND p.entry = a.payment
                             WHERE a.company = ? AND a.entity = ? AND a.document_entity = ? AND a.document = ?
                             AND (? IS NULL OR p.doc_date <= ?) AND (p.cancellation_date IS NULL OR p.cancellation_date > ?)""",
                         (company, payment_entity, entity, entry, as_of, as_of, as_of))
    amount = local = reconciled(db, company, entity, entry, as_of)
    for row in records:
        amount += int(row["amount"])
        local += int(row["local_amount"])
    return amount, local


def settlement_dates(db, company, entity, entry, date):
    dates = {date} | later_reconciliations(db, company, entity, entry, date)
    if entity in FINANCIAL_DOCUMENTS:
        category = FINANCIAL_DOCUMENTS[entity][0]
        payment_entity = "IncomingPayments" if category == "cCustomer" else "VendorPayments"
        table, _ = PAYMENTS[payment_entity]
        dates.update(row["doc_date"] for row in db.execute(f"""SELECT p.doc_date FROM finance_payment_applications a
                     JOIN {table} p ON p.company = a.company AND p.entry = a.payment WHERE a.company = ? AND a.entity = ?
                     AND a.document_entity = ? AND a.document = ? AND p.doc_date > ?""",
                     (company, payment_entity, entity, entry, date)))
    return sorted(dates)


def represented_document(db, company, entity, header):
    entry = header["DocEntry"]
    terms = _terms(db, company, entity, entry)
    if terms is None:
        return
    amount, tax = (int(terms[field]) for field in ("net", "tax"))
    total, local = amount + tax, int(terms["local_net"]) + int(terms["local_tax"])
    header.update(DocDueDate=terms["due_date"], TaxDate=terms["tax_date"], DocRate=_as_number(terms["rate"]),
                  DocTotal=_as_number(local), VatSum=_as_number(int(terms["local_tax"])))
    if terms["currency"]:
        header["DocCurrency"] = terms["currency"]
        if terms["rate"] != _UNITS or db.execute("SELECT 1 FROM finance_currencies WHERE company = ? AND code = ? AND NOT local",
                                                (company, terms["currency"])).fetchone():
            header.update(DocTotalFc=_as_number(total), VatSumFc=_as_number(tax))
    if entity in FINANCIAL_DOCUMENTS:
        paid, paid_local = _paid(db, company, entity, entry)
        header.update(PaidToDate=_as_number(paid_local), BalanceDue=_as_number(local - paid_local))
        if terms["currency"]:
            header.update(PaidToDateFC=_as_number(paid), BalanceDueFC=_as_number(total - paid))
        if total and paid == total:
            header["DocumentStatus"] = "bost_Close"
    lines = {row["line"]: row for row in db.execute("""SELECT * FROM finance_document_tax
             WHERE company = ? AND entity = ? AND document = ?""", (company, entity, entry))}
    services = db.execute("SELECT * FROM finance_service_lines WHERE company = ? AND entity = ? AND document = ? ORDER BY line",
                          (company, entity, entry)).fetchall()
    if services:
        header["DocType"] = "dDocument_Service"
        header["DocumentLines"] = [{"LineNum": row["line"], "AccountCode": row["expense_account"],
                                    "ItemDescription": row["description"], "LineTotal": _as_number(int(row["amount"]))}
                                   for row in services]
    for line in header["DocumentLines"]:
        row = lines.get(line["LineNum"])
        if row:
            line.update(VatGroup=row["code"], TaxPercentagePerRow=_as_number(row["rate"]),
                        TaxTotal=_as_number(int(row["local_amount"])))


def cancel_credit(store, db, company, entry, cancellation, date, *, reversing_all):
    entity = "CreditNotes"
    if _paid(db, company, entity, entry)[0]:
        raise _invalid("Cancel the applied payment before cancelling its credit note.")
    terms = _terms(db, company, entity, entry)
    if terms is None:
        return False
    check_period(db, company, entity, date)
    db.execute("UPDATE finance_document_terms SET cancellation_date = ? WHERE company = ? AND entity = ? AND document = ?",
               (date, company, entity, entry))
    db.execute("""INSERT INTO finance_document_terms SELECT company, entity, ?, ?, ?, currency, rate, net, tax,
                  local_net, local_tax, ? FROM finance_document_terms WHERE company = ? AND entity = ? AND document = ?""",
               (cancellation, date, date, date, company, entity, entry))
    db.execute("""INSERT INTO finance_document_tax SELECT company, entity, ?, line, code, rate, amount, local_amount, account
                  FROM finance_document_tax WHERE company = ? AND entity = ? AND document = ?""",
               (cancellation, company, entity, entry))
    if not reversing_all:
        _add_journal(store, db, company, Posting(entity, cancellation, 0, date),
                     _commercial_lines(db, company, entity, entry, int(terms["local_net"]), int(terms["local_tax"]), reverse=True))
    return True


def _application(db, company, category, card, currency, payment_date, line):
    from .trade import TABLES

    _fields(line, ("DocEntry",), ("SumApplied", "AppliedFC", "InvoiceType", "InstallmentId"))
    default = "it_Invoice" if category == "cCustomer" else "it_PurchaseInvoice"
    kind = line.get("InvoiceType", default)
    match = next(((entity, sign, label) for entity, (side, sign, label) in FINANCIAL_DOCUMENTS.items()
                  if side == category and (kind == label or type(kind) is int and kind == OBJECT_TYPES[entity])), None)
    if match is None:
        raise _invalid("InvoiceType does not match the payment business partner type.")
    entity, sign, label = match
    entry = line["DocEntry"]
    if type(entry) is not int or not 0 < entry <= _MAX_ENTRY:
        raise _invalid("PaymentInvoices DocEntry must identify a financial document.")
    if "InstallmentId" in line and (type(line["InstallmentId"]) is not int or line["InstallmentId"] not in (0, 1)):
        raise _invalid("Only the first installment is supported.")
    header = db.execute(f"SELECT card_code, doc_date, cancelled FROM {TABLES[entity]} WHERE company = ? AND entry = ?",
                        (company, entry)).fetchone()
    terms = _terms(db, company, entity, entry)
    if header is None or terms is None or header["cancelled"] or header["card_code"] != card:
        raise _invalid("PaymentInvoices must identify a posted document of this business partner.")
    if header["doc_date"] > payment_date:
        raise _invalid("The payment date precedes its applied document.")
    local_currency = db.execute("SELECT code FROM finance_currencies WHERE company = ? AND local", (company,)).fetchone()
    local_currency = local_currency["code"] if local_currency else None
    source_currency = terms["currency"] or local_currency
    if source_currency != currency:
        raise _invalid("The payment and its applied documents must have the same currency.")
    total = int(terms["net"]) + int(terms["tax"])
    local_total = int(terms["local_net"]) + int(terms["local_tax"])
    paid, paid_local = _paid(db, company, entity, entry)
    foreign = currency != local_currency
    local_requested = _quantity(line.get("SumApplied", 0), allow_zero=True)
    foreign_requested = _quantity(line.get("AppliedFC", 0), allow_zero=True)
    if foreign and foreign_requested:
        amount = foreign_requested
    elif foreign and local_requested:
        amount = share(total - paid, local_requested, local_total - paid_local)
    elif not foreign and not foreign_requested:
        amount = local_requested
    else:
        raise _invalid("AppliedFC requires a foreign-currency payment and invoice.")
    if not amount:
        raise _invalid("Specify a positive SumApplied or AppliedFC.")
    if paid + amount > total:
        raise _invalid("SumApplied exceeds the document's open balance.")
    if any(_paid(db, company, entity, entry, as_of=event)[0] + amount > total
           for event in settlement_dates(db, company, entity, entry, payment_date)):
        raise _invalid("SumApplied would exceed a historical open balance.")
    local = share(local_total - paid_local, amount, total - paid)
    if local_requested and local_requested != local:
        raise _invalid("SumApplied does not match the local carrying amount of the invoice application.")
    return entity, entry, sign, label, amount, local


def create_payment(store, db, company, entity, payload):
    _fields(payload, ("CardCode",), ("DocDate", "TaxDate", "DocCurrency", "DocRate", "CashAccount", "CashSum",
                                    "TransferAccount", "TransferSum", "TransferDate", "TransferReference",
                                    "Remarks", "DocType", "PaymentInvoices"))
    table, _ = PAYMENTS[entity]
    incoming = entity == "IncomingPayments"
    category = "cCustomer" if incoming else "cSupplier"
    card = _required_text(payload, "CardCode")
    partner = store._require_master(db, company, "BusinessPartners", card)
    doc_type = "rCustomer" if incoming else "rSupplier"
    if partner["card_type"] != category or payload.get("DocType", doc_type) != doc_type:
        raise _invalid(f"This payment requires a {category} business partner.")
    date = iso(payload.get("DocDate", _modification_time()[0]), "DocDate")
    tax_date = iso(payload.get("TaxDate", date), "TaxDate")
    check_period(db, company, entity, date, tax=tax_date)
    currency, rate = currency_rate(db, company, payload, date)
    foreign = bool(currency and db.execute("SELECT 1 FROM finance_currencies WHERE company = ? AND code = ? AND NOT local",
                                           (company, currency)).fetchone())
    data = {"DocType": doc_type, "TaxDate": tax_date, "DocRate": _as_number(rate)}
    if currency:
        data["DocCurrency"] = currency
    cash, bank = 0, 0
    entries = []
    for prefix in ("Cash", "Transfer"):
        account_field, sum_field = f"{prefix}Account", f"{prefix}Sum"
        if (account_field in payload) != (sum_field in payload):
            raise _invalid(f"Specify {account_field} and {sum_field} together.")
        if sum_field in payload:
            account = _required_text(payload, account_field)
            value = _quantity(payload[sum_field])
            data.update({account_field: account, sum_field: _as_number(value)})
            if foreign:
                data[sum_field + "FC"] = _as_number(share(value, _UNITS, rate))
            if prefix == "Cash":
                cash = value
            else:
                bank = value
                data["TransferDate"] = iso(payload.get("TransferDate", date), "TransferDate")
            entries.append((account, value))
    if not entries:
        raise _invalid("Specify a positive cash or bank transfer amount.")
    for field in ("Remarks", "TransferReference"):
        if field in payload:
            data[field] = _required_text(payload, field)
    if any(field in payload for field in ("TransferDate", "TransferReference")) and not bank:
        raise _invalid("Transfer details require a bank transfer amount.")
    posted = cash + bank
    lines = payload.get("PaymentInvoices", [])
    if not isinstance(lines, list):
        raise _invalid("PaymentInvoices must be an array.")
    applications, seen = [], set()
    applied = local_applied = 0
    data["PaymentInvoices"] = []
    for number, row in enumerate(lines):
        document_entity, document, effect, label, amount, local = _application(db, company, category, card, currency, date, row)
        if (document_entity, document) in seen:
            raise _invalid("A document can only be applied once in a payment.")
        seen.add((document_entity, document))
        applied += effect * amount
        local_applied += effect * local
        applications.append((document_entity, document, str(amount), str(local)))
        data["PaymentInvoices"].append({"LineNum": number, "DocEntry": document, "InvoiceType": label,
                                        "SumApplied": _as_number(local), "AppliedLC": _as_number(local),
                                        "AppliedFC": _as_number(amount) if foreign else 0})
    payment_rate_application = converted(applied, rate)
    if not 0 <= payment_rate_application <= posted:
        raise _invalid("The net invoice application must be between zero and the payment amount.")
    local_on_account = posted - payment_rate_application
    on_account = share(local_on_account, _UNITS, rate)
    local_paid = sum(amount for _, amount in entries)
    accounts = _accounts(db, company)
    control = accounts["ar-clearing" if incoming else "ap-clearing"]
    if any(account == control for account, _ in entries):
        raise _invalid("Payment accounts must be different from the business partner control account.")
    entries.extend(((control, -local_applied - local_on_account),
                    (accounts["exchange-difference"], local_applied + local_on_account - local_paid)))
    entries = [(account, value if incoming else -value) for account, value in entries]
    data.update(_Entries=entries, _OnAccount=on_account, _LocalOnAccount=local_on_account,
                DocTotal=_as_number(local_paid), NoDocSum=_as_number(local_on_account),
                OpenBalance=_as_number(local_on_account))
    if foreign:
        data.update(DocTotalFC=_as_number(share(local_paid, _UNITS, rate)), NoDocSumFC=_as_number(on_account))
    entry = store._next_entry(db, company, table)
    db.execute(f"INSERT INTO {table} (company, entry, card_code, doc_date, data) VALUES (?, ?, ?, ?, ?)",
               (company, entry, card, date, json.dumps(data)))
    db.executemany("INSERT INTO finance_payment_applications VALUES (?, ?, ?, ?, ?, ?, ?)",
                   ((company, entity, entry, *application) for application in applications))
    posting = Posting(entity, entry, 0, date)
    _add_journal(store, db, company, posting, entries)
    _set_journal_partner(db, company, posting, card, incoming)
    return entry


def cancel_payment(store, db, company, entity, row, action):
    if row["cancellation_date"]:
        raise _invalid("This payment is already cancelled.")
    if reconciled(db, company, entity, row["entry"]):
        raise _invalid("Cancel the active internal reconciliation before cancelling the payment.")
    date = _modification_time()[0] if action == "CancelbyCurrentSystemDate" else row["doc_date"]
    if date < row["doc_date"]:
        raise _invalid("The cancellation date precedes the payment.")
    if later_reconciliations(db, company, entity, row["entry"], date):
        raise _invalid("The payment cancellation date precedes its internal reconciliation history.")
    check_period(db, company, entity, date)
    cancellation_type = entity + "Cancellation"
    posting = Posting(cancellation_type, row["entry"], 0, date)
    _add_journal(store, db, company, posting, ((account, -value) for account, value in json.loads(row["data"])["_Entries"]))
    _set_journal_partner(db, company, posting, row["card_code"], entity == "IncomingPayments")
    journal = db.execute("SELECT entry FROM journal_entries WHERE company = ? AND entity = ? AND document = ?",
                         (company, cancellation_type, row["entry"])).fetchone()
    table, _ = PAYMENTS[entity]
    db.execute(f"UPDATE {table} SET cancellation_date = ?, cancellation_entry = ? WHERE company = ? AND entry = ?",
               (date, journal["entry"] if journal else None, company, row["entry"]))


def represent_payment(db, company, entity, row):
    saved = json.loads(row["data"])
    data = {key: value for key, value in saved.items() if not key.startswith("_")}
    journal = db.execute("SELECT entry FROM journal_entries WHERE company = ? AND entity = ? AND document = ?",
                         (company, entity, row["entry"])).fetchone()
    data.update(DocEntry=row["entry"], DocNum=row["entry"], CardCode=row["card_code"], DocDate=row["doc_date"],
                Cancelled="tYES" if row["cancellation_date"] else "tNO", TransNum=journal["entry"] if journal else None,
                CancellationDate=row["cancellation_date"], CancellationTransNum=row["cancellation_entry"])
    applied = reconciled(db, company, entity, row["entry"])
    data["OpenBalance"] = 0 if row["cancellation_date"] else _as_number(saved["_LocalOnAccount"] - applied)
    return data


def aging(db, company, payload):
    from .trade import TABLES

    _fields(payload, ("AsOfDate", "CardType"), ("CardCode",))
    as_of = iso(payload["AsOfDate"], "AsOfDate")
    category = payload["CardType"]
    if category not in ("cCustomer", "cSupplier"):
        raise _invalid("CardType must be cCustomer or cSupplier.")
    chosen = _required_text(payload, "CardCode") if "CardCode" in payload else None
    items, buckets = [], defaultdict(int)

    def append(entity, entry, card, posted, due, currency, balance, local):
        if not balance:
            return
        days = (date.fromisoformat(as_of) - date.fromisoformat(due)).days
        bucket = "Future" if days < 0 else "0-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "91+"
        items.append({"Entity": entity, "DocEntry": entry, "CardCode": card, "DocDate": posted, "DueDate": due,
                      "Currency": currency, "OpenAmount": _as_number(balance), "OpenAmountLC": _as_number(local),
                      "DaysPastDue": days, "Bucket": bucket})
        buckets[bucket] += local

    for entity, (side, sign, _) in FINANCIAL_DOCUMENTS.items():
        if category != side:
            continue
        records = db.execute(f"""SELECT t.*, h.card_code, h.doc_date FROM finance_document_terms t JOIN {TABLES[entity]} h
                                ON h.company = t.company AND h.entry = t.document WHERE t.company = ? AND t.entity = ?
                                AND h.doc_date <= ? AND h.reversed_entry IS NULL
                                AND (t.cancellation_date IS NULL OR t.cancellation_date > ?) AND (? IS NULL OR h.card_code = ?)""",
                             (company, entity, as_of, as_of, chosen, chosen)).fetchall()
        for row in records:
            paid, paid_local = _paid(db, company, entity, row["document"], as_of=as_of)
            append(entity, row["document"], row["card_code"], row["doc_date"], row["due_date"], row["currency"],
                   sign * (int(row["net"]) + int(row["tax"]) - paid),
                   sign * (int(row["local_net"]) + int(row["local_tax"]) - paid_local))
    payment_entity = "IncomingPayments" if category == "cCustomer" else "VendorPayments"
    table, _ = PAYMENTS[payment_entity]
    for row in db.execute(f"""SELECT * FROM {table} WHERE company = ? AND doc_date <= ?
                             AND (cancellation_date IS NULL OR cancellation_date > ?) AND (? IS NULL OR card_code = ?)""",
                          (company, as_of, as_of, chosen, chosen)):
        data = json.loads(row["data"])
        applied = reconciled(db, company, payment_entity, row["entry"], as_of)
        append(payment_entity, row["entry"], row["card_code"], row["doc_date"], row["doc_date"], data.get("DocCurrency"),
               applied - data["_OnAccount"], applied - data["_LocalOnAccount"])
    return {"AsOfDate": as_of, "CardType": category, "OpenAmountLC": _as_number(sum(buckets.values())),
            "Buckets": {key: _as_number(buckets[key]) for key in ("Future", "0-30", "31-60", "61-90", "91+")},
            "Items": sorted(items, key=lambda row: (row["CardCode"], row["DueDate"], row["Entity"], row["DocEntry"]))}


def migrate_terms(db):
    """Backfill existing commercial open items without rewriting posted journals."""
    from .trade import TABLES

    for entity in FINANCIAL_DOCUMENTS:
        table = TABLES[entity]
        records = db.execute(f"""SELECT h.company, h.entry, h.doc_date, h.cancelled, h.update_date, l.quantity, p.price
               FROM {table} h LEFT JOIN {table}_lines l ON h.company = l.company AND h.entry = l.entry
               LEFT JOIN document_unit_prices p ON p.company = h.company AND p.entity = ? AND p.document = h.entry AND p.line_number = l.line_num
               WHERE NOT EXISTS (SELECT 1 FROM finance_document_terms t WHERE t.company = h.company AND t.entity = ? AND t.document = h.entry)
               ORDER BY h.company, h.entry""", (entity, entity)).fetchall()
        totals, dates = defaultdict(int), {}
        for row in records:
            key = row["company"], row["entry"]
            totals[key] += (receipt_value(row["price"], row["quantity"]) or 0) if row["quantity"] else 0
            dates[key] = row["doc_date"], (row["update_date"] or row["doc_date"]) if row["cancelled"] else None
        db.executemany("INSERT INTO finance_document_terms VALUES (?, ?, ?, ?, ?, NULL, ?, ?, '0', ?, '0', ?)",
                       ((company, entity, entry, dates[company, entry][0], dates[company, entry][0], _UNITS,
                         str(amount), str(amount), dates[company, entry][1]) for (company, entry), amount in totals.items() if amount))
