"""Exercise Phase 3 stores documents against disposable loopback HTTPS state."""

import sqlite3
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from test_phase1 import CLI, CREDENTIALS, ServiceClient, metadata_type_hierarchy, running_server
from test_phase2 import OTHER, READER, query


ENTRIES = "InventoryGenEntries"
EXITS = "InventoryGenExits"
TRANSFERS = "StockTransfers"
RETURNS = "PurchaseReturns"
COUNTS = "InventoryCountings"
POSTINGS = "InventoryPostings"
ORDERS = "PurchaseOrders"
RECEIPTS = "PurchaseDeliveryNotes"

NEW_ENTITIES = {
    ENTRIES: ("DocEntry", "DocumentLines"),
    EXITS: ("DocEntry", "DocumentLines"),
    TRANSFERS: ("DocEntry", "StockTransferLines"),
    RETURNS: ("DocEntry", "DocumentLines"),
    COUNTS: ("DocumentEntry", "InventoryCountingLines"),
    POSTINGS: ("DocumentEntry", "InventoryPostingLines"),
}

OPEN = "bost_Open"
CLOSED = "bost_Close"


class PhaseThreeAcceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="b1emu-phase3-")
        self.addCleanup(directory.cleanup)
        self.state_dir = Path(directory.name) / "state"
        self.configure("init", CREDENTIALS)

    def configure(self, command, account, *options):
        subprocess.run(
            [
                CLI, command, "--state-dir", self.state_dir,
                "--company", account["CompanyDB"], "--username", account["UserName"],
                "--password", account["Password"], *options,
            ],
            check=True, capture_output=True, text=True, timeout=20,
        )

    def response(self, client, expected, path, **kwargs):
        status, body, _ = client.request(path, **kwargs)
        self.assertEqual(status, expected, f"{path}: {body}")
        return body

    @staticmethod
    def fields(row):
        return {field: value for field, value in row.items() if not field.startswith("@odata.")}

    def login(self, url, account=CREDENTIALS):
        client = ServiceClient(url, self.state_dir)
        self.response(client, 200, "Login", method="POST", payload=account)
        return client

    def create(self, client, entity, payload):
        row = self.fields(self.response(client, 201, entity, method="POST", payload=payload))
        if entity in NEW_ENTITIES:
            self.assertEqual(self.read(client, entity, row), row)
        return row

    def read(self, client, entity, row):
        key = NEW_ENTITIES[entity][0] if entity in NEW_ENTITIES else "DocEntry"
        return self.fields(self.response(client, 200, f"{entity}({row[key]})"))

    def rows(self, client, path):
        return self.response(client, 200, path)["value"]

    def reject(self, client, path, payload=None, *, status=400):
        body = self.response(client, status, path, method="POST", payload=payload)
        self.assertTrue(body["error"]["message"])

    def action(self, client, entity, row, action, body=None):
        key = NEW_ENTITIES[entity][0] if entity in NEW_ENTITIES else "DocEntry"
        path = f"{entity}({row[key]})/{action}"
        self.assertEqual(self.response(client, 204, path, method="POST", payload=body), b"")
        self.reject(client, path)

    def master_data(self, client):
        for supplier in ("V1", "V2"):
            self.create(client, "BusinessPartners", {
                "CardCode": supplier, "CardName": supplier, "CardType": "cSupplier",
            })
        for warehouse in ("W1", "W2"):
            self.create(client, "Warehouses", {
                "WarehouseCode": warehouse, "WarehouseName": warehouse,
            })
        for item in ("I1", "I2"):
            self.create(client, "Items", {"ItemCode": item, "ItemName": item})

    def assert_stock(self, client, w1, w2=0, *, item="I1"):
        row = self.response(client, 200, f"Items('{item}')")
        balances = {
            line["WarehouseCode"]: line["InStock"] for line in row["ItemWarehouseInfoCollection"]
        }
        self.assertEqual({wh: balances.get(wh, 0) for wh in ("W1", "W2")}, {"W1": w1, "W2": w2})

    @staticmethod
    def line(quantity, *, item="I1", warehouse="W1"):
        return {"ItemCode": item, "WarehouseCode": warehouse, "Quantity": quantity}

    def movement(self, client, entity, quantity, **line_options):
        return self.create(client, entity, {"DocumentLines": [self.line(quantity, **line_options)]})

    def order(self, client, quantity=10):
        return self.create(client, ORDERS, {"CardCode": "V1", "DocumentLines": [self.line(quantity)]})

    def receipt(self, client, order, quantity):
        return self.create(client, RECEIPTS, {
            "CardCode": "V1",
            "DocumentLines": [{
                "BaseType": 22, "BaseEntry": order["DocEntry"], "BaseLine": 0, "Quantity": quantity,
            }],
        })

    @staticmethod
    def return_payload(receipt, quantity, *, supplier="V1"):
        return {
            "CardCode": supplier,
            "DocumentLines": [{
                "BaseType": 20, "BaseEntry": receipt["DocEntry"], "BaseLine": 0, "Quantity": quantity,
            }],
        }

    @staticmethod
    def count_payload(**fields):
        return {"InventoryCountingLines": [{"ItemCode": "I1", "WarehouseCode": "W1", **fields}]}

    @staticmethod
    def posting_payload(count, **fields):
        return {
            "InventoryPostingLines": [{
                "BaseType": 1470000065, "BaseEntry": count["DocumentEntry"], "BaseLine": 1,
                **fields,
            }],
        }

    def assert_movement_header(self, row, document_status):
        for field in ("DocEntry", "DocNum"):
            self.assertIsInstance(row[field], int)
            self.assertGreater(row[field], 0)
        self.assertEqual(row["DocumentStatus"], document_status)
        datetime.fromisoformat(f"{row['UpdateDate']}T{row['UpdateTime']}")

    def assert_order_state(self, client, order, status, remaining, *, cancelled="tNO"):
        saved = self.read(client, ORDERS, order)
        self.assertEqual(saved["DocumentStatus"], status)
        self.assertEqual(saved["Cancelled"], cancelled)
        self.assertEqual(saved["DocNum"], order["DocNum"])
        self.assertEqual(saved["DocumentLines"], [{
            **order["DocumentLines"][0], "LineStatus": status, "RemainingOpenQuantity": remaining,
        }])

    def test_movements_and_atomic_rejection(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            entered = self.create(client, ENTRIES, {
                "DocDate": "2024-05-02", "DocumentLines": [self.line(7.123456), self.line(2)],
            })
            self.assert_movement_header(entered, OPEN)
            self.assertEqual(entered["DocDate"], "2024-05-02")
            self.assertEqual(entered["DocumentLines"], [
                {"LineNum": 0, **self.line(7.123456)}, {"LineNum": 1, **self.line(2)},
            ])
            self.assert_stock(client, 9.123456)
            before = datetime.now(timezone.utc).date().isoformat()
            issued = self.movement(client, EXITS, 1.123456)
            after = datetime.now(timezone.utc).date().isoformat()
            self.assertIn(issued["DocDate"], (before, after))
            self.assert_movement_header(issued, OPEN)
            self.assertEqual(issued["DocumentLines"], [{"LineNum": 0, **self.line(1.123456)}])
            self.assert_stock(client, 8)

            transfer = {
                "FromWarehouse": "W1", "ToWarehouse": "W2",
                "StockTransferLines": [
                    {"ItemCode": "I1", "Quantity": 2.5},
                    {"ItemCode": "I1", "Quantity": 0.5, "FromWarehouseCode": "W1", "WarehouseCode": "W2"},
                ],
            }
            moved = self.create(client, TRANSFERS, transfer)
            self.assert_movement_header(moved, CLOSED)
            self.assertEqual(moved["FromWarehouse"], "W1")
            self.assertEqual(moved["ToWarehouse"], "W2")
            self.assertEqual(moved["StockTransferLines"], [
                {"LineNum": 0, "FromWarehouseCode": "W1", **self.line(2.5, warehouse="W2")},
                {"LineNum": 1, "FromWarehouseCode": "W1", **self.line(0.5, warehouse="W2")},
            ])
            self.assert_stock(client, 5, 3)
            for entity, payload in (
                (ENTRIES, {"DocumentLines": [self.line(1), self.line(1, item="MISSING")]}),
                (ENTRIES, {"DocumentLines": []}),
                (ENTRIES, {"DocumentLines": [self.line(0)]}),
                (ENTRIES, {"DocumentLines": [{**self.line(1), "BaseType": 202, "BaseEntry": 1}]}),
                (EXITS, {"DocumentLines": [self.line(3), self.line(3)]}),
                (TRANSFERS, {**transfer, "StockTransferLines": [{"ItemCode": "I1", "Quantity": 3}] * 2}),
                (TRANSFERS, {**transfer, "ToWarehouse": "W1"}),
                (TRANSFERS, {**transfer, "StockTransferLines": [
                    {"ItemCode": "I1", "Quantity": 1, "FromWarehouseCode": "W2"},
                ]}),
                (TRANSFERS, {**transfer, "StockTransferLines": [
                    {"ItemCode": "I1", "Quantity": 1, "WarehouseCode": "W1"},
                ]}),
            ):
                with self.subTest(entity=entity, payload=payload):
                    self.reject(client, entity, payload)
                    self.assert_stock(client, 5, 3)
            for entity, document in ((ENTRIES, entered), (EXITS, issued), (TRANSFERS, moved)):
                self.assertEqual(self.rows(client, entity), [document])

    def test_vendor_returns_preserve_order_and_validate_base_and_stock(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            order = self.order(client)
            receipt = self.receipt(client, order, 6)
            self.assertEqual(receipt["Cancelled"], "tNO")
            returned = self.create(client, RETURNS, self.return_payload(receipt, 2))
            self.assert_movement_header(returned, OPEN)
            self.assertEqual(returned["CardCode"], "V1")
            self.assertEqual(returned["DocumentLines"], [{
                **self.return_payload(receipt, 2)["DocumentLines"][0],
                "LineNum": 0, "ItemCode": "I1", "WarehouseCode": "W1",
            }])
            self.assert_stock(client, 4)
            self.assert_order_state(client, order, OPEN, 4)
            for payload in (
                self.return_payload(receipt, 1, supplier="V2"),
                self.return_payload({"DocEntry": 999}, 1),
                self.return_payload(receipt, 5),
            ):
                self.reject(client, RETURNS, payload)
            self.reject(client, f"{RECEIPTS}({receipt['DocEntry']})/Cancel")
            self.assert_stock(client, 4)
            self.assertEqual(self.rows(client, RETURNS), [returned])
            self.movement(client, EXITS, 3)
            self.reject(client, RETURNS, self.return_payload(receipt, 2))
            self.assert_stock(client, 1)
            self.assertEqual(self.rows(client, RETURNS), [returned])
            self.assert_order_state(client, order, OPEN, 4)

    def test_counts_apply_stored_variance_and_distinguish_zero_from_uncounted(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            self.movement(client, ENTRIES, 4)
            self.reject(client, COUNTS, {**self.count_payload(), "CountDate": "2024-05-01"})
            self.reject(client, COUNTS, {**self.count_payload(), "CountTime": "01:02:03"})
            self.reject(client, COUNTS, self.count_payload(CountedQuantity=0))
            self.reject(client, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=-1))
            self.reject(client, COUNTS, self.count_payload(Counted="tYES"))
            uncounted = self.create(client, COUNTS, self.count_payload())
            self.assertEqual(uncounted["DocumentStatus"], "cdsOpen")
            self.assertEqual(uncounted["InventoryCountingLines"], [{
                "LineNumber": 1, "ItemCode": "I1", "WarehouseCode": "W1", "Counted": "tNO",
                "CountedQuantity": None, "InWarehouseQuantity": 4, "Variance": None, "LineStatus": "clsOpen",
            }])
            self.reject(client, POSTINGS, self.posting_payload(uncounted))
            self.action(client, COUNTS, uncounted, "Close")
            closed = self.read(client, COUNTS, uncounted)
            self.assertEqual(closed["DocumentStatus"], "cdsClosed")
            self.assertEqual(closed["InventoryCountingLines"][0]["LineStatus"], "clsClosed")
            self.assert_stock(client, 4)

            before = datetime.now(timezone.utc).date().isoformat()
            count = self.create(client, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=0))
            after = datetime.now(timezone.utc).date().isoformat()
            self.assertIn(count["CountDate"], (before, after))
            datetime.fromisoformat(f"{count['CountDate']}T{count['CountTime']}")
            self.assertIsInstance(count["DocumentNumber"], int)
            self.assertEqual(count["InventoryCountingLines"], [{
                **uncounted["InventoryCountingLines"][0], "Counted": "tYES", "CountedQuantity": 0,
                "Variance": -4,
            }])
            for mismatch in (
                {"ItemCode": "I2"}, {"WarehouseCode": "W2"}, {"CountedQuantity": 1},
                {"BaseLine": 0}, {"BaseType": 20}, {"BaseEntry": 999},
            ):
                self.reject(client, POSTINGS, self.posting_payload(count, **mismatch))
            self.assertEqual(self.read(client, COUNTS, count), count)
            self.assertEqual(self.rows(client, POSTINGS), [])
            self.assert_stock(client, 4)
            posting = self.create(client, POSTINGS, self.posting_payload(
                count, ItemCode="I1", WarehouseCode="W1", CountedQuantity=0,
            ))
            self.assertEqual(posting["PostingDate"], count["CountDate"])
            self.assertEqual(posting["CountDate"], count["CountDate"])
            self.assertEqual(posting["CountTime"], count["CountTime"])
            self.assertIsInstance(posting["DocumentNumber"], int)
            self.assertEqual(posting["InventoryPostingLines"], [{
                **self.posting_payload(count)["InventoryPostingLines"][0],
                "LineNumber": 1, "ItemCode": "I1", "WarehouseCode": "W1",
                "CountedQuantity": 0, "InWarehouseQuantity": 4, "Variance": -4,
            }])
            closed = self.read(client, COUNTS, count)
            self.assertEqual(closed["DocumentStatus"], "cdsClosed")
            self.assertEqual(closed["InventoryCountingLines"][0]["LineStatus"], "clsClosed")
            self.reject(client, POSTINGS, self.posting_payload(count))
            self.assert_stock(client, 0)
            equal = self.create(client, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=0))
            equal_posting = self.create(client, POSTINGS, self.posting_payload(equal))
            self.assertEqual(equal_posting["InventoryPostingLines"][0]["Variance"], 0)
            self.assert_stock(client, 0)

    def test_mixed_uom_counts_post_the_inventory_total_and_preserve_breakdown(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            each, carton, pallet = [self.create(client, "UnitOfMeasurements", {
                "Code": code, "Name": code,
            })["AbsEntry"] for code in ("EA", "CT", "PLT")]
            group = self.create(client, "UnitOfMeasurementGroups", {
                "Code": "PACK", "Name": "Packaging", "BaseUoM": each,
                "UoMGroupDefinitionCollection": [
                    {"AlternateUoM": carton, "AlternateQuantity": 1, "BaseQuantity": 12},
                    {"AlternateUoM": pallet, "AlternateQuantity": 1, "BaseQuantity": 120},
                ],
            })["AbsEntry"]
            self.response(client, 204, "Items('I1')", method="PATCH",
                          payload={"UoMGroupEntry": group, "InventoryUoMEntry": carton})
            self.movement(client, ENTRIES, 25)
            mixed = [{"UoMCode": "PLT", "UoMCountedQuantity": 2}, {"UoMCode": "EA", "UoMCountedQuantity": 6}]
            collection = "InventoryCountingLineUoMs"
            for bad in (
                {collection: mixed, "CountedQuantity": 21},
                {collection: [mixed[0], mixed[0]]},
                {collection: [{"UoMCode": "BAD", "UoMCountedQuantity": 1}]},
                {collection: mixed, "UoMCode": "EA", "UoMCountedQuantity": 1},
                {collection: mixed, "Counted": "tNO"},
            ):
                self.reject(client, COUNTS, self.count_payload(**{"Counted": "tYES", **bad}))
            self.assertEqual(self.rows(client, COUNTS), [])

            payload = self.count_payload(Counted="tYES", **{collection: mixed})
            stale = self.create(client, COUNTS, payload)
            self.movement(client, ENTRIES, 1)
            self.movement(client, EXITS, 1)
            self.reject(client, POSTINGS, self.posting_payload(stale))
            self.action(client, COUNTS, stale, "Close")
            count = self.create(client, COUNTS, payload)
            line, = count["InventoryCountingLines"]
            self.assertEqual((line["InWarehouseQuantity"], line["CountedQuantity"], line["Variance"]), (25, 20.5, -4.5))
            self.assertEqual([(unit["UoMCode"], unit["CountedQuantity"]) for unit in line[collection]],
                             [("PLT", 20), ("EA", 0.5)])
            self.assert_stock(client, 25)
            self.reject(client, POSTINGS, self.posting_payload(count, CountedQuantity=2))
            posted = self.create(client, POSTINGS, self.posting_payload(count, CountedQuantity=20.5))
            self.assertEqual(posted["InventoryPostingLines"][0]["InventoryPostingLineUoMs"], line[collection])
            self.assert_stock(client, 20.5)
            self.reject(client, POSTINGS, self.posting_payload(count))

            zero = self.create(client, COUNTS, self.count_payload(Counted="tYES", UoMCode="PLT", UoMCountedQuantity=0))
            self.assertEqual(zero["InventoryCountingLines"][0]["CountedQuantity"], 0)
            self.assertEqual(zero["InventoryCountingLines"][0]["ItemsPerUnit"], 10)
            self.create(client, POSTINGS, self.posting_payload(zero))
            self.assert_stock(client, 0)

        with running_server(self.state_dir) as url:
            self.assertEqual(self.read(self.login(url), POSTINGS, posted), posted)

        snapshot = self.state_dir.parent / "counts.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", snapshot],
                       check=True, capture_output=True, timeout=20)
        with closing(sqlite3.connect(snapshot)) as db:
            self.assertEqual(db.execute("""
                SELECT counted.UomCode, counted.UomQty, counted.CountQty, posted.ItmsPerUnt
                FROM IQR1 posting JOIN IQR2 posted ON posted.DocEntry = posting.DocEntry AND posted.LineNum = posting.DocLineNum
                JOIN INC2 counted ON counted.DocEntry = posting.BaseEntry AND counted.LineNum = posting.BaseLine
                    AND counted.ChildNum = posted.ChildNum
                WHERE posting.DocEntry = ? ORDER BY posted.ChildNum
            """, (posted["DocumentEntry"],)).fetchall(), [("PLT", 2, 20, 10), ("EA", 6, 0.5, 0.083333)])

    def test_posting_selects_count_lines_and_rejects_stale_batches_atomically(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            self.create(client, ENTRIES, {"DocumentLines": [self.line(5), self.line(7, warehouse="W2"),
                                                          self.line(4, item="I2")]})
            lines = [
                {"ItemCode": "I1", "WarehouseCode": "W1", "Counted": "tYES", "CountedQuantity": 3},
                {"ItemCode": "I1", "WarehouseCode": "W2", "Counted": "tYES", "CountedQuantity": 8},
                {"ItemCode": "I2", "WarehouseCode": "W1"},
                {"ItemCode": "I2", "WarehouseCode": "W2", "Counted": "tYES", "CountedQuantity": 2},
            ]
            self.reject(client, COUNTS, {"InventoryCountingLines": [lines[0], lines[0]]})
            count = self.create(client, COUNTS, {"InventoryCountingLines": lines})
            other = self.create(client, COUNTS, {"InventoryCountingLines": [
                {**lines[2], "Counted": "tYES", "CountedQuantity": 2}, lines[3],
            ]})

        with closing(sqlite3.connect(self.state_dir / "state.sqlite3")) as db, db:
            db.execute("UPDATE inventory_countings SET count_date = '2029-01-01', count_time = '01:02:03' WHERE entry = ?",
                       (other["DocumentEntry"],))

        def source(document, number):
            return {"BaseType": 1470000065, "BaseEntry": document["DocumentEntry"], "BaseLine": number}

        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.assertEqual([line["LineNumber"] for line in count["InventoryCountingLines"]], [1, 2, 3, 4])
            self.movement(client, ENTRIES, 1, warehouse="W2")
            self.reject(client, POSTINGS, {"InventoryPostingLines": [source(count, 1), source(count, 2)]})
            self.reject(client, POSTINGS, {"InventoryPostingLines": [source(count, 4), source(other, 2)]})
            self.reject(client, POSTINGS, {"InventoryPostingLines": [source(count, 3)]})
            self.assertEqual(self.rows(client, POSTINGS), [])
            self.assertEqual(self.read(client, COUNTS, count), count)
            self.assert_stock(client, 5, 8)

            first = self.create(client, POSTINGS, {"InventoryPostingLines": [source(count, 1)]})
            self.assertEqual(first["CountDate"], count["CountDate"])
            remaining = self.read(client, COUNTS, count)
            self.assertEqual(remaining["DocumentStatus"], "cdsOpen")
            self.assertEqual([line["LineStatus"] for line in remaining["InventoryCountingLines"]],
                             ["clsClosed", "clsOpen", "clsOpen", "clsOpen"])
            self.reject(client, POSTINGS, {"InventoryPostingLines": [source(count, 1)]})
            self.assert_stock(client, 3, 8)

            combined = self.create(client, POSTINGS, {"InventoryPostingLines": [source(other, 1), source(count, 4)]})
            self.assertIsNone(combined["CountDate"])
            self.assertIsNone(combined["CountTime"])
            self.assertEqual([(line["LineNumber"], line["BaseEntry"], line["BaseLine"], line["CountDate"])
                              for line in combined["InventoryPostingLines"]],
                             [(1, other["DocumentEntry"], 1, "2029-01-01"),
                              (2, count["DocumentEntry"], 4, count["CountDate"])])
            self.assert_stock(client, 2, 2, item="I2")
            self.action(client, COUNTS, count, "Close")
            self.assertEqual(self.read(client, COUNTS, count)["DocumentStatus"], "cdsClosed")
            self.reject(client, POSTINGS, {"InventoryPostingLines": [source(other, 2)]})

            fresh = self.create(client, COUNTS, {"InventoryCountingLines": lines[:2]})
            posted = self.create(client, POSTINGS, {"InventoryPostingLines": [source(fresh, 2), source(fresh, 1)]})
            self.assertEqual(posted["CountDate"], fresh["CountDate"])
            self.assertEqual([line["BaseLine"] for line in posted["InventoryPostingLines"]], [2, 1])
            self.assertEqual(self.read(client, COUNTS, fresh)["DocumentStatus"], "cdsClosed")

        snapshot = self.state_dir.parent / "multi-counts.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", snapshot],
                       check=True, capture_output=True, timeout=20)
        with closing(sqlite3.connect(snapshot)) as db:
            self.assertEqual(db.execute("SELECT CountDate, CountTime FROM OIQR WHERE DocEntry = ?",
                                        (combined["DocumentEntry"],)).fetchone(), (None, None))
            self.assertEqual(db.execute("SELECT BaseEntry, BaseLine, CountDate FROM IQR1 WHERE DocEntry = ? ORDER BY DocLineNum",
                                        (combined["DocumentEntry"],)).fetchall(),
                             [(other["DocumentEntry"], 1, "2029-01-01"), (count["DocumentEntry"], 4, count["CountDate"])])

    def test_legacy_inventory_counts_keep_postings_and_unit_details(self):
        with running_server(self.state_dir) as url:
            self.master_data(self.login(url))

        with closing(sqlite3.connect(self.state_dir / "state.sqlite3")) as db:
            db.executescript("""
                PRAGMA foreign_keys = ON;
                DROP TABLE inventory_count_uoms;
                DROP TABLE inventory_posting_lines;
                DROP TABLE inventory_postings;
                DROP TABLE inventory_counting_lines;
                DROP TABLE inventory_countings;
                CREATE TABLE inventory_countings (
                    company TEXT, entry INTEGER, item_code TEXT, warehouse_code TEXT, book_quantity TEXT,
                    counted_quantity INTEGER, stock_revision INTEGER, closed INTEGER, count_date TEXT, count_time TEXT,
                    PRIMARY KEY (company, entry),
                    FOREIGN KEY (company, item_code) REFERENCES items (company, code)
                );
                CREATE TABLE inventory_postings (
                    company TEXT, entry INTEGER, base_entry INTEGER, PRIMARY KEY (company, entry),
                    FOREIGN KEY (company, base_entry) REFERENCES inventory_countings (company, entry)
                );
                CREATE TABLE inventory_count_uoms (
                    company TEXT, entry INTEGER, child_number INTEGER, uom_code TEXT,
                    uom_quantity INTEGER, inventory_quantity INTEGER, items_per_unit INTEGER,
                    PRIMARY KEY (company, entry, child_number),
                    FOREIGN KEY (company, entry) REFERENCES inventory_countings (company, entry)
                );
                INSERT INTO inventory_countings SELECT company, 4, 'I1', 'W1', '0', 0, 0, 1,
                    '2024-05-01', '01:02:03' FROM items WHERE code = 'I1';
                INSERT INTO inventory_postings SELECT company, 7, 4 FROM inventory_countings;
                INSERT INTO inventory_count_uoms SELECT company, 4, 0, 'EA', 0, 0, 1000000 FROM inventory_countings;
            """)

        with running_server(self.state_dir) as url:
            client = self.login(url)
            count = self.read(client, COUNTS, {"DocumentEntry": 4})
            posting = self.read(client, POSTINGS, {"DocumentEntry": 7})
            self.assertEqual(count["DocumentStatus"], "cdsClosed")
            self.assertEqual(posting["PostingDate"], "2024-05-01")
            self.assertEqual(posting["CountTime"], "01:02:03")
            line = posting["InventoryPostingLines"][0]
            self.assertEqual((line["BaseEntry"], line["BaseLine"], line["Variance"]), (4, 1, 0))
            self.assertEqual(line["InventoryPostingLineUoMs"],
                             count["InventoryCountingLines"][0]["InventoryCountingLineUoMs"])
            self.assertEqual(line["UoMCode"], "EA")
            self.assert_stock(client, 0)

    def test_batch_and_serial_allocations_follow_bin_transfers_and_counts(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            for warehouse, enabled in (("W1", "tYES"), ("W2", "tNO")):
                self.create(client, "Warehouses", {"WarehouseCode": warehouse, "WarehouseName": warehouse,
                                                   "EnableBinLocations": enabled})
            for item, management in (("B", "ManageBatchNumbers"), ("S", "ManageSerialNumbers")):
                self.create(client, "Items", {"ItemCode": item, "ItemName": item, management: "tYES"})
            bins = [self.create(client, "BinLocations", {"Warehouse": "W1", "BinCode": code})["AbsEntry"]
                    for code in ("W1-A", "W1-B")]

            def bin_row(index, quantity, **extra):
                return {"BinAbsEntry": bins[index], "Quantity": quantity, "SerialAndBatchNumbersBaseLine": 0, **extra}

            batch = {"ItemCode": "B", "WarehouseCode": "W1", "Quantity": 5,
                     "BatchNumbers": [{"BatchNumber": "LOT-01", "Quantity": 5, "ManufacturingDate": "2026-01-01"}],
                     "DocumentLinesBinAllocations": [bin_row(0, 3), bin_row(1, 2)]}
            serial = {"ItemCode": "S", "WarehouseCode": "W1", "Quantity": 1,
                      "SerialNumbers": [{"InternalSerialNumber": "SN-01"}], "DocumentLinesBinAllocations": [bin_row(0, 1)]}
            self.reject(client, ENTRIES, {"DocumentLines": [batch, {**serial, "DocumentLinesBinAllocations": [bin_row(1, 2)]}]})
            self.assertEqual(self.rows(client, "BatchNumberDetails"), [])
            self.create(client, ENTRIES, {"DocumentLines": [batch, serial]})
            self.reject(client, ENTRIES, {"DocumentLines": [serial]})
            found = self.rows(client, query("SerialNumberDetails", filter="ItemCode eq 'S'"))
            self.assertEqual([(row["SerialNumber"], row["SystemNumber"]) for row in found], [("SN-01", 1)])

            transfer = {"FromWarehouse": "W1", "ToWarehouse": "W1", "StockTransferLines": [
                {"ItemCode": "B", "Quantity": 2, "BatchNumbers": [{"BatchNumber": "LOT-01", "Quantity": 2}],
                 "StockTransferLinesBinAllocations": [bin_row(0, 2, BinActionType="batFromWarehouse"),
                                                      bin_row(1, 2, BinActionType="batToWarehouse")]}
            ]}
            moved = self.create(client, TRANSFERS, transfer)
            self.assertEqual(moved["StockTransferLines"][0]["BatchNumbers"][0]["SystemSerialNumber"], 1)
            self.reject(client, TRANSFERS, transfer)
            self.create(client, TRANSFERS, {"FromWarehouse": "W1", "ToWarehouse": "W2", "StockTransferLines": [
                {"ItemCode": "S", "Quantity": 1, "SerialNumbers": [{"SystemSerialNumber": 1}],
                 "StockTransferLinesBinAllocations": [bin_row(0, 1, BinActionType="batFromWarehouse")]},
            ]})
            self.assert_stock(client, 0, 1, item="S")
            self.assert_stock(client, 5, 0, item="B")

            count = self.create(client, COUNTS, {"InventoryCountingLines": [
                {"ItemCode": "B", "WarehouseCode": "W1", "BinEntry": bin_entry, "Counted": "tYES", "CountedQuantity": 2}
                for bin_entry in bins
            ]})
            self.assertEqual([line["InWarehouseQuantity"] for line in count["InventoryCountingLines"]], [1, 4])
            posting_lines = [
                {"BaseType": 1470000065, "BaseEntry": count["DocumentEntry"], "BaseLine": number,
                 "InventoryPostingBatchNumbers": [{"BatchNumber": "LOT-01", "Quantity": delta}]}
                for number, delta in enumerate((1, -2), start=1)
            ]
            self.reject(client, POSTINGS, {"InventoryPostingLines": [
                posting_lines[0], {**posting_lines[1], "InventoryPostingBatchNumbers": [
                    {"BatchNumber": "LOT-01", "Quantity": -5}, {"BatchNumber": "EXTRA", "Quantity": 3},
                ]},
            ]})
            self.assert_stock(client, 5, 0, item="B")
            self.assertEqual(self.read(client, COUNTS, count), count)
            posted = self.create(client, POSTINGS, {"InventoryPostingLines": posting_lines})
            self.assertEqual([line["BinEntry"] for line in posted["InventoryPostingLines"]], bins)
            self.assert_stock(client, 4, 0, item="B")

            observed = self.create(client, COUNTS, {"InventoryCountingLines": [
                {"ItemCode": "S", "WarehouseCode": "W2", "Counted": "tYES", "CountedQuantity": 1,
                 "InventoryCountingSerialNumbers": [{"InternalSerialNumber": "SN-02"}]},
            ]})
            self.assertEqual(self.rows(client, query("SerialNumberDetails", select="SerialNumber")),
                             [{"SerialNumber": "SN-01"}])
            reconciled = self.create(client, POSTINGS, self.posting_payload(observed))
            self.assertEqual(reconciled["InventoryPostingLines"][0]["Variance"], 0)
            self.assertEqual({(row["InternalSerialNumber"], row["Quantity"]) for row in
                              reconciled["InventoryPostingLines"][0]["InventoryPostingSerialNumbers"]},
                             {("SN-01", -1), ("SN-02", 1)})
            self.assert_stock(client, 0, 1, item="S")

        output = self.state_dir.parent / "allocation.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", output],
                       check=True, capture_output=True, timeout=20)
        with closing(sqlite3.connect(output)) as db:
            self.assertEqual(db.execute("""
                SELECT OBIN.BinCode, OBTN.DistNumber, OBBQ.OnHandQty, OIBQ.OnHandQty FROM OBBQ
                JOIN OBIN ON OBIN.AbsEntry = OBBQ.BinAbs JOIN OBTN ON OBTN.AbsEntry = OBBQ.SnBMDAbs
                JOIN OIBQ USING (ItemCode, BinAbs) ORDER BY OBIN.BinCode
            """).fetchall(), [("W1-A", "LOT-01", 2, 2), ("W1-B", "LOT-01", 2, 2)])
            self.assertEqual(db.execute("""
                SELECT OITL.DocType, OITL.LocCode, OBTL.Quantity FROM OITL
                JOIN ITL1 USING (LogEntry) JOIN OBTL ON OBTL.ITLEntry = OITL.LogEntry
                WHERE ITL1.MdAbsEntry = (SELECT AbsEntry FROM OBTN) ORDER BY OBTL.AbsEntry
            """).fetchall(), [(59, "W1", 3), (59, "W1", 2), (67, "W1", -2), (67, "W1", 2),
                              (10000071, "W1", -2), (10000071, "W1", 1)])
            self.assertEqual(db.execute("""SELECT DistNumber, WhsCode, OSRQ.Quantity FROM OSRQ
                                          JOIN OSRN ON OSRN.AbsEntry = OSRQ.MdAbsEntry
                                          ORDER BY DistNumber, WhsCode""").fetchall(),
                             [("SN-01", "W1", 0), ("SN-01", "W2", 0), ("SN-02", "W2", 1)])

    def test_default_bin_and_receipt_cancellation_preserve_allocated_stock(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.create(client, "BusinessPartners", {"CardCode": "V1", "CardName": "Supplier", "CardType": "cSupplier"})
            self.create(client, "Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Store", "EnableBinLocations": "tYES"})
            self.create(client, "Items", {"ItemCode": "I1", "ItemName": "Item", "ManageBatchNumbers": "tYES"})
            self.create(client, "Items", {"ItemCode": "I2", "ItemName": "Product"})
            self.reject(client, "ProductTrees", {"TreeCode": "I2", "TreeType": "iProductionTree", "ProductTreeLines": [
                {"ItemCode": "I1", "Quantity": 1, "IssueMethod": "im_Backflush"},
            ]})
            first, second = [self.create(client, "BinLocations", {"Warehouse": "W1", "BinCode": code})["AbsEntry"]
                             for code in ("W1-A", "W1-B")]
            self.response(client, 204, "Warehouses('W1')", method="PATCH",
                          payload={"DefaultBin": first, "DefaultBinEnforced": "tYES"})
            order = self.order(client, quantity=4)
            line = {"BaseType": 22, "BaseEntry": order["DocEntry"], "BaseLine": 0, "Quantity": 4,
                    "BatchNumbers": [{"BatchNumber": "A", "Quantity": 4}]}
            self.reject(client, RECEIPTS, {"CardCode": "V1", "DocumentLines": [
                {**line, "DocumentLinesBinAllocations": [{"BinAbsEntry": second, "Quantity": 4,
                                                         "SerialAndBatchNumbersBaseLine": 0}]},
            ]})
            receipt = self.create(client, RECEIPTS, {"CardCode": "V1", "DocumentLines": [line]})
            self.assertEqual(receipt["DocumentLines"][0]["DocumentLinesBinAllocations"][0]["BinAbsEntry"], first)
            self.response(client, 204, "Warehouses('W1')", method="PATCH",
                          payload={"DefaultBin": second, "DefaultBinEnforced": "tNO"})
            self.action(client, RECEIPTS, receipt, "Cancel")
            self.assert_stock(client, 0)
            reversal = next(row for row in self.rows(client, RECEIPTS) if row["DocEntry"] != receipt["DocEntry"])
            self.assertEqual(reversal["DocumentLines"][0]["DocumentLinesBinAllocations"][0]["BinAbsEntry"], first)
            self.assertEqual(self.read(client, ORDERS, order)["DocumentLines"][0]["RemainingOpenQuantity"], 4)

    def test_cutoff_is_persistent_and_scoped_to_item_and_warehouse(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            stale = self.create(client, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=3))
            receipt = self.receipt(client, self.order(client), 1)
            self.reject(client, POSTINGS, self.posting_payload(stale))
            self.movement(client, EXITS, 1)
            self.assert_stock(client, 0)

        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.assertEqual(self.read(client, COUNTS, stale), stale)
            self.assertEqual(self.read(client, RECEIPTS, receipt), receipt)
            self.reject(client, POSTINGS, self.posting_payload(stale))
            self.assertEqual(self.rows(client, POSTINGS), [])
            self.action(client, COUNTS, stale, "Close", {})
            unchanged_balance = self.create(
                client, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=3),
            )
            self.movement(client, ENTRIES, 1)
            self.movement(client, EXITS, 1)
            self.assert_stock(client, 0)
            self.reject(client, POSTINGS, self.posting_payload(unchanged_balance))
            self.action(client, COUNTS, unchanged_balance, "Close")
            fresh = self.create(client, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=3))
            self.movement(client, ENTRIES, 1, warehouse="W2")
            self.movement(client, ENTRIES, 2, item="I2")
            self.reject(client, ENTRIES, {"DocumentLines": [self.line(1), self.line(1, item="MISSING")]})
            posting = self.create(client, POSTINGS, self.posting_payload(fresh))
            self.assertEqual(posting["InventoryPostingLines"][0]["Variance"], 3)
            self.assert_stock(client, 3, 1)
            self.assert_stock(client, 2, item="I2")

    def test_order_and_receipt_actions_and_reversal_persist(self):
        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.master_data(client)
            cancelled_order = self.order(client)
            path = f"{ORDERS}({cancelled_order['DocEntry']})/Cancel"
            self.reject(client, path, {"Reason": "unexpected"})
            self.assert_order_state(client, cancelled_order, OPEN, 10)
            self.action(client, ORDERS, cancelled_order, "Cancel", {})
            self.assert_order_state(client, cancelled_order, CLOSED, 0, cancelled="tYES")
            self.reject(client, f"{ORDERS}({cancelled_order['DocEntry']})/Close")
            self.assert_stock(client, 0)

            closed_order = self.order(client)
            closed_receipt = self.receipt(client, closed_order, 2)
            self.reject(client, f"{ORDERS}({closed_order['DocEntry']})/Cancel")
            self.action(client, ORDERS, closed_order, "Close")
            self.assert_order_state(client, closed_order, CLOSED, 0)
            self.assert_stock(client, 2)
            self.action(client, RECEIPTS, closed_receipt, "Cancel")
            self.assert_order_state(client, closed_order, CLOSED, 0)
            self.assert_stock(client, 0)

            reopened_order = self.order(client, 4)
            original = self.receipt(client, reopened_order, 4)
            self.assert_order_state(client, reopened_order, CLOSED, 0)
            self.movement(client, EXITS, 1)
            self.reject(client, f"{RECEIPTS}({original['DocEntry']})/Cancel")
            self.assertEqual(self.read(client, RECEIPTS, original), original)
            self.assert_order_state(client, reopened_order, CLOSED, 0)
            self.assertEqual(len(self.rows(client, RECEIPTS)), 3)
            self.assert_stock(client, 3)
            self.movement(client, ENTRIES, 1)
            self.action(client, RECEIPTS, original, "Cancel", {})
            self.assert_stock(client, 0)
            self.assert_order_state(client, reopened_order, OPEN, 4)
            post_cancel = self.read(client, RECEIPTS, original)
            self.assertEqual(post_cancel["Cancelled"], "tYES")
            self.assertEqual(post_cancel["CancelStatus"], "csYes")
            self.assertEqual(post_cancel["DocumentStatus"], CLOSED)
            self.assertEqual(post_cancel["DocumentLines"], original["DocumentLines"])
            cancellation, = [
                row for row in self.rows(client, RECEIPTS)
                if row["DocumentLines"][0]["BaseType"] == 20
                and row["DocumentLines"][0]["BaseEntry"] == original["DocEntry"]
            ]
            self.assertEqual(cancellation["Cancelled"], "tYES")
            self.assertEqual(cancellation["CancelStatus"], "csCancellation")
            self.assertEqual(cancellation["DocumentStatus"], CLOSED)
            self.assertEqual(cancellation["CardCode"], "V1")
            self.assertEqual(cancellation["DocumentLines"], [{
                "BaseType": 20, "BaseEntry": original["DocEntry"], "BaseLine": 0, "LineNum": 0,
                **self.line(4),
            }])
            self.reject(client, f"{RECEIPTS}({cancellation['DocEntry']})/Cancel")
            self.reject(client, RETURNS, self.return_payload(original, 1))
            self.reject(client, RETURNS, self.return_payload(cancellation, 1))

        with running_server(self.state_dir) as url:
            client = self.login(url)
            self.assert_order_state(client, reopened_order, OPEN, 4)
            self.assert_order_state(client, closed_order, CLOSED, 0)
            self.assert_order_state(client, cancelled_order, CLOSED, 0, cancelled="tYES")
            self.assertEqual(self.read(client, RECEIPTS, original), post_cancel)
            self.assertEqual(self.read(client, RECEIPTS, cancellation), cancellation)
            self.assert_stock(client, 0)

    def test_discovery_queries_permissions_and_company_scope(self):
        self.configure("add-user", READER, "--role", "reader")
        self.configure("add-user", OTHER, "--role", "writer")
        with running_server(self.state_dir) as url:
            anonymous = ServiceClient(url, self.state_dir)
            for entity in NEW_ENTITIES:
                self.response(anonymous, 401, entity)
                self.response(anonymous, 401, f"{entity}(1)")
                self.reject(anonymous, entity, {}, status=401)

            writer = self.login(url)
            names = {entry["name"] for entry in self.response(writer, 200, "")["value"]}
            self.assertTrue(NEW_ENTITIES.keys() <= names)
            metadata = ET.fromstring(self.response(writer, 200, "$metadata"))
            sets = {node.get("Name"): node for node in metadata.findall(".//{*}EntitySet")}
            types = {node.get("Name"): node for node in metadata.findall(".//{*}EntityType")}
            for entity, (key, lines) in NEW_ENTITIES.items():
                self.assertEqual(self.rows(writer, entity), [])
                entity_type = types[sets[entity].attrib["EntityType"].rsplit(".", 1)[-1]]
                hierarchy = list(metadata_type_hierarchy(entity_type, types))
                self.assertEqual([
                    ref.get("Name") for node in hierarchy for ref in node.findall("{*}Key/{*}PropertyRef")
                ], [key])
                collection, = [
                    field for node in hierarchy for field in node.findall(f"{{*}}Property[@Name='{lines}']")
                ]
                self.assertTrue(collection.get("Type").startswith("Collection("))
            self.assertEqual({
                (action.get("Name"), action.find("{*}Parameter").get("Type"))
                for action in metadata.findall(".//{*}Action[@IsBound='true']")
            }, {
                ("Close", sets[ORDERS].get("EntityType")),
                ("Cancel", sets[ORDERS].get("EntityType")),
                ("Cancel", sets[RECEIPTS].get("EntityType")),
                ("Close", sets[COUNTS].get("EntityType")),
                ("Cancel", sets["Returns"].get("EntityType")),
                ("Close", sets["ReturnRequest"].get("EntityType")),
                ("Reopen", sets["ReturnRequest"].get("EntityType")),
                ("Cancel", sets["IncomingPayments"].get("EntityType")),
                ("CancelbyCurrentSystemDate", sets["IncomingPayments"].get("EntityType")),
                ("CloseLandedCost", sets["LandedCosts"].get("EntityType")),
                ("CancelLandedCost", sets["LandedCosts"].get("EntityType")),
            })

            self.master_data(writer)
            order = self.order(writer)
            receipt = self.receipt(writer, order, 2)
            self.movement(writer, ENTRIES, 1)
            self.movement(writer, EXITS, 1)
            self.create(writer, TRANSFERS, {
                "FromWarehouse": "W1", "ToWarehouse": "W2",
                "StockTransferLines": [{"ItemCode": "I1", "Quantity": 1}],
            })
            self.create(writer, RETURNS, self.return_payload(receipt, 1))
            count = self.create(writer, COUNTS, self.count_payload(Counted="tYES", CountedQuantity=1))
            self.create(writer, POSTINGS, self.posting_payload(count))
            self.movement(writer, ENTRIES, 1)

            reader = self.login(url, READER)
            other = self.login(url, OTHER)
            all_documents = {}
            for entity, (key, lines) in NEW_ENTITIES.items():
                with self.subTest(entity=entity):
                    all_documents[entity] = self.rows(reader, entity)
                    first = all_documents[entity][0]
                    identifier = first[key]
                    projection = {lines: first[lines]}
                    selected = self.rows(reader, query(
                        entity, select=lines, filter=f"{key} eq {identifier}",
                        orderby=f"{key} desc", skip=0, top=1,
                    ))
                    self.assertEqual(selected, [projection])
                    keyed = self.fields(self.response(reader, 200, query(f"{entity}({identifier})", select=lines)))
                    self.assertEqual(keyed, projection)
                    self.assertEqual(self.rows(other, entity), [])
                    self.response(other, 404, f"{entity}({identifier})")
                    self.reject(reader, entity, {}, status=403)
                    self.assertEqual(self.rows(writer, entity), all_documents[entity])
                    self.response(reader, 400, query(entity, orderby=lines))
            descending = self.rows(reader, query(ENTRIES, orderby="DocEntry desc", skip=1, top=1))
            self.assertEqual(descending, all_documents[ENTRIES][:1])
            for path in (
                f"{ORDERS}({order['DocEntry']})/Close", f"{ORDERS}({order['DocEntry']})/Cancel",
                f"{RECEIPTS}({receipt['DocEntry']})/Cancel", f"{COUNTS}({count['DocumentEntry']})/Close",
            ):
                self.reject(reader, path, {}, status=403)
            self.assert_order_state(writer, order, OPEN, 8)
            self.assert_stock(writer, 2, 1)

        with running_server(self.state_dir) as url:
            reader = self.login(url, READER)
            for entity, expected in all_documents.items():
                self.assertEqual(self.rows(reader, entity), expected)
            self.assert_stock(reader, 2, 1)
