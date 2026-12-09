import http.cookiejar
import ipaddress
import json
import selectors
import ssl
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path


CLI = Path(__file__).resolve().parents[1] / "b1emu"
PROFILE = "sl-v4-2405-poll"
CREDENTIALS = {
    "CompanyDB": "ACCEPTANCE",
    "UserName": "tester",
    "Password": "local-test-password",
}
ENTITY_SETS = (
    "BusinessPartners",
    "Warehouses",
    "Items",
    "BinLocations",
    "BatchNumberDetails",
    "SerialNumberDetails",
    "JournalEntries",
    "MaterialRevaluation",
    "PurchaseOrders",
    "PurchaseDeliveryNotes",
    "InventoryGenEntries",
    "InventoryGenExits",
    "StockTransfers",
    "PurchaseReturns",
    "InventoryCountings",
    "InventoryPostings",
    "Orders",
    "DeliveryNotes",
    "Invoices",
    "PurchaseInvoices",
    "PurchaseCreditNotes",
    "Returns",
    "ReturnRequest",
    "CreditNotes",
    "ProductionOrders",
    "ProductTrees",
    "UnitOfMeasurements",
    "UnitOfMeasurementGroups",
    "IncomingPayments",
    "VendorPayments",
    "LandedCosts",
    "LandedCostsCodes",
    "Currencies",
    "VatGroups",
    "PostingPeriods",
    "InternalReconciliations",
)


def metadata_type_hierarchy(entity_type, entity_types):
    while entity_type is not None:
        yield entity_type
        base = entity_type.get("BaseType")
        entity_type = entity_types[base.rsplit(".", 1)[-1]] if base else None


@contextmanager
def running_server(state_dir, *, page_size=20, profile=PROFILE, serve_args=()):
    command = [
        CLI, "serve", "--state-dir", state_dir, "--port", "0", "--profile", profile,
        "--page-size", str(page_size), *serve_args,
    ]
    with tempfile.TemporaryFile(mode="w+") as diagnostic:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=diagnostic, text=True,
        ) as server:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(server.stdout, selectors.EVENT_READ)
                    output = server.stdout.readline().strip() if selector.select(timeout=15) else ""
                if not output.startswith("https://"):
                    diagnostic.seek(0)
                    raise AssertionError(
                        f"Server did not print its HTTPS URL. {output}\n{diagnostic.read()}"
                    )
                hostname = urllib.parse.urlsplit(output).hostname
                if hostname != "localhost" and not ipaddress.ip_address(hostname).is_loopback:
                    raise AssertionError(f"Expected a loopback server URL, received {output}")
                yield output
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)


class ServiceClient:
    def __init__(self, url, state_dir, *, cafile=None):
        self.url = url
        self.cookies = http.cookiejar.CookieJar()
        tls = ssl.create_default_context(cafile=str(cafile or state_dir / "cert.pem"))
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=tls),
            urllib.request.HTTPCookieProcessor(self.cookies),
        )

    def request(self, path, *, method="GET", payload=None, cookie=None):
        headers = {}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        if cookie is not None:
            headers["Cookie"] = f"B1SESSION={cookie}"
        url = urllib.parse.urljoin(self.url, path)
        self.assert_local_origin(url)
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            if raw and response.headers.get_content_type() == "application/json":
                return response.status, json.loads(raw), response.headers
            return response.status, raw, response.headers

    def assert_local_origin(self, url):
        target = urllib.parse.urlsplit(url)
        server = urllib.parse.urlsplit(self.url)
        if (target.scheme, target.netloc) != (server.scheme, server.netloc):
            raise AssertionError(f"Unexpected response URL {url}")


class PhaseOneAcceptance(unittest.TestCase):
    def assert_response(self, client, expected_status, path, **kwargs):
        status, result, headers = client.request(path, **kwargs)
        self.assertEqual(status, expected_status, f"{path}: {result}")
        return result, headers

    def get(self, client, path):
        return self.assert_response(client, 200, path)[0]

    @staticmethod
    def entity_fields(row):
        return {name: value for name, value in row.items() if not name.startswith("@odata.")}

    def create(self, client, entity, payload):
        row, headers = self.assert_response(client, 201, entity, method="POST", payload=payload)
        location = headers.get("Location")
        self.assertTrue(location, entity)
        fields = self.entity_fields(row)
        self.assertEqual(self.entity_fields(self.get(client, location)), fields)
        return fields

    def login(self, client):
        login, _ = self.assert_response(client, 200, "Login", method="POST", payload=CREDENTIALS)
        self.assertTrue(login["SessionId"])
        self.assertTrue(login["Version"])
        self.assertGreater(login["SessionTimeout"], 0)
        sessions = [cookie.value for cookie in client.cookies if cookie.name == "B1SESSION"]
        self.assertEqual(sessions, [login["SessionId"]])
        return login["SessionId"]

    def assert_invalid_session(self, client, path, **kwargs):
        failure, _ = self.assert_response(client, 401, path, **kwargs)
        self.assertEqual(failure["error"]["code"], "301")
        self.assertIsInstance(failure["error"]["message"], str)

    def assert_purchase_state(self, client, po_entry, *, remaining, stock):
        order = self.get(client, f"PurchaseOrders({po_entry})")
        self.assertEqual(order["DocEntry"], po_entry)
        self.assertEqual(order["CardCode"], "V1")
        self.assertEqual(order["DocumentStatus"], "bost_Open")
        self.assertEqual(order["DocumentLines"], [{
            "LineNum": 0,
            "ItemCode": "I1",
            "WarehouseCode": "W1",
            "Quantity": 10,
            "RemainingOpenQuantity": remaining,
            "LineStatus": "bost_Open",
        }])
        item = self.get(client, "Items('I1')")
        self.assertEqual(
            item["ItemWarehouseInfoCollection"], [{"WarehouseCode": "W1", "InStock": stock, "Ordered": remaining}],
        )
        return order, item

    def test_purchase_receipt_persists_over_restart(self):
        with tempfile.TemporaryDirectory(prefix="b1emu-acceptance-") as temporary:
            state_dir = Path(temporary) / "state"
            subprocess.run(
                [CLI, "init", "--state-dir", state_dir, "--company", CREDENTIALS["CompanyDB"],
                 "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )

            with running_server(state_dir) as url:
                client = ServiceClient(url, state_dir)
                for path in ("", "$metadata", "Items"):
                    self.assert_invalid_session(client, path)
                session = self.login(client)
                self.assertEqual({entry["name"] for entry in self.get(client, "")["value"]}, set(ENTITY_SETS))
                metadata = ET.fromstring(self.get(client, "$metadata"))
                self.assertEqual(
                    {node.attrib["Name"] for node in metadata.findall(".//{*}EntitySet")},
                    set(ENTITY_SETS),
                )
                for entity in ENTITY_SETS:
                    self.assertEqual(self.get(client, entity)["value"], [], entity)

                vendor = self.create(client, "BusinessPartners", {
                    "CardCode": "V1", "CardName": "Test supplier", "CardType": "cSupplier",
                })
                warehouse = self.create(client, "Warehouses", {
                    "WarehouseCode": "W1", "WarehouseName": "Test warehouse",
                })
                self.create(client, "Items", {"ItemCode": "I1", "ItemName": "Test item"})
                order = self.create(client, "PurchaseOrders", {
                    "CardCode": "V1",
                    "DocumentLines": [{"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": 10}],
                })
                po_entry = order["DocEntry"]
                self.assert_purchase_state(client, po_entry, remaining=10, stock=0)

                base = {"BaseType": 22, "BaseEntry": po_entry, "BaseLine": 0, "Quantity": 4}
                receipt = self.create(client, "PurchaseDeliveryNotes", {
                    "CardCode": "V1", "DocumentLines": [base],
                })
                self.assertEqual(receipt["CardCode"], "V1")
                self.assertEqual(receipt["DocumentLines"], [{
                    **base, "LineNum": 0, "ItemCode": "I1", "WarehouseCode": "W1",
                }])
                after_receipt = self.assert_purchase_state(client, po_entry, remaining=6, stock=4)

                error, _ = self.assert_response(
                    client, 400, "PurchaseDeliveryNotes", method="POST",
                    payload={"CardCode": "V1", "DocumentLines": [{**base, "BaseLine": 1}]},
                )
                self.assertIsInstance(error["error"]["code"], str)
                self.assertIsInstance(error["error"]["message"], str)
                self.assertEqual(self.get(client, "PurchaseDeliveryNotes")["value"], [receipt])
                self.assertEqual(
                    self.assert_purchase_state(client, po_entry, remaining=6, stock=4), after_receipt,
                )

            with running_server(state_dir) as url:
                client = ServiceClient(url, state_dir)
                self.assert_invalid_session(client, "Items", cookie=session)
                new_session = self.login(client)
                self.assertEqual(self.get(client, "BusinessPartners")["value"], [vendor])
                self.assertEqual(self.get(client, "Warehouses")["value"], [warehouse])
                self.assertEqual(self.get(client, "PurchaseDeliveryNotes")["value"], [receipt])
                self.assertEqual(
                    self.assert_purchase_state(client, po_entry, remaining=6, stock=4), after_receipt,
                )
                self.assert_response(client, 204, "Logout", method="POST")
                self.assert_invalid_session(client, "Items", cookie=new_session)

        self.assertFalse(state_dir.parent.exists())


if __name__ == "__main__":
    unittest.main()
