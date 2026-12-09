"""Company-scoped named queries backed by a fixed set of business reads."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from .query import _page_value, _parse_options
from .state import StateError, _fields, _invalid, _missing, _required_text


SCHEMA = """
CREATE TABLE IF NOT EXISTS named_queries (
    company TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    param_list TEXT,
    create_date TEXT NOT NULL,
    update_date TEXT NOT NULL,
    PRIMARY KEY (company, code)
);
"""

SERVICE_ENTITIES = ("SQLQueries",)
METADATA_TYPES = """
      <EntityType Name="SQLQuery">
        <Key><PropertyRef Name="SqlCode"/></Key>
        <Property Name="SqlCode" Type="Edm.String" Nullable="false"/>
        <Property Name="SqlName" Type="Edm.String" Nullable="false"/>
        <Property Name="SqlText" Type="Edm.String" Nullable="false"/>
        <Property Name="ParamList" Type="Edm.String"/>
        <Property Name="CreateDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="UpdateDate" Type="Edm.Date" Nullable="false"/>
      </EntityType>
      <ComplexType Name="SQLQueryResult" OpenType="true">
        <Property Name="SqlText" Type="Edm.String" Nullable="false"/>
      </ComplexType>
      <Function Name="List" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.SQLQuery" Nullable="false"/>
        <ReturnType Type="SAPB1.SQLQueryResult" Nullable="false"/>
      </Function>
      <Action Name="List" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.SQLQuery" Nullable="false"/>
        <Parameter Name="ParamList" Type="Edm.String"/>
        <ReturnType Type="SAPB1.SQLQueryResult" Nullable="false"/>
      </Action>
"""
METADATA_CONTAINER = """
        <EntitySet Name="SQLQueries" EntityType="SAPB1.SQLQuery"/>
"""


_IDENTIFIER = r'[A-Za-z][A-Za-z0-9_]*'
_SQL_TOKEN = re.compile(
    rf'"(?P<double>{_IDENTIFIER})"|\[(?P<bracket>{_IDENTIFIER})\]|'
    rf'`(?P<backtick>{_IDENTIFIER})`|(?P<word>{_IDENTIFIER})|'
    rf':(?P<param>{_IDENTIFIER})|(?P<operator>>=|,)'
)
_SPACE = re.compile(r"[ \t\r\n]+")
_KEYED_PATH = re.compile(r"SQLQueries\('((?:[^']|'')*)'\)(?:/(.*))?")


@dataclass(frozen=True)
class _Template:
    text: str
    entity: str
    columns: tuple[str, ...]
    parameter: str | None = None


_TEMPLATES = (
    _Template("SELECT DocEntry, DocNum, CardCode FROM OPOR WHERE DocEntry >= :minEntry ORDER BY DocEntry",
              "PurchaseOrders", ("DocEntry", "DocNum", "CardCode"), "minEntry"),
    _Template("SELECT ItemCode, ItemName FROM OITM ORDER BY ItemCode",
              "Items", ("ItemCode", "ItemName")),
)
_KEYWORDS = {"select", "from", "where", "order", "by"}


def _sql_tokens(text):
    """Tokenize only the vocabulary that appears in the published templates."""
    offset = 0
    tokens = []
    while offset < len(text):
        space = _SPACE.match(text, offset)
        if space:
            offset = space.end()
            continue
        token = _SQL_TOKEN.match(text, offset)
        if token is None:
            return None
        value = token[token.lastgroup].lower()
        if token.lastgroup == "param":
            value = ":" + value
        elif value in _KEYWORDS and token.lastgroup != "word":
            return None
        tokens.append(value)
        offset = token.end()
    return tuple(tokens)


_ALLOWLIST = {_sql_tokens(template.text): template for template in _TEMPLATES}


def _template(text):
    template = _ALLOWLIST.get(_sql_tokens(text))
    if template is None:
        raise _invalid("SqlText must match a published SQLQueries template.")
    return template


def _definition(row):
    return {
        "SqlCode": row["code"],
        "SqlName": row["name"],
        "SqlText": row["sql_text"],
        "ParamList": row["param_list"],
        "CreateDate": row["create_date"],
        "UpdateDate": row["update_date"],
    }


def _read_definition(db, company, code):
    row = db.execute(
        "SELECT * FROM named_queries WHERE company = ? AND code = ?", (company, code),
    ).fetchone()
    if row is None:
        raise _missing("SQLQueries", code)
    return _definition(row)


def _date_now():
    return datetime.now(timezone.utc).date().isoformat()


def _location(handler, code):
    key = quote(code.replace("'", "''"), safe="'")
    return f"{handler.root}SQLQueries('{key}')"


def _collection(handler, session, query):
    handler._require_method("GET", "POST")
    store = handler.server.store
    context = handler.metadata_url + "#SQLQueries"
    if handler.command == "GET":
        options = _parse_options(query, {"$skip"})
        with store._transaction() as db:
            rows = [_definition(row) for row in db.execute(
                "SELECT * FROM named_queries WHERE company = ? ORDER BY code", (session.company,),
            )]
        _send_page(handler, {"@odata.context": context}, rows, options, handler.root + "SQLQueries")
        return

    _no_query(query)
    data = handler._json_body()
    _fields(data, ("SqlCode", "SqlName", "SqlText"))
    code, name, text = (_required_text(data, field) for field in ("SqlCode", "SqlName", "SqlText"))
    template = _template(text)
    today = _date_now()
    with store._transaction(write=True) as db:
        cursor = db.execute(
            """INSERT INTO named_queries (company, code, name, sql_text, param_list, create_date, update_date)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (company, code) DO NOTHING""",
            (session.company, code, name, text, template.parameter, today, today),
        )
        if cursor.rowcount == 0:
            raise StateError(409, "DUPLICATE_KEY", f"SQLQueries key {code!r} already exists.")
        result = _read_definition(db, session.company, code)
    handler._send_json(201, {"@odata.context": context + "/$entity", **result},
                       headers=(("Location", _location(handler, code)),))


def _no_query(query):
    if query:
        raise _invalid("Query options are unsupported.")


def _keyed(handler, session, code, query):
    handler._require_method("GET", "PATCH", "DELETE")
    _no_query(query)
    store = handler.server.store
    method = handler.command
    data = handler._json_body() if method == "PATCH" else None
    if data is not None:
        _fields(data, (), ("SqlName", "SqlText"))

    with store._transaction(write=method != "GET") as db:
        existing = _read_definition(db, session.company, code)
        if method == "DELETE":
            db.execute("DELETE FROM named_queries WHERE company = ? AND code = ?", (session.company, code))
        elif method == "PATCH" and data:
            name = _required_text(data, "SqlName") if "SqlName" in data else existing["SqlName"]
            text = _required_text(data, "SqlText") if "SqlText" in data else existing["SqlText"]
            template = _template(text)
            db.execute(
                """UPDATE named_queries SET name = ?, sql_text = ?, param_list = ?, update_date = ?
                   WHERE company = ? AND code = ?""",
                (name, text, template.parameter, _date_now(), session.company, code),
            )
    if method == "GET":
        context = handler.metadata_url + "#SQLQueries/$entity"
        handler._send_json(200, {"@odata.context": context, **existing})
    else:
        handler._send(204)


def _list_options(handler, query, parameter):
    if handler.command == "POST":
        _no_query(query)
        body = handler._json_body(optional=True)
        _fields(body, ("ParamList",) if parameter else (), ("ParamList",))
        param_list = body.get("ParamList", "")
        if not isinstance(param_list, str):
            raise _invalid("ParamList must be a string.")
        options = _parse_options(param_list, {parameter} if parameter else set())
    else:
        allowed = {"$skip"}
        if parameter:
            allowed.add(parameter)
        options = _parse_options(query, allowed)
    if parameter:
        raw = options.get(parameter, "")
        if not re.fullmatch(r"-?[0-9]{1,10}", raw) or not -(2**31) <= int(raw) < 2**31:
            raise _invalid(f"{parameter} requires an Int32 value.")
    return options


def _send_page(handler, result, rows, options, location):
    skip = _page_value(options, "$skip", 0)
    preferred = handler._preferred_page_size()
    size = handler.server.page_size if preferred is None else preferred
    page = rows[skip:skip + size] if size else rows[skip:]
    result["value"] = page
    if skip + len(page) < len(rows):
        continuation = urlencode({**options, "$skip": skip + len(page)}, safe="$", quote_via=quote)
        result["@odata.nextLink"] = f"{location}?{continuation}"
    headers = () if preferred is None else (("Preference-Applied", f"odata.maxpagesize={preferred}"),)
    handler._send_json(200, result, headers=headers)


def _list(handler, session, code, query):
    handler._require_method("GET", "POST")
    store = handler.server.store
    with store._transaction() as db:
        definition = _read_definition(db, session.company, code)
    template = _template(definition["SqlText"])
    options = _list_options(handler, query, template.parameter)
    minimum = int(options[template.parameter]) if template.parameter else None
    rows = [
        {column: row[column] for column in template.columns}
        for row in store.list(session.company, template.entity)
        if minimum is None or row["DocEntry"] >= minimum
    ]
    _send_page(handler, {
        "@odata.context": handler.metadata_url + "#SAPB1.SQLQueryResult",
        "SqlText": definition["SqlText"],
    }, rows, options, _location(handler, code) + "/List")


def dispatch(handler, session, segment, query):
    """Handle the SQLQueries entity set and its List operation."""
    if segment != "SQLQueries" and not segment.startswith("SQLQueries("):
        return False
    if session.role != "writer" and not (session.role == "reader" and session.sql_execute):
        raise StateError(403, "FORBIDDEN", "This session cannot access SQLQueries.")
    path = _KEYED_PATH.fullmatch(segment)
    if path is not None and path[2] not in (None, "List"):
        return False
    list_operation = path is not None and path[2] == "List"
    if handler.command in ("POST", "PATCH", "DELETE") and not list_operation and session.role != "writer":
        raise StateError(403, "FORBIDDEN", "This session cannot manage SQLQueries.")

    if segment == "SQLQueries":
        _collection(handler, session, query)
    elif path is None:
        raise _invalid("SQLQueries keys must use OData single-quote syntax.")
    else:
        code = path[1].replace("''", "'")
        operation = _list if list_operation else _keyed
        operation(handler, session, code, query)
    return True
