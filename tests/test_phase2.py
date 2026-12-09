"""Exercise the Phase 2 polling contract against disposable local HTTPS state."""

import json
import selectors
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, time as clock_time
from pathlib import Path
from threading import Barrier

from test_phase1 import (
    CLI, CREDENTIALS, ENTITY_SETS, PROFILE, ServiceClient, metadata_type_hierarchy,
)


ORDERS = "PurchaseOrders"
RECEIPTS = "PurchaseDeliveryNotes"
WRITER = CREDENTIALS
READER = {**WRITER, "UserName": "observer", "Password": "reader-password"}
OTHER = {**WRITER, "CompanyDB": "OTHER"}

LEGACY_DOCUMENT_SCHEMA = """
CREATE TABLE purchase_orders (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    card_code TEXT NOT NULL,
    doc_date TEXT NOT NULL,
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    remaining INTEGER NOT NULL CHECK (remaining BETWEEN 0 AND quantity),
    PRIMARY KEY (company, entry),
    FOREIGN KEY (company, card_code) REFERENCES business_partners (company, code),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
);
CREATE TABLE purchase_delivery_notes (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    card_code TEXT NOT NULL,
    doc_date TEXT NOT NULL,
    base_entry INTEGER NOT NULL,
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (company, entry),
    FOREIGN KEY (company, base_entry) REFERENCES purchase_orders (company, entry)
);
"""


def query(path, **options):
    return path + "?" + urllib.parse.urlencode({
        "$" + name: value for name, value in options.items()
    })


class PhaseTwoAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="b1emu-phase2-")
        self.addCleanup(temporary.cleanup)
        self.state_dir = Path(temporary.name) / "state"
        self.cli(
            "init", "--company", WRITER["CompanyDB"], "--username", WRITER["UserName"],
            "--password", WRITER["Password"],
        )

    def cli(self, command, *options):
        return subprocess.run(
            [CLI, command, "--state-dir", self.state_dir, *options],
            check=True, capture_output=True, text=True, timeout=20,
        )

    def add_user(self, account, role):
        self.cli(
            "add-user", "--company", account["CompanyDB"], "--username", account["UserName"],
            "--password", account["Password"], "--role", role,
        )

    @contextmanager
    def server(self, *, timeout=1800):
        command = [
            CLI, "serve", "--state-dir", self.state_dir, "--port", "0", "--profile", PROFILE,
            "--page-size", "2", "--session-timeout-seconds", str(timeout),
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
                yield ServiceClient(url, self.state_dir)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def response(self, client, expected, path, **kwargs):
        status, body, _ = client.request(path, **kwargs)
        self.assertEqual(status, expected, f"{path}: {body}")
        return body

    def error(self, client, expected, path, *, code=None, **kwargs):
        body = self.response(client, expected, path, **kwargs)
        error = body["error"]
        self.assertIsInstance(error["code"], str)
        self.assertTrue(error["message"])
        self.assertIsInstance(error["message"], str)
        if code is not None:
            self.assertEqual(error["code"], code)

    def login(self, client, account=WRITER):
        login = self.response(client, 200, "Login", method="POST", payload=account)
        cookies = [cookie.value for cookie in client.cookies if cookie.name == "B1SESSION"]
        self.assertEqual(cookies, [login["SessionId"]])
        return login

    def other_client(self, client, account=WRITER):
        separate = ServiceClient(client.url, self.state_dir)
        self.login(separate, account)
        return separate

    def pages(self, client, first_link):
        seen = set()
        link = first_link
        while link is not None:
            self.assertNotIn(link, seen, "Pagination returned a previously visited link")
            seen.add(link)
            page = self.response(client, 200, link)
            self.assertLessEqual(len(page["value"]), 2)
            yield page
            link = page.get("@odata.nextLink")

    def rows(self, client, first_link):
        return [row for page in self.pages(client, first_link) for row in page["value"]]

    def create(self, client, entity, body):
        row = self.response(client, 201, entity, method="POST", payload=body)
        return {key: value for key, value in row.items() if not key.startswith("@odata.")}

    def master_data(self, client):
        self.create(client, "BusinessPartners", {
            "CardCode": "V1", "CardName": "O'Brien Supply", "CardType": "cSupplier",
        })
        self.create(client, "Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Main"})
        self.create(client, "Items", {"ItemCode": "I1", "ItemName": "Widget"})

    def order(self, client, *, quantity=10, posting_date="2024-05-01"):
        return self.create(client, ORDERS, {
            "CardCode": "V1", "DocDate": posting_date,
            "DocumentLines": [{"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": quantity}],
        })

    @staticmethod
    def receipt_payload(order, quantity):
        return {
            "CardCode": "V1",
            "DocumentLines": [{
                "BaseType": 22, "BaseEntry": order["DocEntry"], "BaseLine": 0, "Quantity": quantity,
            }],
        }

    def patch_comments(self, client, entity, row, comments):
        self.assertEqual(self.response(
            client, 204, f"{entity}({row['DocEntry']})", method="PATCH",
            payload={"Comments": comments},
        ), b"")

    def assert_timestamp(self, row):
        self.assertEqual(date.fromisoformat(row["UpdateDate"]).isoformat(), row["UpdateDate"])
        self.assertRegex(row["UpdateTime"], r"^[0-9]{2}:[0-9]{2}:[0-9]{2}$")
        self.assertEqual(clock_time.fromisoformat(row["UpdateTime"]).isoformat(), row["UpdateTime"])

    def test_query_options_and_validation(self):
        with self.server() as client:
            self.login(client)
            self.master_data(client)
            orders = [self.order(client, posting_date=value) for value in (
                "2024-05-03", "2024-05-02", "2024-05-03", "2024-05-03", "2024-05-01", "2024-05-02",
            )]
            receipt = self.create(client, RECEIPTS, self.receipt_payload(orders[0], 2))
            self.assert_timestamp(orders[0])
            self.assert_timestamp(receipt)

            for entity, key, literal, selected in (
                ("BusinessPartners", "CardCode", "'V1'", "CardName"),
                ("Warehouses", "WarehouseCode", "'W1'", "WarehouseName"),
                ("Items", "ItemCode", "'I1'", "ItemWarehouseInfoCollection"),
                (ORDERS, "DocEntry", orders[0]["DocEntry"], "DocumentLines"),
                (RECEIPTS, "DocEntry", receipt["DocEntry"], "DocumentLines"),
            ):
                with self.subTest(entity=entity):
                    options = dict(filter=f"{key} eq {literal}", orderby=f"{key} desc",
                                   select=selected, skip=0, top=1)
                    projected, = self.rows(client, query(entity, **options))
                    self.assertEqual(set(projected), {selected})
                    keyed = self.response(client, 200, query(f"{entity}({literal})", select=selected))
                    self.assertEqual(projected, {
                        name: value for name, value in keyed.items() if not name.startswith("@odata.")
                    })

            entry = orders[0]["DocEntry"]
            expression = (
                "DocDate ge 2024-05-02 and (DocDate lt 2024-05-03 or "
                f"(DocEntry gt {entry} and DocEntry ne {orders[4]['DocEntry']})) "
                "and Comments eq null"
            )
            path = query(ORDERS, filter=expression, orderby="DocDate desc", select="DocEntry", top=3)
            pages = list(self.pages(client, path))
            self.assertEqual([len(page["value"]) for page in pages], [2, 1])
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(pages[0]["@odata.nextLink"]).query)
            self.assertEqual(params, {
                "$filter": [expression], "$orderby": ["DocDate desc"], "$select": ["DocEntry"],
                "$skip": ["2"], "$top": ["1"],
            })
            self.assertNotIn("@odata.nextLink", pages[-1])
            self.assertEqual([row for page in pages for row in page["value"]], [
                {"DocEntry": orders[index]["DocEntry"]} for index in (2, 3, 1)
            ])
            skipped = self.rows(client, query(ORDERS, select="DocEntry", skip=1, top=1))
            self.assertEqual(skipped, [{"DocEntry": orders[1]["DocEntry"]}])
            self.assertEqual(self.rows(client, query(ORDERS, top=0)), [])
            self.assertEqual(
                self.rows(client, query("BusinessPartners", filter="CardName eq 'O''Brien Supply'",
                                        select="CardCode")),
                [{"CardCode": "V1"}],
            )
            self.assertEqual(self.rows(client, query(ORDERS, filter="Comments ne null")), [])
            timed = self.rows(client, query(
                ORDERS, filter=f"UpdateTime le {orders[0]['UpdateTime']} or UpdateTime gt "
                f"{orders[0]['UpdateTime']}", select="DocEntry",
            ))
            self.assertEqual(len(timed), len(orders))

            path = urllib.parse.urljoin(client.url, query(ORDERS, select="DocEntry"))
            for size, expected in ((1, 1), (0, len(orders))):
                preference = f"odata.maxpagesize={size}"
                request = urllib.request.Request(path, headers={"Prefer": preference})
                with client.opener.open(request, timeout=5) as response:
                    self.assertEqual(response.headers.get("Preference-Applied"), preference)
                    page = json.load(response)
                self.assertEqual(len(page["value"]), expected)
                self.assertEqual("@odata.nextLink" in page, size != 0)

            for path in (
                query(ORDERS, filter="DocNum eq '1'"),
                query(ORDERS, filter="DocDate eq 2024-02-30"),
                query(ORDERS, filter="UpdateTime eq 25:00:00"),
                query(ORDERS, filter="contains(CardCode, 'V')"),
                query(ORDERS, filter="CardCode eq 'V1' or"),
                query(ORDERS, orderby="DocumentLines"),
                query(ORDERS, select="Unknown"),
                query(ORDERS, skip=-1),
                query(ORDERS, top="1.5"),
                query(ORDERS, expand="DocumentLines"),
                ORDERS + "?$top=1&$top=2",
                query(f"{ORDERS}({entry})", filter=f"DocEntry eq {entry}"),
                query("", top=1),
                query("$metadata", top=1),
            ):
                with self.subTest(path=path):
                    self.error(client, 400, path)
            self.error(client, 400, query("Login", top=1), method="POST", payload=WRITER)
            self.error(client, 400, query(ORDERS, top=1), method="POST", payload={})
            self.error(client, 400, query(f"{ORDERS}({entry})", top=1), method="PATCH",
                       payload={"Comments": "ignored"})

            metadata = ET.fromstring(self.response(client, 200, "$metadata"))
            entity_types = {node.get("Name"): node for node in metadata.findall(".//{*}EntityType")}
            for document_set in (ORDERS, RECEIPTS):
                entity_set = metadata.find(f".//{{*}}EntitySet[@Name='{document_set}']")
                type_name = entity_set.attrib["EntityType"].rsplit(".", 1)[-1]
                properties = {
                    field.attrib["Name"]: field
                    for node in metadata_type_hierarchy(entity_types[type_name], entity_types)
                    for field in node.findall("{*}Property")
                }
                for name, expected in (
                    ("Comments", "Edm.String"), ("UpdateDate", "Edm.Date"),
                    ("UpdateTime", "Edm.TimeOfDay"),
                ):
                    self.assertEqual(properties[name].attrib["Type"], expected)
                    self.assertEqual(properties[name].get("Nullable", "true"), "true")

    def test_live_backfill_and_reconciliation(self):
        with self.server() as client:
            self.login(client)
            self.master_data(client)
            initial = [self.order(client) for _ in range(5)]
            watermark = self.rows(client, query(ORDERS, orderby="DocEntry desc", select="DocEntry", top=1))
            ceiling = watermark[0]["DocEntry"]
            scan = self.pages(client, query(ORDERS, filter=f"DocEntry le {ceiling}"))
            first = next(scan)["value"]
            open_scan = self.pages(client, query(
                ORDERS, filter=f"DocEntry le {ceiling} and DocumentStatus eq 'bost_Open'",
            ))
            first_open = next(open_scan)["value"]
            overlap_date, overlap_time = min((row["UpdateDate"], row["UpdateTime"]) for row in first)
            actor = self.other_client(client)
            # Start mutations in a later second so the update check can distinguish them.
            time.sleep(1.05)
            inserted = self.order(actor)
            self.patch_comments(actor, ORDERS, initial[0], "Updated during scan")
            receipt = self.create(actor, RECEIPTS, self.receipt_payload(initial[2], 10))
            self.patch_comments(actor, RECEIPTS, receipt, "Receipt checked")

            scanned = first + [row for page in scan for row in page["value"]]
            self.assertEqual([row["DocEntry"] for row in scanned], [row["DocEntry"] for row in initial])
            self.assertIsNone(scanned[0]["Comments"])
            self.assertEqual(scanned[2]["DocumentStatus"], "bost_Close")
            open_rows = first_open + [row for page in open_scan for row in page["value"]]
            self.assertEqual([row["DocEntry"] for row in open_rows], [
                row["DocEntry"] for index, row in enumerate(initial) if index != 2
            ])

            company = WRITER["CompanyDB"]
            cache = {(company, ORDERS, row["DocEntry"]): row for row in scanned}
            changed_keys = set()
            lower_bound = (
                f"UpdateDate gt {overlap_date} or "
                f"(UpdateDate eq {overlap_date} and UpdateTime ge {overlap_time})"
            )
            for entity in (ORDERS, RECEIPTS):
                for row in self.rows(client, query(entity, filter=lower_bound)):
                    identity = (company, entity, row["DocEntry"])
                    changed_keys.add(identity)
                    cache[identity] = row
            self.assertTrue({
                (company, ORDERS, inserted["DocEntry"]),
                (company, ORDERS, initial[0]["DocEntry"]),
                (company, ORDERS, initial[2]["DocEntry"]),
                (company, RECEIPTS, receipt["DocEntry"]),
            }.issubset(changed_keys))
            self.assertEqual(cache, {
                (company, entity, row["DocEntry"]): row
                for entity in (ORDERS, RECEIPTS) for row in self.rows(actor, entity)
            })
            closed = cache[(company, ORDERS, initial[2]["DocEntry"])]
            self.assertEqual(closed["DocumentLines"], [{
                **initial[2]["DocumentLines"][0], "RemainingOpenQuantity": 0, "LineStatus": "bost_Close",
            }])
            self.assertEqual(closed["DocDate"], initial[2]["DocDate"])
            self.assertGreater(
                (closed["UpdateDate"], closed["UpdateTime"]),
                (initial[2]["UpdateDate"], initial[2]["UpdateTime"]),
            )
            edited = cache[(company, ORDERS, initial[0]["DocEntry"])]
            self.assertEqual(edited["Comments"], "Updated during scan")
            self.assertGreater(
                (edited["UpdateDate"], edited["UpdateTime"]),
                (initial[0]["UpdateDate"], initial[0]["UpdateTime"]),
            )
            checked = cache[(company, RECEIPTS, receipt["DocEntry"])]
            self.assertEqual(checked["Comments"], "Receipt checked")
            self.assertEqual(checked["DocDate"], receipt["DocDate"])
            self.assertEqual(checked["DocumentLines"], receipt["DocumentLines"])

            receipt_path = f"{RECEIPTS}({receipt['DocEntry']})"
            before = self.response(actor, 200, receipt_path)
            for invalid in ({}, {"Comments": 123}, {"Comments": "", "DocDate": "2024-01-01"}):
                self.error(actor, 400, receipt_path, method="PATCH", payload=invalid)
                self.assertEqual(self.response(actor, 200, receipt_path), before)
            self.patch_comments(actor, RECEIPTS, receipt, None)
            self.assertIsNone(self.response(actor, 200, receipt_path)["Comments"])

    def test_reader_company_scope_session_expiry_and_restart(self):
        self.add_user(READER, "reader")
        self.add_user(OTHER, "writer")
        with self.server(timeout=2) as writer:
            for account in (
                {**WRITER, "Password": "incorrect"},
                {**WRITER, "CompanyDB": "UNCONFIGURED"},
                {**READER, "CompanyDB": OTHER["CompanyDB"]},
            ):
                self.error(writer, 401, "Login", method="POST", payload=account)
            self.assertEqual(self.login(writer)["SessionTimeout"], 1)
            self.master_data(writer)
            local_order = self.order(writer, quantity=7)
            local_number = query(ORDERS, filter=f"DocNum eq {local_order['DocNum']}")
            self.assertEqual(self.rows(writer, query(ORDERS, filter="DocNum eq 2147483647")), [])
            self.patch_comments(writer, ORDERS, local_order, "Local order")

            reader = self.other_client(writer, READER)
            self.assertEqual({entity["name"] for entity in self.response(reader, 200, "")["value"]},
                             set(ENTITY_SETS))
            self.response(reader, 200, "$metadata")
            self.assertEqual(self.rows(reader, local_number)[0]["Comments"], "Local order")
            self.error(reader, 403, RECEIPTS, code="FORBIDDEN", method="POST",
                       payload=self.receipt_payload(local_order, 1))
            self.error(reader, 403, f"{ORDERS}({local_order['DocEntry']})", code="FORBIDDEN",
                       method="PATCH", payload={"Comments": "Blocked edit"})
            self.assertEqual(self.rows(reader, local_number)[0]["Comments"], "Local order")
            self.assertEqual(self.rows(reader, RECEIPTS), [])
            self.response(reader, 204, "Logout", method="POST")
            self.error(reader, 401, ORDERS, code="301")

            other = self.other_client(writer, OTHER)
            self.assertEqual(self.rows(other, local_number), [])
            self.error(other, 404, f"{ORDERS}({local_order['DocEntry']})")
            self.master_data(other)
            self.order(other, quantity=3)
            local_match, = self.rows(writer, local_number)
            other_match, = self.rows(other, local_number)
            self.assertEqual(local_match["DocNum"], other_match["DocNum"])
            self.assertEqual(local_match["DocEntry"], other_match["DocEntry"])
            self.assertEqual(other_match["DocumentLines"][0]["Quantity"], 3)
            self.assertIsNone(other_match["Comments"])
            self.assertEqual(local_match["DocumentLines"][0]["Quantity"], 7)
            self.assertEqual(local_match["Comments"], "Local order")

            idle = self.other_client(writer, READER)
            time.sleep(2.1)
            self.error(idle, 401, ORDERS, code="301")
            active_token = self.login(writer)["SessionId"]
            self.assertEqual(self.rows(writer, local_number), [local_match])

        with self.server() as restarted:
            self.error(restarted, 401, ORDERS, code="301", cookie=active_token)
            self.login(restarted)
            self.assertEqual(self.rows(restarted, local_number), [local_match])

    def test_legacy_documents_remain_visible_through_key_scans(self):
        with self.server() as client:
            self.login(client)
            self.master_data(client)

        company = WRITER["CompanyDB"]
        with closing(sqlite3.connect(self.state_dir / "state.sqlite3")) as database, database:
            database.execute("PRAGMA foreign_keys = ON")
            database.executescript(
                "DROP TABLE purchase_credit_notes_lines; DROP TABLE purchase_invoices_lines; "
                "DROP TABLE purchase_returns_lines; DROP TABLE purchase_delivery_notes_lines; "
                "DROP TABLE purchase_orders_lines; DROP TABLE purchase_delivery_notes; DROP TABLE purchase_orders; "
                + LEGACY_DOCUMENT_SCHEMA
            )
            database.execute(
                """INSERT INTO purchase_orders
                   (company, entry, card_code, doc_date, item_code, warehouse_code, quantity, remaining)
                   VALUES (?, 7, 'V1', '2024-05-01', 'I1', 'W1', 10000000, 6000000)""", (company,),
            )
            database.execute(
                """INSERT INTO purchase_delivery_notes
                   (company, entry, card_code, doc_date, base_entry, item_code, warehouse_code, quantity)
                   VALUES (?, 9, 'V1', '2024-05-03', 7, 'I1', 'W1', 4000000)""", (company,),
            )
            database.execute(
                "INSERT INTO inventory (company, item_code, warehouse_code, quantity) VALUES (?, 'I1', 'W1', '4000000')",
                (company,),
            )

        with self.server() as client:
            self.login(client)
            for entity, key in ((ORDERS, 7), (RECEIPTS, 9)):
                legacy, = self.rows(client, query(entity, filter=f"DocEntry ge {key}"))
                self.assertEqual(legacy["DocEntry"], key)
                self.assertIsNone(legacy["Comments"])
                self.assertIsNone(legacy["UpdateDate"])
                self.assertIsNone(legacy["UpdateTime"])
                self.assertEqual(self.rows(client, query(entity, filter="UpdateDate ne null")), [])
                self.patch_comments(client, entity, legacy, "Reviewed")
                edited, = self.rows(client, query(entity, filter="UpdateDate ne null"))
                self.assert_timestamp(edited)
                self.assertEqual(edited["Comments"], "Reviewed")
                self.assertEqual(edited["DocumentLines"], legacy["DocumentLines"])
                self.assertEqual(edited["DocDate"], legacy["DocDate"])

    def test_lost_response_and_competing_receipts(self):
        with self.server() as writer:
            self.login(writer)
            self.master_data(writer)
            first_order = self.order(writer)
            payload = self.receipt_payload(first_order, 4)

            url = urllib.parse.urljoin(writer.url, RECEIPTS)
            writer.assert_local_origin(url)
            request = urllib.request.Request(
                url, data=json.dumps(payload).encode("utf-8"), method="POST",
                headers={"Content-Type": "application/json"},
            )
            with writer.opener.open(request, timeout=5):
                # Drop the response body before learning the generated receipt identity.
                pass

            inspector = self.other_client(writer)
            committed, = self.rows(inspector, RECEIPTS)
            line, = committed["DocumentLines"]
            self.assertEqual({key: line[key] for key in payload["DocumentLines"][0]},
                             payload["DocumentLines"][0])
            first = self.response(inspector, 200, f"{ORDERS}({first_order['DocEntry']})")
            self.assertEqual(first["DocumentLines"][0]["RemainingOpenQuantity"], 6)
            item = self.response(inspector, 200, "Items('I1')")
            self.assertEqual(item["ItemWarehouseInfoCollection"], [
                {"WarehouseCode": "W1", "InStock": 4, "Ordered": 6},
            ])

            second_order = self.order(writer)
            racers = [self.other_client(writer) for _ in range(2)]
            starting_line = Barrier(2)

            def post(client):
                starting_line.wait(timeout=5)
                return client.request(RECEIPTS, method="POST", payload=self.receipt_payload(second_order, 6))

            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(post, racers))
            self.assertEqual(sorted(status for status, _, _ in responses), [201, 400])
            rejected = next(body for status, body, _ in responses if status == 400)
            self.assertEqual(rejected["error"]["code"], "VALIDATION")
            self.assertIn("remaining", rejected["error"]["message"])

            receipts = self.rows(inspector, RECEIPTS)
            self.assertEqual(len(receipts), 2)
            self.assertEqual(receipts[0], committed)
            self.assertEqual(receipts[1]["DocumentLines"][0]["BaseEntry"], second_order["DocEntry"])
            second = self.response(inspector, 200, f"{ORDERS}({second_order['DocEntry']})")
            self.assertEqual(second["DocumentLines"][0]["RemainingOpenQuantity"], 4)
            item = self.response(inspector, 200, "Items('I1')")
            self.assertEqual(item["ItemWarehouseInfoCollection"], [
                {"WarehouseCode": "W1", "InStock": 10, "Ordered": 10},
            ])
