"""Exercise units of measure through the Service Layer and migrated local state."""

import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from b1emu_lib.movements import MOVEMENT_SCHEMA
from b1emu_lib.state import _SCHEMA, StateError, Store
from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server
from test_phase2 import query


UNITS = "UnitOfMeasurements"
GROUPS = "UnitOfMeasurementGroups"
ENTRIES = "InventoryGenEntries"
EXITS = "InventoryGenExits"
TRANSFERS = "StockTransfers"


class InventoryUoM(unittest.TestCase):
    def test_trade_units_survive_partial_copy_reversal_and_changed_defaults(self):
        with tempfile.TemporaryDirectory(prefix="b1emu-uom-trade-") as directory:
            state_dir = Path(directory) / "state"
            subprocess.run([CLI, "init", "--state-dir", state_dir, "--company", CREDENTIALS["CompanyDB"],
                            "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                           check=True, capture_output=True, timeout=20)
            with running_server(state_dir) as url:
                client = ServiceClient(url, state_dir)
                self.response(client, 200, "Login", method="POST", payload=CREDENTIALS)
                tonne = self.create(client, UNITS, {"Code": "T", "Name": "Tonne"})["AbsEntry"]
                lot = self.create(client, UNITS, {"Code": "LOT", "Name": "Lot"})["AbsEntry"]
                group = self.create(client, GROUPS, {
                    "Code": "MAT", "Name": "Material", "BaseUoM": tonne,
                    "UoMGroupDefinitionCollection": [{"AlternateUoM": lot, "AlternateQuantity": 3, "BaseQuantity": 1}],
                })["AbsEntry"]
                self.create(client, "Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Main"})
                self.create(client, "Items", {"ItemCode": "I", "ItemName": "Material", "UoMGroupEntry": group,
                                              "DefaultPurchasingUoMEntry": lot, "DefaultSalesUoMEntry": tonne})
                for partner, kind in (("V", "cSupplier"), ("C", "cCustomer")):
                    self.create(client, "BusinessPartners", {"CardCode": partner, "CardName": partner, "CardType": kind})

                def post(entity, partner, *lines):
                    return self.create(client, entity, {"CardCode": partner, "DocumentLines": list(lines)})

                def base(document_type, row, **fields):
                    return {"BaseType": document_type, "BaseEntry": row["DocEntry"], "BaseLine": 0, **fields}

                def stock():
                    item = self.response(client, 200, "Items('I')")
                    return item["ItemWarehouseInfoCollection"][0]["InStock"]

                po = post("PurchaseOrders", "V", self.line(3))
                self.assertEqual(po["DocumentLines"][0]["UoMCode"], "LOT")
                self.assertEqual(po["DocumentLines"][0]["RemainingOpenInventoryQuantity"], 1)
                self.response(client, 204, "Items('I')", method="PATCH", payload={"DefaultPurchasingUoMEntry": tonne})
                self.response(client, 400, "PurchaseDeliveryNotes", method="POST", payload={
                    "CardCode": "V", "DocumentLines": [base(22, po, Quantity=1, UoMEntry=tonne)],
                })
                receipts = [post("PurchaseDeliveryNotes", "V", base(22, po, Quantity=1)) for _ in range(3)]
                self.assertEqual([row["DocumentLines"][0]["InventoryQuantity"] for row in receipts],
                                 [0.333333, 0.333334, 0.333333])
                self.assertEqual(stock(), 1)
                self.response(client, 204, f"PurchaseDeliveryNotes({receipts[1]['DocEntry']})/Cancel", method="POST")
                restored = self.response(client, 200, f"PurchaseOrders({po['DocEntry']})")["DocumentLines"][0]
                self.assertEqual((restored["RemainingOpenQuantity"], restored["RemainingOpenInventoryQuantity"]),
                                 (1, 0.333334))
                reversal = self.response(client, 200, "PurchaseDeliveryNotes(4)")["DocumentLines"][0]
                self.assertEqual((reversal["UoMCode"], reversal["InventoryQuantity"]), ("LOT", 0.333334))
                self.assertEqual(stock(), 0.666666)
                direct_ap = post("PurchaseInvoices", "V", base(22, po))
                self.assertEqual(direct_ap["DocumentLines"][0]["InventoryQuantity"], 0.333334)
                self.assertEqual(stock(), 1)
                ap = post("PurchaseInvoices", "V", base(20, receipts[0]))
                self.assertEqual(ap["DocumentLines"][0]["UoMCode"], "LOT")
                self.assertEqual(stock(), 1)
                post("PurchaseCreditNotes", "V", base(18, ap))
                self.assertEqual(stock(), 0.666667)

                first_order = post("Orders", "C", self.line("0.25"))
                self.assertEqual(first_order["DocumentLines"][0]["UoMCode"], "T")
                other_order = post("Orders", "C", self.line("0.75", UoMCode="LOT"))
                ship = post("DeliveryNotes", "C", base(17, first_order))
                mixed_invoice = post("Invoices", "C", base(15, ship), base(17, other_order))
                self.assertEqual([(line["UoMCode"], line["InventoryQuantity"]) for line in mixed_invoice["DocumentLines"]],
                                 [("T", 0.25), ("LOT", 0.25)])
                self.assertEqual(stock(), 0.166667)

            with running_server(state_dir) as url:
                client = ServiceClient(url, state_dir)
                self.response(client, 200, "Login", method="POST", payload=CREDENTIALS)
                self.assertEqual(self.response(client, 200, "Invoices(1)")["DocumentLines"], mixed_invoice["DocumentLines"])

            snapshot = Path(directory) / "report.sqlite3"
            subprocess.run([CLI, "export", "--state-dir", state_dir, "--format", "sqlite", "--output", snapshot],
                           check=True, capture_output=True, timeout=20)
            with closing(sqlite3.connect(snapshot)) as db:
                self.assertEqual(db.execute("SELECT UomCode, Quantity, InvQty FROM INV1 ORDER BY LineNum").fetchall(),
                                 [("T", 0.25, 0.25), ("LOT", 0.75, 0.25)])
                self.assertEqual(db.execute("SELECT Quantity, InvQty, OpenInvQty FROM POR1").fetchall(), [(3, 1, 0)])

    def test_http_master_assignment_movements_and_queries(self):
        with tempfile.TemporaryDirectory(prefix="b1emu-uom-") as directory:
            state_dir = Path(directory) / "state"
            subprocess.run(
                [CLI, "init", "--state-dir", state_dir, "--company", CREDENTIALS["CompanyDB"],
                 "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                check=True, capture_output=True, text=True, timeout=20,
            )
            with running_server(state_dir) as url:
                client = ServiceClient(url, state_dir)
                self.response(client, 200, "Login", method="POST", payload=CREDENTIALS)
                each = self.create(client, UNITS, {"Code": "EA", "Name": "Each"})["AbsEntry"]
                carton = self.create(client, UNITS, {"Code": "CT", "Name": "Carton"})["AbsEntry"]
                bundle = self.create(client, UNITS, {"Code": "BD", "Name": "Bundle"})["AbsEntry"]
                group = self.create(client, GROUPS, {
                    "Code": "PACK", "Name": "Packaging", "BaseUoM": each,
                    "UoMGroupDefinitionCollection": [
                        {"AlternateUoM": carton, "AlternateQuantity": 2, "BaseQuantity": 25},
                        {"AlternateUoM": bundle, "AlternateQuantity": 3, "BaseQuantity": 1},
                    ],
                })
                self.assertEqual(group["UoMGroupDefinitionCollection"][0], {
                    "AlternateUoM": each, "AlternateQuantity": 1, "BaseQuantity": 1,
                    "UdfFactor": -1, "WeightFactor": 0,
                })
                rows = self.response(client, 200, query(
                    UNITS, select="AbsEntry,Code", filter="Code eq 'CT'",
                ))
                self.assertEqual(rows["value"], [{"AbsEntry": carton, "Code": "CT"}])
                self.assertEqual(self.response(client, 200, f"{GROUPS}({group['AbsEntry']})")["BaseUoM"], each)
                for warehouse in ("W1", "W2"):
                    self.create(client, "Warehouses", {"WarehouseCode": warehouse, "WarehouseName": warehouse})
                self.create(client, "Items", {"ItemCode": "I", "ItemName": "Configured"})
                self.create(client, "Items", {"ItemCode": "M", "ItemName": "Manual"})
                self.response(client, 204, "Items('I')", method="PATCH", payload={
                    "UoMGroupEntry": group["AbsEntry"], "DefaultSalesUoMEntry": carton,
                })
                item = self.response(client, 200, "Items('I')")
                self.assertEqual(item["InventoryUoMEntry"], each)
                self.assertEqual(item["DefaultPurchasingUoMEntry"], each)
                self.assertEqual(item["DefaultSalesUoMEntry"], carton)
                rows = self.response(client, 200, query("Items", filter="UoMGroupEntry eq null", select="ItemCode"))
                self.assertEqual(rows["value"], [{"ItemCode": "M"}])

                receipt = self.create(client, ENTRIES, {"DocumentLines": [
                    self.line("1.2", UoMEntry=carton, UoMCode="CT"),
                    self.line(3, UoMEntry=bundle),
                    self.line(1, UseBaseUnits="tYES"),
                ]})
                self.assertEqual(receipt["DocumentLines"][0], {
                    **self.line(1.2, UoMEntry=carton, UoMCode="CT", UseBaseUnits="tNO"),
                    "LineNum": 0, "InventoryQuantity": 15, "UnitsOfMeasurment": 12.5,
                })
                self.assertEqual(receipt["DocumentLines"][1]["InventoryQuantity"], 1)
                self.assertEqual(receipt["DocumentLines"][1]["UnitsOfMeasurment"], 0.333333)
                self.assertEqual(receipt["DocumentLines"][2]["UoMEntry"], each)
                self.response(client, 400, EXITS, method="POST", payload={
                    "DocumentLines": [self.line(1), self.line(2, UoMEntry=carton)],
                })
                self.assertEqual(self.response(client, 200, EXITS)["value"], [])
                moved = self.create(client, TRANSFERS, {
                    "FromWarehouse": "W1", "ToWarehouse": "W2",
                    "StockTransferLines": [{"ItemCode": "I", "Quantity": "0.8", "UoMCode": "CT"}],
                })
                self.assertEqual(moved["StockTransferLines"][0]["InventoryQuantity"], 10)
                issue = self.create(client, EXITS, {"DocumentLines": [self.line("0.5", UoMEntry=carton)]})
                self.assertEqual(issue["DocumentLines"][0]["InventoryQuantity"], 6.25)
                item = self.response(client, 200, "Items('I')")
                self.assertEqual(item["ItemWarehouseInfoCollection"], [
                    {"WarehouseCode": "W1", "InStock": 0.75}, {"WarehouseCode": "W2", "InStock": 10},
                ])
                self.response(client, 400, "Items('I')", method="PATCH", payload={"InventoryUoMEntry": carton})
                self.response(client, 204, "Items('I')", method="PATCH", payload={"DefaultSalesUoMEntry": bundle})
                saved = self.response(client, 200, f"{ENTRIES}({receipt['DocEntry']})")
                self.assertEqual(saved["DocumentLines"], receipt["DocumentLines"])

    def test_validation_and_non_base_inventory_unit(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        each = store.create("A", UNITS, {"Code": "EA", "Name": "Each"})["AbsEntry"]
        box = store.create("A", UNITS, {"Code": "BOX", "Name": "Box"})["AbsEntry"]
        stray = store.create("A", UNITS, {"Code": "STRAY", "Name": "Another unit"})["AbsEntry"]
        rule = {"AlternateUoM": box, "AlternateQuantity": 1, "BaseQuantity": 4}
        group = {"Code": "A", "Name": "Packaging", "BaseUoM": each, "UoMGroupDefinitionCollection": [rule]}
        for changed in (
            {"BaseUoM": 99},
            {"UoMGroupDefinitionCollection": [rule, rule]},
            {"UoMGroupDefinitionCollection": [{**rule, "BaseQuantity": "0.0000001"}]},
            {"UoMGroupDefinitionCollection": [{**rule, "BaseQuantity": 0}]},
            {"UoMGroupDefinitionCollection": [{**rule, "AlternateUoM": each}]},
        ):
            with self.subTest(changed=changed), self.assertRaises(StateError):
                store.create("A", GROUPS, {**group, **changed})
        with self.assertRaises(StateError):
            store.create("B", GROUPS, group)
        entry = store.create("A", GROUPS, group)["AbsEntry"]
        for inventory_unit in (stray, False):
            with self.subTest(inventory_unit=inventory_unit), self.assertRaises(StateError):
                store.create("A", "Items", {
                    "ItemCode": "I", "ItemName": "Configured", "UoMGroupEntry": entry,
                    "InventoryUoMEntry": inventory_unit,
                })
        store.create("A", "Items", {
            "ItemCode": "I", "ItemName": "Configured", "UoMGroupEntry": entry, "InventoryUoMEntry": box,
        })
        store.create("A", "Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Warehouse"})
        for selector in ({"UoMEntry": stray}, {"UoMEntry": box, "UoMCode": "EA"}, {"UoMEntry": each, "UseBaseUnits": "tYES"}):
            with self.subTest(selector=selector), self.assertRaises(StateError):
                store.create("A", ENTRIES, {"DocumentLines": [self.line(1, **selector)]})
        self.assertEqual(store.list("A", ENTRIES), [])
        receipt = store.create("A", ENTRIES, {"DocumentLines": [self.line(10, UoMCode="EA"), self.line(1)]})
        self.assertEqual(receipt["DocEntry"], 1)
        self.assertEqual([line["InventoryQuantity"] for line in receipt["DocumentLines"]], [2.5, 1])
        self.assertEqual(store.get("A", "Items", "I")["ItemWarehouseInfoCollection"][0]["InStock"], 3.5)

    def test_legacy_balance_and_pending_order_keep_their_quantity_basis(self):
        with tempfile.TemporaryDirectory(prefix="b1emu-old-uom-") as directory:
            db_path = Path(directory) / "legacy.sqlite"
            db = sqlite3.connect(db_path)
            with db:
                db.executescript(_SCHEMA + MOVEMENT_SCHEMA)
                db.execute("INSERT INTO items VALUES ('A', 'I', 'Item')")
                db.execute("INSERT INTO warehouses VALUES ('A', 'W1', 'Warehouse')")
                db.execute("INSERT INTO inventory VALUES ('A', 'I', 'W1', '1000000')")
                db.execute(
                    "INSERT INTO inventory_gen_entries VALUES ('A', 1, '2024-01-01', '2024-01-01', '10:00:00')"
                )
                db.execute("INSERT INTO inventory_gen_entries_lines VALUES ('A', 1, 0, 'I', 'W1', 1000000)")
            db.close()

            store = Store(db_path)
            self.addCleanup(store.close)
            each = store.create("A", UNITS, {"Code": "EA", "Name": "Each"})["AbsEntry"]
            group = store.create("A", GROUPS, {"Code": "A", "Name": "Groups", "BaseUoM": each})["AbsEntry"]
            with self.assertRaises(StateError):
                store.patch("A", "Items", "I", {"UoMGroupEntry": group})
            self.assertEqual(store.get("A", ENTRIES, 1)["DocumentLines"], [{"LineNum": 0, **self.line(1)}])
            self.assertEqual(store.get("A", "Items", "I")["ItemWarehouseInfoCollection"][0]["InStock"], 1)

            store.create("A", "Items", {"ItemCode": "P", "ItemName": "Pending"})
            store.create("A", "BusinessPartners", {"CardCode": "V", "CardName": "Vendor", "CardType": "cSupplier"})
            store.create("A", "PurchaseOrders", {
                "CardCode": "V", "DocumentLines": [self.line(2, ItemCode="P")],
            })
            with self.assertRaises(StateError):
                store.patch("A", "Items", "P", {"UoMGroupEntry": group})

    @staticmethod
    def line(quantity, **fields):
        return {"ItemCode": "I", "WarehouseCode": "W1", "Quantity": quantity, **fields}

    def response(self, client, expected, path, **kwargs):
        status, body, _ = client.request(path, **kwargs)
        self.assertEqual(status, expected, f"{path}: {body}")
        return body

    def create(self, client, entity, payload):
        return self.response(client, 201, entity, method="POST", payload=payload)
