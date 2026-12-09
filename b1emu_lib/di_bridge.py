"""Read-only DI-style access to a local Service Layer and optional reporting snapshot."""

import http.client
import ipaddress
import json
import os
import sqlite3
import ssl
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlsplit

# SAP BoObjectTypes values for the supported business objects.
_OBJECTS = {
    2: ("BusinessPartners", "CardCode"), 4: ("Items", "ItemCode"),
    13: ("Invoices", "DocEntry"), 14: ("CreditNotes", "DocEntry"),
    15: ("DeliveryNotes", "DocEntry"), 16: ("Returns", "DocEntry"), 17: ("Orders", "DocEntry"),
    18: ("PurchaseInvoices", "DocEntry"), 19: ("PurchaseCreditNotes", "DocEntry"),
    20: ("PurchaseDeliveryNotes", "DocEntry"), 21: ("PurchaseReturns", "DocEntry"),
    22: ("PurchaseOrders", "DocEntry"), 30: ("JournalEntries", "JdtNum"),
    59: ("InventoryGenEntries", "DocEntry"), 60: ("InventoryGenExits", "DocEntry"),
    64: ("Warehouses", "WarehouseCode"), 67: ("StockTransfers", "DocEntry"),
    162: ("MaterialRevaluation", "DocEntry"), 202: ("ProductionOrders", "AbsoluteEntry"),
    234000031: ("ReturnRequest", "DocEntry"),
}
_TEXT_KEYS = {"CardCode", "WarehouseCode", "ItemCode"}
_MAX_RESPONSE = 16 * 1024 * 1024


class DiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _endpoint(url):
    root = urlsplit(url)
    address = root.hostname
    local = address == "localhost" or (address is not None and _is_loopback(address))
    if (root.scheme != "https" or not local or root.username or root.password or root.query or root.fragment
            or not root.path.endswith(("/b1s/v1/", "/b1s/v2/"))):
        raise ValueError("Use a loopback HTTPS Service Layer root ending in /b1s/v1/ or /b1s/v2/.")
    return root


def _is_loopback(address):
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _snapshot_config():
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        settings = Path(local_app) / "B1Emu" / "di-bridge.json"
        if settings.is_file():
            profile = json.loads(settings.read_text(encoding="utf-8"))
            if not isinstance(profile, dict):
                raise DiError(-1, "The operator's DI bridge configuration must be a JSON object.")
            return profile.get("report"), profile.get("company")
    return os.environ.get("B1EMU_DI_REPORT"), os.environ.get("B1EMU_DI_REPORT_COMPANY")


class Company:
    """Document reads use the authenticated Service Layer for the selected company."""

    _public_methods_ = ["Connect", "Disconnect", "GetLastErrorCode", "GetLastErrorDescription", "GetLastError",
                        "GetBusinessObject"]
    _public_attrs_ = ["CompanyDB", "UserName", "Password", "Server", "SLDServer", "DbServerType",
                      "UseTrusted", "ServiceLayerUrl", "CertificateFile", "Connected"]
    _readonly_attrs_ = ["Connected"]

    def __init__(self, *, wrap=None):
        self.CompanyDB = self.UserName = self.Password = ""
        self.Server = self.SLDServer = ""
        self.DbServerType = 0
        self.UseTrusted = False
        self.ServiceLayerUrl = os.getenv("B1EMU_DI_URL", "https://127.0.0.1:50000/b1s/v2/")
        self.CertificateFile = os.getenv("B1EMU_DI_CA", "")
        self.Connected = False
        self._token = None
        self._wrap = wrap or (lambda obj: obj)
        self._error = (0, "")
        self._generation = 0

    def _request(self, path, payload=None):
        connection = http.client.HTTPSConnection(self._root.hostname, self._root.port or 443,
                                                 timeout=15, context=self._tls)
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        if self._token:
            headers["Cookie"] = f"B1SESSION={self._token}"
        with closing(connection):
            connection.request("POST" if payload is not None else "GET", self._root.path + path, body, headers)
            response = connection.getresponse()
            raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raise DiError(-1, "The response exceeded the bridge size limit.")
            cookies = SimpleCookie()
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    cookies.load(value)
            data = json.loads(raw) if raw else {}
            if not 200 <= response.status < 300:
                if response.status == 401 and path != "Login":
                    self._generation += 1
                    self.Connected = False
                    self._token = None
                code = -2028 if response.status == 404 else -response.status
                raise DiError(code, "Service Layer rejected the operation.")
            return data, cookies

    def _operation(self, operation, failure=None):
        try:
            result = operation()
        except DiError as error:
            self._error = (error.code, str(error))
        except (ValueError, TypeError, OSError, http.client.HTTPException):
            self._error = (-1, "Check the bridge settings, key, TLS certificate, or emulator connection.")
        else:
            self._error = (0, "")
            return result
        return self._error[0] if failure is None else failure

    def Connect(self):
        def connect():
            if self.Connected:
                raise DiError(-1, "Disconnect before starting another company session.")
            self._root = _endpoint(self.ServiceLayerUrl)
            self._tls = ssl.create_default_context(cafile=self.CertificateFile or None)
            self._tls.minimum_version = ssl.TLSVersion.TLSv1_2
            _, cookies = self._request("Login", {"CompanyDB": self.CompanyDB, "UserName": self.UserName,
                                                  "Password": self.Password})
            if "B1SESSION" not in cookies:
                raise DiError(-1, "The emulator returned no company session.")
            self._token = cookies["B1SESSION"].value
            self._report_company = self.CompanyDB
            self.Connected = True
            self._generation += 1
            return 0
        return self._operation(connect)

    def Disconnect(self):
        def logout():
            try:
                if self.Connected:
                    self._request("Logout", {})
            finally:
                self.Connected = False
                self._token = None
                self._generation += 1
            return 0
        return self._operation(logout)

    def GetLastErrorCode(self):
        return self._error[0]

    def GetLastErrorDescription(self):
        return self._error[1]

    def GetLastError(self):
        return self._error

    def _require_connection(self, generation=None):
        if not self.Connected or (generation is not None and generation != self._generation):
            raise DiError(-1004, "The company session is disconnected.")

    def GetBusinessObject(self, kind):
        def create():
            self._require_connection()
            if kind == 300:
                return self._wrap(Recordset(self))
            if kind not in _OBJECTS:
                raise DiError(-1, "This business object is outside the bridge's read subset.")
            return self._wrap(BusinessObject(self, *_OBJECTS[kind]))
        return self._operation(create, False)


class BusinessObject:
    _public_methods_ = ["GetByKey"]
    _public_attrs_ = ["Lines", "DocEntry", "DocNum", "CardCode", "CardName", "ItemCode", "ItemName",
                      "WarehouseCode", "WarehouseName", "DocDate", "DocumentStatus", "Cancelled", "CancelStatus",
                      "Comments", "AbsoluteEntry", "DocumentEntry", "DocumentNumber", "JdtNum", "ItemNo", "Quantity"]
    _readonly_attrs_ = _public_attrs_

    def __init__(self, company, entity, key):
        self._company = company
        self._generation = company._generation
        self._entity = entity
        self._key = key
        self.Lines = company._wrap(DocumentLines(self))
        self._data = {}

    def __getattr__(self, name):
        if name in self._public_attrs_:
            return self._data.get(name)
        raise AttributeError(name)

    def GetByKey(self, key):
        def read():
            self._company._require_connection(self._generation)
            if self._key in _TEXT_KEYS and isinstance(key, str) and key:
                literal = "'" + quote(key.replace("'", "''"), safe="") + "'"
            elif self._key not in _TEXT_KEYS and type(key) is int and 0 < key < 2**31:
                literal = str(key)
            else:
                raise DiError(-1, "This business object requires a valid primary key.")
            self._data = self._company._request(f"{self._entity}({literal})")[0]
            return True
        return self._company._operation(read, False)


class DocumentLines:
    _public_methods_ = ["SetCurrentLine"]
    _public_attrs_ = ["Count", "LineNum", "ItemCode", "WarehouseCode", "Quantity", "InventoryQuantity",
                      "Price", "UnitPrice", "BaseType", "BaseEntry", "BaseLine", "LineStatus", "UoMCode",
                      "WithoutInventoryMovement", "GrossProfit", "GrossBuyPrice", "GrossBase"]
    _readonly_attrs_ = _public_attrs_

    def __init__(self, owner):
        self._owner = owner
        self._last_data = None
        self._index = 0

    def _rows(self):
        data = self._owner._data
        if self._last_data is not data:
            self._last_data = data
            self._index = 0
        for name in ("DocumentLines", "StockTransferLines", "ProductionOrderLines", "InventoryCountingLines",
                     "InventoryPostingLines", "MaterialRevaluationLines", "JournalEntryLines"):
            if name in data:
                return data[name]
        return ()

    @property
    def Count(self):
        return len(self._rows())

    def SetCurrentLine(self, index):
        if type(index) is not int or not 0 <= index < self.Count:
            raise ValueError("The document line index is out of range.")
        self._index = index

    def __getattr__(self, name):
        if name in self._public_attrs_:
            rows = self._rows()
            return rows[self._index].get(name) if rows else None
        raise AttributeError(name)


_SQL_FUNCTIONS = {"abs", "avg", "cast", "coalesce", "count", "date", "datetime", "ifnull", "length", "lower",
                  "max", "min", "nullif", "round", "strftime", "substr", "sum", "total", "trim", "upper"}


def _select(path, statement):
    if not isinstance(statement, str) or len(statement) > 65536:
        raise DiError(-1, "Supply a single reporting SELECT.")
    with closing(sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND sql IS NOT NULL")
                  if not row[0].lower().startswith("sqlite_")}

        def authorize(operation, name, second, database, source):
            if operation == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if operation == sqlite3.SQLITE_READ and database == "main" and not source and name in tables:
                return sqlite3.SQLITE_OK
            if operation == sqlite3.SQLITE_FUNCTION and second in _SQL_FUNCTIONS:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        db.set_authorizer(authorize)
        deadline = monotonic() + 5
        db.set_progress_handler(lambda: monotonic() > deadline, 1000)
        try:
            cursor = db.execute(statement)
            fields = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(10_001)
        except sqlite3.Error:
            raise DiError(-1, "The read-only reporting query could not be executed.") from None
        if len(rows) > 10_000:
            raise DiError(-1, "Limit the reporting query to at most 10000 records.")
        return fields, rows


class Recordset:
    _public_methods_ = ["DoQuery", "MoveFirst", "MoveNext", "MovePrevious", "MoveLast"]
    _public_attrs_ = ["Fields", "RecordCount", "EoF", "BoF"]
    _readonly_attrs_ = _public_attrs_

    def __init__(self, company):
        self._company = company
        self._generation = company._generation
        self._columns, self._rows = [], []
        self._index = 0
        self.Fields = company._wrap(RecordsetFields(self))

    def DoQuery(self, query):
        def read():
            self._company._require_connection(self._generation)
            path, company = _snapshot_config()
            if not isinstance(path, str) or not path or company != self._company._report_company:
                raise DiError(-1, "Configure the operator's reporting snapshot for this company.")
            self._columns, self._rows = _select(path, query)
            self._index = 0
            return True
        self._columns, self._rows = [], []
        self._index = 0
        if not self._company._operation(read, False):
            raise DiError(*self._company.GetLastError())

    @property
    def RecordCount(self):
        return len(self._rows)

    @property
    def EoF(self):
        return self._index >= self.RecordCount

    @property
    def BoF(self):
        return not self.RecordCount or self._index < 0

    def MoveFirst(self):
        self._index = 0

    def MoveNext(self):
        self._index = min(self.RecordCount, self._index + 1)

    def MovePrevious(self):
        self._index = max(-1, self._index - 1)

    def MoveLast(self):
        self._index = max(0, self.RecordCount - 1)


class RecordsetFields:
    _public_methods_ = ["Item"]
    _public_attrs_ = ["Count"]
    _readonly_attrs_ = _public_attrs_

    def __init__(self, owner):
        self._owner = owner

    @property
    def Count(self):
        return len(self._owner._columns)

    def Item(self, key):
        columns = self._owner._columns
        index = columns.index(key) if isinstance(key, str) else key
        if type(index) is not int or not 0 <= index < self.Count:
            raise ValueError("The field index is out of range.")
        return self._owner._company._wrap(RecordsetField(self._owner, index))


class RecordsetField:
    _public_methods_ = []
    _public_attrs_ = ["Name", "Value"]
    _readonly_attrs_ = _public_attrs_

    def __init__(self, owner, index):
        self._owner = owner
        self._index = index

    @property
    def Name(self):
        return self._owner._columns[self._index]

    @property
    def Value(self):
        if self._owner.EoF or self._owner.BoF:
            raise ValueError("The recordset has no current row.")
        return self._owner._rows[self._owner._index][self._index]
