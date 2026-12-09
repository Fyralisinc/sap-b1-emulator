"""Company-specific trade document UDFs and weighbridge validation."""

import json
import re

from .state import _as_number, _date, _invalid, _quantity, _validate_unicode

SCHEMA = """
CREATE TABLE IF NOT EXISTS document_extension_profiles (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    profile TEXT NOT NULL,
    PRIMARY KEY (company, entity)
);
CREATE TABLE IF NOT EXISTS document_extension_values (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (company, entity, document)
);
"""

_FIELD = re.compile(r"U_[A-Za-z][A-Za-z0-9_]{0,31}\Z")
_KINDS = {"text", "quantity", "date"}
_SCOPES = ("header", "line")


def configure(db, company, entity, profile):
    from .trade import TABLES

    if not isinstance(entity, str) or entity not in TABLES:
        raise _invalid("Choose a supported purchasing or sales document entity.")
    if not isinstance(profile, dict) or set(profile) - {"header", "line", "weighbridge"}:
        raise _invalid("A document extension profile accepts header, line, and weighbridge objects.")
    for scope in _SCOPES:
        fields = profile.get(scope, {})
        if not isinstance(fields, dict) or any(not isinstance(name, str) or not _FIELD.fullmatch(name)
                                               or not isinstance(kind, str) or kind not in _KINDS
                                               for name, kind in fields.items()):
            raise _invalid("Declare U_ field names with text, quantity, or date types.")
    weighbridge = profile.get("weighbridge")
    if weighbridge is not None:
        keys = {"scope", "ticket", "gross", "tare", "net", "unit"}
        if not isinstance(weighbridge, dict) or keys != set(weighbridge):
            raise _invalid("A weighbridge requires scope, ticket, gross, tare, net, and unit.")
        scope = weighbridge["scope"]
        if scope not in _SCOPES or weighbridge["unit"] not in ("kg", "t", "lb"):
            raise _invalid("Choose header or line scope and kg, t, or lb as the weighbridge unit.")
        fields = profile.get(scope, {})
        names = [weighbridge[name] for name in ("ticket", "gross", "tare", "net")]
        if (any(not isinstance(name, str) for name in names) or len(set(names)) != len(names)
                or [fields.get(name) for name in names] != ["text", "quantity", "quantity", "quantity"]):
            raise _invalid("Map the weighbridge to a text ticket and three distinct quantity fields.")
    encoded = json.dumps(profile, sort_keys=True)
    previous = db.execute("SELECT profile FROM document_extension_profiles WHERE company = ? AND entity = ?",
                          (company, entity)).fetchone()
    if previous and previous["profile"] != encoded and db.execute(
        "SELECT 1 FROM document_extension_values WHERE company = ? AND entity = ? LIMIT 1", (company, entity),
    ).fetchone():
        raise _invalid("This extension profile already has documents. Use a separate company for another profile.")
    db.execute("""INSERT INTO document_extension_profiles VALUES (?, ?, ?)
                  ON CONFLICT (company, entity) DO UPDATE SET profile = excluded.profile""", (company, entity, encoded))


def _extract(record, fields, weighbridge):
    original = dict(record)
    extended = {}
    for name, kind in fields.items():
        if name not in original:
            continue
        value = original.pop(name)
        if kind == "quantity":
            value = _quantity(value, allow_zero=True)
        elif kind == "date":
            value = _date({"DocDate": value}, "")
        else:
            if not isinstance(value, str) or not value.strip() or len(value) > 254:
                raise _invalid(f"{name} requires non-empty text of at most 254 characters.")
            _validate_unicode(value, name)
        extended[name] = value
    if weighbridge:
        ticket, gross, tare, net = [weighbridge[name] for name in ("ticket", "gross", "tare", "net")]
        if any(name in extended for name in (ticket, gross, tare, net)):
            if any(name not in extended for name in (ticket, gross, tare)):
                raise _invalid("A weighbridge reading requires ticket, gross weight, and tare weight.")
            difference = extended[gross] - extended[tare]
            if difference < 0 or extended.get(net, difference) != difference:
                raise _invalid("Weighbridge net weight must equal gross less tare.")
            extended[net] = difference
    return original, {name: _as_number(value) if fields[name] == "quantity" else value for name, value in extended.items()}


def extract(db, company, entity, payload):
    if not isinstance(payload, dict):
        return payload, {}
    profile = read_profile(db, company, entity)
    if not profile:
        return payload, {}
    weighbridge = profile.get("weighbridge") or {}
    clean, header = _extract(payload, profile.get("header", {}),
                             weighbridge if weighbridge.get("scope") == "header" else None)
    line_values = {}
    if isinstance(clean.get("DocumentLines"), list):
        lines = []
        for index, line in enumerate(clean["DocumentLines"]):
            if isinstance(line, dict):
                line, values = _extract(line, profile.get("line", {}),
                                        weighbridge if weighbridge.get("scope") == "line" else None)
                if values:
                    line_values[str(index)] = values
            lines.append(line)
        clean["DocumentLines"] = lines
    values = {"header": header, "line": line_values} if header or line_values else {}
    return clean, values


def read_profile(db, company, entity):
    row = db.execute("SELECT profile FROM document_extension_profiles WHERE company = ? AND entity = ?",
                     (company, entity)).fetchone()
    return json.loads(row["profile"]) if row is not None else {}


def save(db, company, entity, document, values):
    if values:
        db.execute("INSERT INTO document_extension_values VALUES (?, ?, ?, ?)",
                   (company, entity, document, json.dumps(values, ensure_ascii=False)))


def represent(db, company, entity, row, result):
    entry = row["reversed_entry"] if row["reversed_entry"] is not None else row["entry"]
    stored = db.execute("SELECT payload FROM document_extension_values WHERE company = ? AND entity = ? AND document = ?",
                        (company, entity, entry)).fetchone()
    if stored is not None:
        values = json.loads(stored["payload"])
        result.update(values["header"])
        for line in result["DocumentLines"]:
            line.update(values["line"].get(str(line["LineNum"]), {}))
    return result
