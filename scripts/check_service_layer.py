#!/usr/bin/env python3
"""Check an approved Service Layer endpoint without changing business records."""

import argparse
import getpass
import json
import os
import posixpath
import re
import ssl
import sys
import xml.etree.ElementTree as ET
from decimal import Decimal, DecimalException
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

CHECK_NAMES = (
    "missing_session", "login", "discovery_and_metadata", "filtered_paging",
    "purchase_receipt", "logout", "logged_out_session",
)
METADATA_FIELDS = {
    "PurchaseOrders": {
        "fields": ("DocEntry", "UpdateDate", "UpdateTime", "DocumentLines"),
        "line_fields": ("LineNum", "ItemCode", "WarehouseCode", "Quantity", "RemainingOpenQuantity"),
    },
    "PurchaseDeliveryNotes": {
        "fields": ("DocEntry", "UpdateDate", "UpdateTime", "DocumentLines"),
        "line_fields": ("LineNum", "ItemCode", "WarehouseCode", "Quantity", "BaseType", "BaseEntry", "BaseLine"),
    },
    "Items": {
        "fields": ("ItemCode", "ItemWarehouseInfoCollection"),
        "line_fields": ("WarehouseCode", "InStock"),
    },
}


class ProbeError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ProbeError(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base, cafile, timeout):
        self.root = base.rstrip("/") + "/"
        self.address = urlsplit(self.root)
        allowed_paths = ("/b1s/v1/", "/b1s/v2/")
        require(
            self.address.scheme == "https" and self.address.hostname
            and self.address.username is None and not self.address.query
            and not self.address.fragment and self.address.path.endswith(allowed_paths)
            and unquote(self.address.path) == self.address.path
            and posixpath.normpath(self.address.path) + "/" == self.address.path,
            "Supply an HTTPS Service Layer root ending in /b1s/v1/ or /b1s/v2/.",
        )
        self.legacy = self.address.path.endswith("/b1s/v1/")
        self.timeout = timeout
        self.cookies = CookieJar()
        self.opener = build_opener(
            ProxyHandler({}), NoRedirect(), HTTPCookieProcessor(self.cookies),
            HTTPSHandler(context=ssl.create_default_context(cafile=cafile)),
        )

    def url_for(self, path, relative_to=None):
        url = urljoin(relative_to or self.root, path)
        target = urlsplit(url)
        # Scope continuation links so sessions stay inside the configured service.
        decoded_path = posixpath.normpath(unquote(target.path))
        require(
            (target.scheme, target.hostname, target.port or 443)
            == (self.address.scheme, self.address.hostname, self.address.port or 443)
            and target.username is None and not target.fragment
            and (decoded_path + "/").startswith(self.address.path),
            "Service returned a URL outside the configured endpoint.",
        )
        return url

    def request(self, path, expected=200, *, method="GET", payload=None, headers=None):
        request_headers = {"Accept": "application/json", **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(self.url_for(path), body, request_headers, method=method)
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except HTTPError as error:
            response = error
        except (OSError, URLError) as error:
            raise ProbeError(f"Connection or TLS failure ({type(error).__name__}).") from None
        with response:
            require(response.status == expected, f"Expected HTTP {expected}, received {response.status}.")
            limit = 32 * 1024 * 1024
            data = response.read(limit + 1)
            require(len(data) <= limit, "Response exceeds the 32 MiB probe limit.")
        return data

    def json(self, path, expected=200, **options):
        value = json.loads(self.request(path, expected, **options), parse_float=Decimal)
        require(isinstance(value, dict), "Expected a JSON object.")
        return value


def metadata_checks(client):
    document = client.json("")
    names = {entry["name"] for entry in document["value"]}
    root = ET.fromstring(client.request("$metadata", headers={"Accept": "application/xml"}))
    expected_namespace = (
        "http://schemas.microsoft.com/ado/2007/06/edmx" if client.legacy
        else "http://docs.oasis-open.org/odata/ns/edmx"
    )
    require(root.tag == f"{{{expected_namespace}}}Edmx", "Unexpected metadata namespace.")
    sets = {element.get("Name"): element.get("EntityType") for element in root.findall(".//{*}EntitySet")}
    required = METADATA_FIELDS.keys()
    require(required <= names and required <= sets.keys(), "Core sets are missing from discovery or metadata.")

    types = {}
    for schema in root.findall(".//{*}Schema"):
        for kind in ("EntityType", "ComplexType"):
            for node in schema.findall(f"{{*}}{kind}"):
                for namespace in (schema.get("Namespace"), schema.get("Alias")):
                    if namespace:
                        types[f"{namespace}.{node.get('Name')}"] = node

    def properties(reference):
        result = {}
        seen = set()
        while reference and reference not in seen:
            seen.add(reference)
            node = types[reference]
            for field in node.findall("{*}Property"):
                result.setdefault(field.get("Name"), field.get("Type"))
            reference = node.get("BaseType")
        return result

    shapes = {}
    for entity, sections in METADATA_FIELDS.items():
        fields = sections["fields"]
        found = properties(sets[entity])
        collection = fields[-1]
        expected = {"DocEntry", collection} if entity != "Items" else set(fields)
        require(all(found.get(field) for field in expected), f"Core fields are missing from {entity} metadata.")
        detail_fields = sections["line_fields"]
        collection_type = found[collection]
        require(collection_type.startswith("Collection(") and collection_type.endswith(")"),
                f"{entity} metadata does not declare a line collection.")
        details = properties(collection_type[11:-1])
        require(all(details.get(field) for field in detail_fields),
                f"Core line fields are missing from {entity} metadata.")
        shapes[entity] = {
            "fields": {field: found.get(field) for field in fields},
            "line_fields": {field: details[field] for field in detail_fields},
        }
    return shapes


def pagination_check(client):
    options = {"$filter": "DocEntry ge 1", "$orderby": "DocEntry asc", "$select": "DocEntry", "$top": 2}
    query = urlencode(options)
    first_url = client.url_for(f"PurchaseOrders?{query}")
    headers = {"Prefer": "odata.maxpagesize=1"}
    first = client.json(first_url, headers=headers)
    key = "odata.nextLink" if client.legacy else "@odata.nextLink"
    rows = first["value"]
    require(isinstance(rows, list) and len(rows) <= 1, "The requested page size of one was not applied.")
    if rows:
        require(isinstance(rows[0], dict) and rows[0].keys() == {"DocEntry"}
                and type(rows[0]["DocEntry"]) is int and rows[0]["DocEntry"] >= 1,
                "The first page did not return a projected purchase order key.")
    link = first.get(key)
    if not link:
        if rows:
            next_query = urlencode({**options, "$top": 1, "$skip": 1})
            later = client.json(f"PurchaseOrders?{next_query}", headers=headers)["value"]
            require(isinstance(later, list) and not later,
                    "A second purchase order was visible but the first page lacked a continuation.")
        return False
    require(len(rows) == 1 and isinstance(link, str), "Invalid first page or continuation link.")
    next_url = client.url_for(link, relative_to=first_url)
    require(next_url != first_url, "Continuation repeats the current request.")
    second = client.json(next_url, headers=headers)["value"]
    require(
        isinstance(second, list) and len(second) == 1
        and isinstance(second[0], dict) and second[0].keys() == {"DocEntry"}
        and type(second[0]["DocEntry"]) is int and rows[0]["DocEntry"] < second[0]["DocEntry"],
        "Continuation did not return the next distinct projected purchase order.",
    )
    return True


def line_at(document, number):
    matches = [row for row in document["DocumentLines"] if row["LineNum"] == number]
    require(len(matches) == 1, "There is no unique matching document line.")
    return matches[0]


def quantity(row, field):
    value = row[field]
    require(type(value) in (int, str, Decimal), "Received an invalid quantity.")
    number = Decimal(value)
    require(number.is_finite(), "Received a non-finite quantity.")
    return number


def fixture_check(client, fixture):
    order = client.json(f"PurchaseOrders({fixture['po_entry']})")
    receipt = client.json(f"PurchaseDeliveryNotes({fixture['receipt_entry']})")
    require(
        order["DocEntry"] == fixture["po_entry"] and receipt["DocEntry"] == fixture["receipt_entry"],
        "A keyed lookup returned a different document identity.",
    )
    ordered = line_at(order, fixture["po_line"])
    received = line_at(receipt, fixture["receipt_line"])
    require(
        [received[name] for name in ("BaseType", "BaseEntry", "BaseLine")]
        == [22, fixture["po_entry"], fixture["po_line"]],
        "Goods receipt does not point to the expected purchase order line.",
    )
    item, warehouse = ordered["ItemCode"], received["WarehouseCode"]
    require(received["ItemCode"] == item, "Purchase order and receipt have different items.")
    item_key = quote(item.replace("'", "''"), safe="'")
    info = client.json(f"Items('{item_key}')")
    require(info["ItemCode"] == item, "The keyed item lookup returned a different item.")
    balances = [row for row in info["ItemWarehouseInfoCollection"] if row["WarehouseCode"] == warehouse]
    require(len(balances) == 1, "There is no unique balance for the receipt warehouse.")
    for row, field, expected in (
        (ordered, "Quantity", "po_quantity"),
        (ordered, "RemainingOpenQuantity", "open_quantity"),
        (received, "Quantity", "receipt_quantity"),
        (balances[0], "InStock", "warehouse_stock"),
    ):
        require(quantity(row, field) == fixture[expected], f"Quantity did not match fixture field {expected}.")


def load_fixture(path):
    with open(path, encoding="utf-8") as handle:
        fixture = json.load(handle, parse_float=Decimal)
    require(isinstance(fixture, dict), "The fixture must be a JSON object.")
    for key, minimum in (("po_entry", 1), ("receipt_entry", 1), ("po_line", 0), ("receipt_line", 0)):
        value = fixture.get(key)
        require(type(value) is int and minimum <= value < 2**31, f"Invalid fixture field {key}.")
    for key in ("po_quantity", "open_quantity", "receipt_quantity", "warehouse_stock"):
        fixture[key] = quantity(fixture, key)
    require(0 < fixture["open_quantity"] < fixture["po_quantity"]
            and 0 < fixture["receipt_quantity"] < fixture["po_quantity"],
            "Use a partially received order line and a receipt for less than the original quantity.")
    return fixture


def error_check(client, headers=None):
    response = client.json("PurchaseOrders?$top=1", 401, headers=headers)
    error = response["error"]
    expected_type = int if client.legacy else str
    require(type(error["code"]) is expected_type and str(error["code"]) == "301",
            "Invalid-session code differs from the selected contract.")
    message = error["message"]
    require(
        isinstance(message, dict) and isinstance(message.get("value"), str)
        if client.legacy else isinstance(message, str),
        "Invalid-session message differs from the selected contract.",
    )


def run_probe(client, credentials, fixture):
    report = {"protocol": "v3" if client.legacy else "v4", "checks": {}}

    def check(name, probe):
        try:
            value = probe()
        except ProbeError as error:
            report["checks"][name] = {"result": "fail", "reason": str(error)}
            return False
        except (ValueError, KeyError, TypeError, AttributeError, OSError, DecimalException, ET.ParseError):
            report["checks"][name] = {"result": "fail", "reason": "Unexpected response shape or read failure."}
            return False
        report["checks"][name] = (
            {"result": "skip", "reason": "No continuation was returned. Verify that at least two orders are visible."}
            if value is False else {"result": "pass"}
        )
        return True

    def login():
        response = client.json("Login", method="POST", payload=credentials)
        require(any(cookie.name == "B1SESSION" for cookie in client.cookies), "Login did not issue B1SESSION.")
        version = response.get("Version")
        if isinstance(version, str) and version.isdecimal():
            report["service_version"] = version

    check("missing_session", lambda: error_check(client))
    if check("login", login):
        authenticated = Request(client.url_for("PurchaseOrders?$top=1"))
        client.cookies.add_cookie_header(authenticated)
        try:
            def discover():
                report["metadata"] = metadata_checks(client)

            check("discovery_and_metadata", discover)
            check("filtered_paging", lambda: pagination_check(client))
            if fixture is None:
                report["checks"]["purchase_receipt"] = {"result": "skip", "reason": "No fixture supplied."}
            else:
                check("purchase_receipt", lambda: fixture_check(client, fixture))
        finally:
            check("logout", lambda: client.request("Logout", 204, method="POST"))
        if authenticated.has_header("Cookie"):
            headers = {"Cookie": authenticated.get_header("Cookie")}
            check("logged_out_session", lambda: error_check(client, headers))
        else:
            report["checks"]["logged_out_session"] = {
                "result": "fail", "reason": "The login cookie did not apply to the business endpoint.",
            }
    return report


def read_report(path):
    with open(path, encoding="utf-8") as handle:
        report = json.load(handle)
    require(isinstance(report, dict) and report.get("protocol") in ("v3", "v4")
            and isinstance(report.get("checks"), dict), "Expected a Service Layer probe report.")
    return report


def check_result(report, name):
    if name not in report["checks"]:
        return "unreported"
    check = report["checks"][name]
    require(isinstance(check, dict) and check.get("result") in ("pass", "skip", "fail"),
            f"Invalid reported result for {name}.")
    return check["result"]


def metadata_type(report, entity, section, field):
    try:
        value = report["metadata"][entity][section][field]
    except KeyError:
        return "unreported"
    require(
        value is None or isinstance(value, str) and value != "unreported"
        and re.fullmatch(r"(?:\w+(?:\.\w+)*|Collection\(\w+(?:\.\w+)*\))", value),
        "A reported metadata field has an invalid type.",
    )
    return value


def compare_reports(emulator, reference):
    reports = {"emulator": emulator, "reference": reference}
    checks = {
        name: {label: check_result(report, name) for label, report in reports.items()}
        for name in CHECK_NAMES
    }
    protocols = {label: report["protocol"] for label, report in reports.items()}
    same_protocol = len(set(protocols.values())) == 1
    metadata_differences = {}
    metadata_unreported = {}
    if same_protocol:
        for entity, sections in METADATA_FIELDS.items():
            for section, fields in sections.items():
                for field in fields:
                    types = {
                        label: metadata_type(report, entity, section, field)
                        for label, report in reports.items()
                    }
                    name = f"{entity}.{section}.{field}"
                    if "unreported" in types.values():
                        metadata_unreported[name] = types
                    elif len(set(types.values())) != 1:
                        metadata_differences[name] = types

    results = {result for check in checks.values() for result in check.values()}
    outcome = "match"
    if not same_protocol or metadata_differences or "fail" in results:
        outcome = "different"
    elif metadata_unreported or results != {"pass"}:
        outcome = "incomplete"
    versions = {}
    for label, report in reports.items():
        version = report.get("service_version")
        versions[label] = version if isinstance(version, str) and version.isdecimal() else None
    return {
        "outcome": outcome, "protocols": protocols, "service_versions": versions,
        "checks": checks, "metadata_differences": metadata_differences,
        "metadata_unreported": metadata_unreported,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--url", help="Approved HTTPS endpoint to probe.")
    action.add_argument("--compare", nargs=2, metavar=("EMULATOR", "REFERENCE"),
                        help="Compare two saved probe reports of the same protocol.")
    parser.add_argument("--ca", help="Trust bundle for the endpoint. System trust is the default.")
    parser.add_argument("--fixture", help="JSON describing known purchase and stock records to read.")
    options = parser.parse_args()
    try:
        if options.compare:
            require(not options.ca and not options.fixture, "--ca and --fixture require --url.")
            report = compare_reports(*(read_report(path) for path in options.compare))
            print(json.dumps(report, indent=2, sort_keys=True))
            return {"match": 0, "different": 1, "incomplete": 3}[report["outcome"]]
        credentials = {
            "CompanyDB": os.environ["B1_PROBE_COMPANY"],
            "UserName": os.environ["B1_PROBE_USER"],
        }
        fixture = load_fixture(options.fixture) if options.fixture else None
        client = Client(options.url, options.ca, timeout=15)
        credentials["Password"] = os.getenv("B1_PROBE_PASSWORD") or getpass.getpass("SAP password: ")
        report = run_probe(client, credentials, fixture)
    except (ProbeError, ValueError, OSError, KeyError, TypeError, DecimalException, EOFError) as error:
        print(str(error) if isinstance(error, ProbeError) else
              "Invalid input. Check the probe configuration or report files.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(any(check["result"] == "fail" for check in report["checks"].values()))


if __name__ == "__main__":
    sys.exit(main())
