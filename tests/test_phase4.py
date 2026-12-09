"""Exercise the Phase 4 profiles through local HTTPS and a disposable callback."""

import json
import selectors
import subprocess
import tempfile
import time
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread

from test_phase1 import CLI, CREDENTIALS, PROFILE, ServiceClient
from test_phase2 import query


LEGACY = "sl-v3-legacy"
SQL = "sl-v4-2405-sqlqueries"
EVENTS = "sl-v4-2602-events"
READER = {**CREDENTIALS, "UserName": "reader"}
EXECUTOR = {**CREDENTIALS, "UserName": "executor"}
OTHER = {**CREDENTIALS, "CompanyDB": "OTHER"}
ORDER_SQL = (
    'select "DocEntry", "DocNum", "CardCode" from "OPOR" '
    'where "DocEntry" >= :minEntry order by "DocEntry"'
)
SUBSCRIPTIONS = "EventSubscriptions"
NOTIFICATIONS = "EventNotifications"
SUBSCRIPTION = "EventSubscriptions('receiver')"
ADMIN = "CompanyService_GetAdminInfo"
EVENT_CATALOG = "EventSubscriptionsService_GetEventCatalog"


@contextmanager
def callback_receiver():
    messages = Queue()
    fail_delivery = Event()

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            token = self.headers.get("X-B1-Webhook-Token")
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/callback")
                self.end_headers()
                messages.put(("redirect", token))
                return
            challenge = "wrong" if self.path == "/wrong-token" else token
            body = json.dumps({"Challenge": challenge}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            messages.put(("handshake", token))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status = 503 if fail_delivery.is_set() else 204
            self.send_response(status)
            self.end_headers()
            messages.put(("delivery", status, body))

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Callback) as receiver:
        thread = Thread(target=receiver.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{receiver.server_port}/callback", messages, fail_delivery
        finally:
            receiver.shutdown()
            thread.join()


class PhaseFourAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="b1emu-phase4-")
        self.addCleanup(temporary.cleanup)
        self.state_dir = Path(temporary.name) / "state"
        self.configure("init", CREDENTIALS)

    def configure(self, command, account, *options):
        return subprocess.run([
            CLI, command, "--state-dir", self.state_dir,
            "--company", account["CompanyDB"], "--username", account["UserName"],
            "--password", account["Password"], *options,
        ], check=True, capture_output=True, text=True, timeout=20)

    @contextmanager
    def server(self, profile, *options):
        command = [
            CLI, "serve", "--state-dir", self.state_dir, "--port", "0",
            "--profile", profile, "--page-size", "2", *options,
        ]
        with tempfile.TemporaryFile(mode="w+") as diagnostic, subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=diagnostic, text=True,
        ) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    url = process.stdout.readline().strip() if selector.select(15) else ""
                address = urllib.parse.urlsplit(url)
                if address.scheme != "https" or address.hostname != "127.0.0.1":
                    diagnostic.seek(0)
                    self.fail(f"Expected a loopback HTTPS URL, received {url!r}\n{diagnostic.read()}")
                version = "v1" if profile == LEGACY else "v2"
                self.assertEqual(address.path, f"/b1s/{version}/")
                yield url
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def request(self, client, expected, path, **kwargs):
        status, body, headers = client.request(path, **kwargs)
        self.assertEqual(status, expected, f"{path}: {body}")
        return body, headers

    def get(self, client, path):
        return self.request(client, 200, path)[0]

    def login(self, url, account=CREDENTIALS):
        client = ServiceClient(url, self.state_dir)
        self.request(client, 200, "Login", method="POST", payload=account)
        return client

    def supply(self, writer):
        self.create(writer, "Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Warehouse"})
        self.create(writer, "Items", {"ItemCode": "I1", "ItemName": "Item"})

    def order(self, writer):
        row, _ = self.create(writer, "PurchaseOrders", {
            "CardCode": "V1",
            "DocumentLines": [{"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": 1}],
        })
        return row

    def create(self, client, path, payload):
        return self.request(client, 201, path, method="POST", payload=payload)

    def partner(self, client, code):
        return self.create(client, "BusinessPartners", {
            "CardCode": code, "CardName": f"{code} Supply", "CardType": "cSupplier",
        })

    def pages(self, client, first, link_name="@odata.nextLink"):
        page = first
        seen = set()
        while True:
            yield page
            link = page.get(link_name)
            if link is None:
                return
            self.assertNotIn(link, seen)
            seen.add(link)
            page = self.get(client, link)

    def rows(self, client, path):
        return [row for page in self.pages(client, self.get(client, path)) for row in page["value"]]

    def test_legacy_protocol_and_shared_state(self):
        with self.server(PROFILE) as url:
            writer = self.login(url)
            self.assertEqual(self.rows(writer, "BusinessPartners"), [])
            self.partner(writer, "V1")
            self.partner(writer, "EXCLUDED")
            self.request(writer, 404, "/b1s/v1/BusinessPartners")

        with self.server(LEGACY) as url:
            writer = self.login(url)
            self.request(writer, 404, "/b1s/v2/BusinessPartners")
            metadata, headers = self.request(writer, 200, "$metadata")
            self.assertEqual(headers["DataServiceVersion"], "3.0")
            tree = ET.fromstring(metadata)
            edm = "{http://schemas.microsoft.com/ado/2009/11/edm}"
            self.assertEqual(tree.tag, "{http://schemas.microsoft.com/ado/2007/06/edmx}Edmx")
            self.assertIsNotNone(tree.find(f".//{edm}FunctionImport[@Name='Close']"))
            for code in ("V2", "V3", "V4"):
                row, headers = self.partner(writer, code)
                self.assertIn("/b1s/v1/$metadata", row["odata.metadata"])
                location = headers["Location"]
                self.assertIn("/b1s/v1/", location)
                self.assertEqual(self.get(writer, location)["CardCode"], code)
            path = query(
                "BusinessPartners", filter="CardCode ne 'EXCLUDED'", orderby="CardCode asc",
                select="CardCode", inlinecount="allpages", skip=1, top=3,
            )
            first, headers = self.request(writer, 200, path)
            self.assertEqual(headers["DataServiceVersion"], "3.0")
            self.assertIn("/b1s/v1/$metadata", first["odata.metadata"])
            self.assertIn("/b1s/v1/", first["odata.nextLink"])
            pages = list(self.pages(writer, first, "odata.nextLink"))
            self.assertEqual([int(page["odata.count"]) for page in pages], [4, 4])
            self.assertEqual([[row["CardCode"] for row in page["value"]] for page in pages],
                             [["V2", "V3"], ["V4"]])
            self.assertNotIn("odata.count", self.get(writer, query("BusinessPartners", inlinecount="none")))
            error, _ = self.request(writer, 400, query("BusinessPartners", inlinecount="wrong"))
            self.assertIsInstance(error["error"]["code"], int)
            self.assertEqual(error["error"]["message"]["lang"], "en-us")
            self.assertTrue(error["error"]["message"]["value"])
            self.supply(writer)
            order_path = f"PurchaseOrders({self.order(writer)['DocEntry']})"
            self.request(writer, 204, f"{order_path}/Close", method="POST")

        with self.server(PROFILE) as url:
            writer = self.login(url)
            self.assertEqual([row["CardCode"] for row in self.rows(writer, "BusinessPartners")],
                             ["EXCLUDED", "V1", "V2", "V3", "V4"])
            self.assertEqual(self.get(writer, order_path)["DocumentStatus"], "bost_Close")
            self.request(writer, 404, "SQLQueries")
            self.request(writer, 404, SUBSCRIPTIONS)

    def test_sql_templates_paging_permissions_and_company_isolation(self):
        self.configure("add-user", READER, "--role", "reader")
        self.configure("add-user", EXECUTOR, "--role", "reader", "--sql-query-execute")
        self.configure("add-user", OTHER, "--role", "writer")
        orders = "SQLQueries('orders')"
        item_query = "SQLQueries('items')"
        with self.server(SQL) as url:
            writer = self.login(url)
            reader = self.login(url, READER)
            executor = self.login(url, EXECUTOR)
            other = self.login(url, OTHER)
            self.assertEqual(self.rows(writer, "SQLQueries"), [])
            self.request(reader, 403, "SQLQueries")
            self.request(reader, 403, f"{orders}/List?minEntry=1")
            definition = {"SqlCode": "orders", "SqlName": "Orders", "SqlText": ORDER_SQL}
            created, _ = self.create(writer, "SQLQueries", definition)
            self.assertEqual({key: created[key] for key in definition}, definition)
            self.assertEqual(created["ParamList"], "minEntry")
            for field in ("CreateDate", "UpdateDate"):
                self.assertTrue(datetime.fromisoformat(created[field]))
            self.assertEqual(self.get(executor, orders)["SqlCode"], "orders")
            self.request(executor, 403, "SQLQueries", method="POST", payload=definition)
            self.request(executor, 403, orders, method="PATCH", payload={"SqlName": "Renamed"})
            self.request(executor, 403, orders, method="DELETE")
            self.assertEqual(self.rows(other, "SQLQueries"), [])
            self.request(other, 404, f"{orders}/List?minEntry=1")
            self.assertEqual(self.rows(executor, f"{orders}/List?minEntry=1"), [])

            denied = {
                "SqlCode": "denied", "SqlName": "Unsupported",
                "SqlText": "SELECT CardCode FROM OCRD ORDER BY CardCode",
            }
            self.request(writer, 400, "SQLQueries", method="POST", payload=denied)
            self.request(writer, 400, orders, method="PATCH", payload={"SqlText": denied["SqlText"]})
            self.assertEqual(self.get(writer, orders)["SqlText"], ORDER_SQL)
            self.request(writer, 400, f"{orders}/List")
            self.request(writer, 400, f"{orders}/List?minEntry=one")

            self.partner(writer, "V1")
            self.supply(writer)
            expected = []
            for _ in range(4):
                order = self.order(writer)
                expected.append({key: order[key] for key in ("DocEntry", "DocNum", "CardCode")})
            lower_bound = expected[1]["DocEntry"]
            first = self.request(executor, 200, f"{orders}/List", method="POST",
                                 payload={"ParamList": f"minEntry={lower_bound}"})[0]
            self.assertEqual(len(first["value"]), 2)
            options = urllib.parse.parse_qs(urllib.parse.urlsplit(first["@odata.nextLink"]).query)
            self.assertEqual(options["$skip"], ["2"])
            pages = list(self.pages(executor, first))
            self.assertEqual([row for page in pages for row in page["value"]], expected[1:])
            self.assertEqual(self.rows(writer, f"{orders}/List?minEntry={lower_bound}"), expected[1:])
            self.create(writer, "SQLQueries", {"SqlCode": "items", "SqlName": "Items",
                                               "SqlText": "SELECT ItemCode, ItemName FROM OITM ORDER BY ItemCode"})
            self.assertEqual(self.rows(executor, f"{item_query}/List"), [{"ItemCode": "I1", "ItemName": "Item"}])
            self.request(writer, 204, orders, method="PATCH", payload={"SqlName": "Open data"})
            self.request(writer, 204, item_query, method="DELETE")

        with self.server(SQL) as url:
            writer = self.login(url)
            self.assertEqual(self.get(writer, orders)["SqlName"], "Open data")
            self.assertEqual(self.rows(writer, f"{orders}/List?minEntry={lower_bound}"), expected[1:])
            self.request(writer, 404, item_query)

    def admin(self, writer, enabled):
        state = "tYES" if enabled else "tNO"
        self.request(writer, 204, "CompanyService_UpdateAdminInfo", method="POST",
                     payload={"AdminInfo": {"EnableWebhook": state}})
        self.assertEqual(self.get(writer, ADMIN)["EnableWebhook"], state)

    @staticmethod
    def subscription(url):
        return {
            "WebhookID": "receiver", "WebhookURL": url,
            "AuthenticationType": "None", "Handshake": "tYES",
            "EventCollection": [{"BusinessObject": "BusinessPartners", "TransactionType": "Created"}],
        }

    def webhook(self, messages, subject, status, *, timeout=8):
        received = messages.get(timeout=timeout)
        self.assertEqual(received[:2], ("delivery", status))
        event, = received[2]
        self.assertTrue(event["id"])
        self.assertEqual(event["specversion"], "1.0")
        self.assertEqual(event["source"], f"/default/sap.b1/{CREDENTIALS['CompanyDB']}")
        self.assertEqual(event["type"], "sap.b1.BusinessPartners.Created.v1")
        self.assertEqual(event["subject"], subject)
        self.assertEqual(event["data"], {"CardCode": subject})
        self.assertEqual(event["datacontenttype"], "application/json")
        self.assertEqual(datetime.fromisoformat(event["time"].replace("Z", "+00:00")).utcoffset(),
                         timedelta(0))
        return event

    def wait_for(self, fetch, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while True:
            result = fetch()
            if predicate(result):
                return result
            if time.monotonic() >= deadline:
                self.fail(f"Expected state change, last response was {result!r}")
            time.sleep(0.05)

    def notification(self, writer, event):
        return self.get(writer, f"{NOTIFICATIONS}('{event['id']}')")

    def test_webhook_handshake_durable_retry_replay_and_resume(self):
        self.configure("add-user", READER, "--role", "reader")
        self.configure("add-user", OTHER, "--role", "writer")
        timing = ("--event-retry-seconds", "2", "--event-retry-count", "1")
        with callback_receiver() as (callback, messages, fail_delivery):
            with self.server(EVENTS, *timing) as url:
                writer = self.login(url)
                reader = self.login(url, READER)
                other = self.login(url, OTHER)
                self.assertEqual(self.get(writer, ADMIN)["EnableWebhook"], "tNO")
                registration = self.subscription(callback)
                self.request(writer, 403, SUBSCRIPTIONS, method="POST", payload=registration)
                self.partner(writer, "PRE_ENABLE")
                self.admin(writer, True)
                self.assertEqual(self.get(other, ADMIN)["EnableWebhook"], "tNO")
                for path in (ADMIN, SUBSCRIPTIONS, NOTIFICATIONS, EVENT_CATALOG):
                    self.request(reader, 403, path)
                self.assertEqual(self.rows(writer, SUBSCRIPTIONS), [])
                self.assertEqual(self.rows(writer, NOTIFICATIONS), [])
                catalog, = self.rows(writer, EVENT_CATALOG)
                self.assertEqual(catalog["BusinessObject"], "BusinessPartners")
                self.assertEqual(str(catalog["ObjectType"]), "2")
                for rejected in (
                    {**registration, "WebhookURL": callback.replace("127.0.0.1", "localhost")},
                    {**registration, "EventCollection": [{
                        "BusinessObject": "Items", "TransactionType": "Created",
                    }]},
                ):
                    self.request(writer, 400, SUBSCRIPTIONS, method="POST", payload=rejected)
                self.request(writer, 400, SUBSCRIPTIONS, method="POST", payload={
                    **registration, "WebhookURL": urllib.parse.urljoin(callback, "/wrong-token"),
                })
                self.assertEqual(messages.get(timeout=5)[0], "handshake")
                self.request(writer, 400, SUBSCRIPTIONS, method="POST", payload={
                    **registration, "WebhookURL": urllib.parse.urljoin(callback, "/redirect"),
                })
                self.assertEqual(messages.get(timeout=5)[0], "redirect")
                self.assertEqual(self.rows(writer, SUBSCRIPTIONS), [])
                self.create(writer, SUBSCRIPTIONS, registration)
                kind, token = messages.get(timeout=5)
                self.assertEqual(kind, "handshake")
                self.assertTrue(token)
                self.request(writer, 204, SUBSCRIPTION + "/Handshake", method="POST")
                kind, token = messages.get(timeout=5)
                self.assertEqual(kind, "handshake")
                self.assertTrue(token)
                self.request(writer, 409, SUBSCRIPTION + "/Replay", method="POST")
                self.partner(writer, "DELIVERED")
                delivered = self.webhook(messages, "DELIVERED", 204)
                self.wait_for(lambda: self.notification(writer, delivered),
                              lambda row: row["Status"] == "Delivered")
                self.admin(other, True)
                self.assertEqual(self.rows(other, SUBSCRIPTIONS), [])
                self.assertEqual(self.rows(other, NOTIFICATIONS), [])
                self.request(other, 404, f"{NOTIFICATIONS}('{delivered['id']}')")
                self.create(writer, "Items", {"ItemCode": "I1", "ItemName": "Uncovered"})
                self.request(writer, 409, "BusinessPartners", method="POST", payload={
                    "CardCode": "DELIVERED", "CardName": "Duplicate", "CardType": "cSupplier",
                })
                self.assertEqual([row["EventID"] for row in self.rows(writer, NOTIFICATIONS)],
                                 [delivered["id"]])
                fail_delivery.set()
                self.partner(writer, "RETRY")
                first = self.webhook(messages, "RETRY", 503)
                self.wait_for(lambda: self.get(writer, SUBSCRIPTION),
                              lambda row: row["State"] == "Exceptional")

            with self.server(EVENTS, *timing) as url:
                writer = self.login(url)
                self.assertEqual(self.get(writer, ADMIN)["EnableWebhook"], "tYES")
                duplicate = self.webhook(messages, "RETRY", 503)
                self.assertEqual(first, duplicate)
                self.wait_for(lambda: self.get(writer, SUBSCRIPTION),
                              lambda row: row["State"] == "Inactive")
                self.assertEqual(self.notification(writer, first)["Status"], "Failed")
                self.partner(writer, "MISSED")
                fail_delivery.clear()
                self.request(writer, 204, SUBSCRIPTION, method="PATCH", payload={
                    "WebhookURL": urllib.parse.urljoin(callback, "/updated"),
                })
                self.assertEqual(self.get(writer, SUBSCRIPTION)["State"], "Inactive")
                self.request(writer, 204, SUBSCRIPTION + "/Replay", method="POST")
                replay = self.webhook(messages, "RETRY", 204)
                self.assertEqual(replay, first)
                missed = self.webhook(messages, "MISSED", 204)
                self.assertNotEqual(missed["id"], first["id"])
                self.wait_for(lambda: self.notification(writer, missed),
                              lambda row: row["Status"] == "Delivered")
                self.assertEqual(self.notification(writer, first)["Status"], "Delivered")
                self.assertEqual(self.get(writer, "BusinessPartners('MISSED')")["CardCode"], "MISSED")

                fail_delivery.set()
                self.partner(writer, "SKIP")
                skipped = self.webhook(messages, "SKIP", 503)
                self.assertEqual(self.webhook(messages, "SKIP", 503), skipped)
                self.wait_for(lambda: self.get(writer, SUBSCRIPTION),
                              lambda row: row["State"] == "Inactive")
                fail_delivery.clear()
                self.request(writer, 204, SUBSCRIPTION + "/Resume", method="POST")
                self.assertEqual(messages.get(timeout=5)[0], "handshake")
                self.partner(writer, "AFTER_RESUME")
                self.webhook(messages, "AFTER_RESUME", 204)
                reconciliation = self.rows(
                    writer, query("BusinessPartners", select="CardCode", filter="CardCode eq 'SKIP'"),
                )
                self.assertEqual(reconciliation, [{"CardCode": "SKIP"}])
                self.admin(writer, False)
                self.partner(writer, "DISABLED")
                self.admin(writer, True)
                self.assertNotIn("DISABLED", [
                    row["FieldValues"] for row in self.rows(writer, NOTIFICATIONS)
                ])
                self.request(writer, 204, SUBSCRIPTION, method="DELETE")
                self.assertEqual(self.rows(writer, SUBSCRIPTIONS), [])
                self.request(writer, 404, SUBSCRIPTION)

    def test_webhook_ttl_and_retention_leave_business_rows_for_polling(self):
        timing = (
            "--event-retry-seconds", "10", "--event-retry-count", "1",
            "--event-ttl-seconds", "1", "--event-retention-seconds", "3",
        )
        with callback_receiver() as (callback, messages, fail_delivery), self.server(EVENTS, *timing) as url:
            writer = self.login(url)
            self.admin(writer, True)
            self.create(writer, SUBSCRIPTIONS, self.subscription(callback))
            self.assertEqual(messages.get(timeout=5)[0], "handshake")
            fail_delivery.set()
            self.partner(writer, "EXPIRES")
            event = self.webhook(messages, "EXPIRES", 503)
            self.wait_for(lambda: self.notification(writer, event),
                          lambda row: row["Status"] == "Archived")
            self.wait_for(lambda: self.rows(writer, NOTIFICATIONS), lambda rows: not rows)
            self.request(writer, 404, f"{NOTIFICATIONS}('{event['id']}')")
            self.assertEqual(self.get(writer, "BusinessPartners('EXPIRES')")["CardCode"], "EXPIRES")

    def test_webhook_replay_pauses_standard_delivery_during_retry_delay(self):
        timing = ("--event-retry-seconds", "1.5", "--event-retry-count", "1")
        with callback_receiver() as (callback, messages, fail_delivery), self.server(EVENTS, *timing) as url:
            writer = self.login(url)
            self.admin(writer, True)
            registration = self.subscription(callback)
            self.create(writer, SUBSCRIPTIONS, registration)
            self.assertEqual(messages.get(timeout=5)[0], "handshake")
            fail_delivery.set()
            self.partner(writer, "REPLAY_ONLY")
            event = self.webhook(messages, "REPLAY_ONLY", 503)
            self.assertEqual(self.webhook(messages, "REPLAY_ONLY", 503), event)
            self.wait_for(lambda: self.get(writer, SUBSCRIPTION),
                          lambda row: row["State"] == "Inactive")
            self.create(writer, SUBSCRIPTIONS, {
                **registration, "WebhookID": "other-receiver", "WebhookURL": callback + "/other",
            })
            self.assertEqual(messages.get(timeout=5)[0], "handshake")

            self.request(writer, 204, SUBSCRIPTION + "/Replay", method="POST")
            self.assertEqual(self.webhook(messages, "REPLAY_ONLY", 503), event)
            status = self.wait_for(lambda: self.get(writer, SUBSCRIPTION),
                                   lambda row: row["State"] == "Exceptional")
            self.assertEqual(status["WorkMode"], "Replay")
            fail_delivery.clear()
            self.partner(writer, "STANDARD")
            with self.assertRaises(Empty):
                messages.get(timeout=0.25)
            self.assertEqual(self.webhook(messages, "REPLAY_ONLY", 204), event)
            standard = self.webhook(messages, "STANDARD", 204)
            self.assertEqual(self.webhook(messages, "STANDARD", 204), standard)


if __name__ == "__main__":
    unittest.main()
