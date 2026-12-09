"""Acceptance tests for alternate delivery over the shared business state."""

import csv
import hashlib
import io
import json
import sqlite3
import subprocess
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from b1emu_lib.reporting import _CONTRACTS
from b1emu_lib.state import Store
from test_phase1 import CLI


class ReportingTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="b1emu-reporting-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.run_cli("init", "--company", "PLANT")
        self.run_cli("add-user", "--company", "OTHER", "--username", "reader", "--role", "reader")

    def run_cli(self, command, *args, succeeds=True):
        result = subprocess.run(
            [CLI, command, "--state-dir", self.state, *args], capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode == 0, succeeds, result.stdout + result.stderr)
        return result

    def deliver(self, filename, *args, succeeds=True):
        path = self.root / filename
        self.run_cli("export", "--output", path, *args, succeeds=succeeds)
        return path

    def read_table(self, path, table):
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            entry = manifest["tables"][table]
            content = archive.read(entry["file"])
            self.assertEqual(hashlib.sha256(content).hexdigest(), entry["sha256"])
            if manifest["format"] == "csv":
                records = list(csv.DictReader(io.StringIO(content.decode(), newline="")))
            else:
                records = [json.loads(row) for row in content.splitlines()]
            self.assertEqual(len(records), entry["rows"])
            return manifest, records

    def setup_order(self, store):
        for company, item in (("PLANT", "I1"), ("OTHER", "FOREIGN")):
            store.create(company, "BusinessPartners", {
                "CardCode": "V1", "CardName": "Fournisseur d'Ouest, नेपाल", "CardType": "cSupplier",
            })
            store.create(company, "Items", {"ItemCode": item, "ItemName": "Cement"})
            for warehouse in ("W1", "W2"):
                store.create(company, "Warehouses", {"WarehouseCode": warehouse, "WarehouseName": warehouse})
        order = store.create("PLANT", "PurchaseOrders", {"CardCode": "V1", "DocumentLines": [
            {"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": "10.125"},
        ]})
        return order["DocEntry"]

    def test_empty_snapshot_and_immutable_delivery(self):
        snapshot = self.deliver("first.zip", "--format", "csv")
        with zipfile.ZipFile(snapshot) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(manifest["mode"], "snapshot")
        for table in manifest["tables"]:
            self.assertEqual(self.read_table(snapshot, table)[1], [], table)
        original = snapshot.read_bytes()
        self.deliver("first.zip", "--format", "jsonl", succeeds=False)
        self.assertEqual(snapshot.read_bytes(), original)
        self.assertFalse((self.state / "state.sqlite3").exists())

    def test_v1_baseline_reports_new_bom_rows_as_upserts(self):
        snapshot = self.deliver("snapshot.zip", "--format", "jsonl")
        previous = self.root / "v1.zip"
        with zipfile.ZipFile(snapshot) as source, zipfile.ZipFile(previous, "w") as destination:
            manifest = json.loads(source.read("manifest.json"))
            manifest["contract"] = "b1emu-reporting-v1"
            manifest["tables"] = {name: manifest["tables"][name] for name in _CONTRACTS[manifest["contract"]]}
            destination.writestr("manifest.json", json.dumps(manifest))
            for entry in manifest["tables"].values():
                destination.writestr(entry["file"], source.read(entry["file"]))

        with closing(Store(self.state / "state.sqlite3")) as store:
            for code in ("FG", "INPUT"):
                store.create("PLANT", "Items", {"ItemCode": code, "ItemName": code})
            store.create("PLANT", "ProductTrees", {
                "TreeCode": "FG", "TreeType": "iProductionTree",
                "ProductTreeLines": [{"ItemCode": "INPUT", "Quantity": 2}],
            })
        changes = self.deliver("changes.zip", "--format", "jsonl", "--base", previous)
        current, rows = self.read_table(changes, "ITT1")
        self.assertEqual(current["contract"], "b1emu-reporting-v17")
        self.assertEqual(current["base_id"], manifest["id"])
        self.assertEqual(rows, [{"Operation": "upsert", "Father": "FG", "ChildNum": 0, "Code": "INPUT",
                                 "Quantity": 2, "Warehouse": None, "IssueMthd": "M", "Uom": None, "AddQuantit": None}])

    def test_units_and_stock_credit_are_exported_with_v2_baseline_compatibility(self):
        with closing(Store(self.state / "state.sqlite3")) as store:
            self.setup_order(store)
            store.create("PLANT", "InventoryGenEntries", {"DocumentLines": [
                {"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": 1},
            ]})
            baseline = self.deliver("before.zip", "--format", "jsonl")
            old_contract = "b1emu-reporting-v2"
            old_schema = _CONTRACTS[old_contract]
            previous = self.root / "v2.zip"
            with zipfile.ZipFile(baseline) as source, zipfile.ZipFile(previous, "w") as destination:
                manifest = json.loads(source.read("manifest.json"))
                manifest["contract"] = old_contract
                manifest["tables"] = {name: manifest["tables"][name] for name in old_schema}
                for name, entry in manifest["tables"].items():
                    content = b"".join(
                        json.dumps({column: row[column] for column in old_schema[name].columns}).encode() + b"\n"
                        for row in (json.loads(line) for line in source.read(entry["file"]).splitlines())
                    )
                    entry["sha256"] = hashlib.sha256(content).hexdigest()
                    destination.writestr(entry["file"], content)
                destination.writestr("manifest.json", json.dumps(manifest))

            tonne, bag = [store.create("PLANT", "UnitOfMeasurements", {"Code": code, "Name": code})["AbsEntry"]
                          for code in ("T", "BAG")]
            group = store.create("PLANT", "UnitOfMeasurementGroups", {
                "Code": "CEMENT", "Name": "Cement", "BaseUoM": tonne,
                "UoMGroupDefinitionCollection": [{"AlternateUoM": bag, "AlternateQuantity": 20, "BaseQuantity": 1}],
            })["AbsEntry"]
            store.create("PLANT", "Items", {"ItemCode": "CEMENT", "ItemName": "Cement", "UoMGroupEntry": group})
            store.create("PLANT", "InventoryGenEntries", {"DocumentLines": [
                {"ItemCode": "CEMENT", "WarehouseCode": "W1", "Quantity": 30, "UoMEntry": bag},
            ]})
            invoice = store.create("PLANT", "PurchaseInvoices", {"CardCode": "V1", "DocumentLines": [
                {"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": 2},
            ]})
            credit = {"BaseType": 18, "BaseEntry": invoice["DocEntry"], "BaseLine": 0, "Quantity": 1}
            store.create("PLANT", "PurchaseCreditNotes", {"CardCode": "V1", "DocumentLines": [
                credit, {**credit, "WithoutInventoryMovement": "tYES"},
            ]})

        changes = self.deliver("changes.zip", "--format", "jsonl", "--base", previous)
        _, receipts = self.read_table(changes, "IGN1")
        self.assertEqual([(row["ItemCode"], row["Quantity"], row["InvQty"], row["UomCode"]) for row in receipts],
                         [("I1", 1, 1, None), ("CEMENT", 30, 1.5, "BAG")])
        _, definitions = self.read_table(changes, "UGP1")
        self.assertEqual({row["UomEntry"]: (row["AltQty"], row["BaseQty"]) for row in definitions},
                         {tonne: (1, 1), bag: (20, 1)})
        self.assertEqual([row["NoInvtryMv"] for row in self.read_table(changes, "RPC1")[1]], ["N", "Y"])

        snapshot = self.deliver("report.sqlite3", "--format", "sqlite")
        with closing(sqlite3.connect(snapshot)) as db:
            self.assertEqual(db.execute("""
                SELECT item.ItemCode, group_data.UgpCode, unit.UomCode, stock.OnHand
                FROM OITM item JOIN OUGP group_data USING (UgpEntry)
                JOIN OUOM unit ON unit.UomEntry = item.IUoMEntry
                JOIN OITW stock USING (ItemCode) WHERE stock.WhsCode = 'W1'
            """).fetchall(), [("CEMENT", "CEMENT", "T", 1.5)])

    def test_file_changes_reconcile_old_orders_and_stock_across_formats(self):
        with closing(Store(self.state / "state.sqlite3")) as store:
            order = self.setup_order(store)
            store.patch("PLANT", "PurchaseOrders", order, {"Comments": r"\N"})
            baseline = self.deliver("before.zip", "--format", "csv")
            manifest, rows = self.read_table(baseline, "OPOR")
            self.assertEqual(rows[0]["Comments"], r"\\N")

            receipt = store.create("PLANT", "PurchaseDeliveryNotes", {"CardCode": "V1", "DocumentLines": [
                {"BaseType": 22, "BaseEntry": order, "BaseLine": 0, "Quantity": 4},
            ]})
            store.patch("PLANT", "PurchaseOrders", order, {"Comments": ""})
            store.create("PLANT", "StockTransfers", {
                "FromWarehouse": "W1", "ToWarehouse": "W2",
                "StockTransferLines": [{"ItemCode": "I1", "Quantity": 1}],
            })

            changes = self.deliver("changes.zip", "--format", "jsonl", "--base", baseline)
            revision, rows = self.read_table(changes, "POR1")
            self.assertEqual(revision["base_id"], manifest["id"])
            self.assertEqual(revision["mode"], "changes")
            self.assertEqual(rows[0]["Operation"], "upsert")
            self.assertEqual(rows[0]["OpenQty"], 6.125)
            _, rows = self.read_table(changes, "PDN1")
            self.assertEqual((rows[0]["DocEntry"], rows[0]["BaseEntry"], rows[0]["BaseLine"]),
                             (receipt["DocEntry"], order, 0))
            _, rows = self.read_table(changes, "OITW")
            self.assertEqual({row["WhsCode"]: row["OnHand"] for row in rows}, {"W1": 3, "W2": 1})
            _, rows = self.read_table(changes, "OPOR")
            self.assertEqual(rows[0]["Comments"], "")
            self.assertEqual(self.read_table(changes, "OCRD")[1], [])
            self.assertEqual(self.read_table(changes, "WTR1")[1][0]["FromWhsCod"], "W1")
            latest = self.deliver("latest.zip", "--format", "jsonl")
            no_changes = self.deliver("delta.zip", "--format", "csv", "--base", latest)
            self.assertTrue(all(info["rows"] == 0 for info in self.read_table(no_changes, "OITW")[0]["tables"].values()))
            foreign = self.deliver("foreign.zip", "--format", "jsonl", "--company", "OTHER")
            self.assertEqual(self.read_table(foreign, "OITM")[1], [{
                "ItemCode": "FOREIGN", "ItemName": "Cement", "UgpEntry": None,
                "IUoMEntry": None, "PUoMEntry": None, "SUoMEntry": None,
                "ManBtchNum": "N", "ManSerNum": "N",
                "EvalSystem": None, "AvgPrice": None,
                "PrcrmntMtd": None, "LeadTime": None, "MinOrdrQty": None, "OrdrMulti": None,
            }])
            rejected = self.deliver("rejected.zip", "--format", "jsonl", "--base", foreign, succeeds=False)
            self.assertFalse(rejected.exists())
            self.assertFalse(self.deliver("chain.zip", "--base", changes, succeeds=False).exists())
            invalid = self.root / "corrupt.zip"
            with zipfile.ZipFile(baseline) as source, zipfile.ZipFile(invalid, "w") as dest:
                for name in source.namelist():
                    dest.writestr(name, b"bad" if name == "OPOR.csv" else source.read(name))
            self.assertFalse(self.deliver("invalid.zip", "--base", invalid, succeeds=False).exists())

    def test_database_snapshot_exposes_reporting_joins_and_separate_dialects(self):
        with closing(Store(self.state / "state.sqlite3")) as store:
            order = self.setup_order(store)
            store.patch("PLANT", "PurchaseOrders", order, {"Comments": "line\nGO\n$(TOKEN)"})
            store.create("PLANT", "PurchaseDeliveryNotes", {"CardCode": "V1", "DocumentLines": [
                {"BaseType": 22, "BaseEntry": order, "BaseLine": 0, "Quantity": 4},
            ]})
            count = store.create("PLANT", "InventoryCountings", {"InventoryCountingLines": [
                {"ItemCode": "I1", "WarehouseCode": "W1", "Counted": "tYES", "CountedQuantity": 3},
            ]})
            store.create("PLANT", "InventoryPostings", {"InventoryPostingLines": [
                {"BaseType": 1470000065, "BaseEntry": count["DocumentEntry"], "BaseLine": 1},
            ]})
            store.create("PLANT", "Items", {"ItemCode": "FINISHED", "ItemName": "Bag"})
            store.create("PLANT", "ProductionOrders", {
                "ItemNo": "FINISHED", "Warehouse": "W1", "DueDate": "2029-01-01",
                "PlannedQuantity": 1, "ProductionOrderType": "bopotSpecial",
                "ProductionOrderLines": [
                    {"ItemNo": "I1", "Warehouse": "W1", "BaseQuantity": 2, "ProductionOrderIssueType": "im_Manual"},
                ],
            })

        db_path = self.deliver("company.sqlite3", "--format", "sqlite")
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as database:
            result = database.execute("""
                SELECT po.DocNum, po_line.OpenQty, receipt.Quantity, stock.OnHand
                FROM OPOR AS po
                JOIN POR1 AS po_line ON po.DocEntry = po_line.DocEntry
                JOIN PDN1 AS receipt ON receipt.BaseEntry = po_line.DocEntry
                    AND receipt.BaseType = 22 AND receipt.BaseLine = po_line.LineNum
                JOIN OITW AS stock ON stock.ItemCode = receipt.ItemCode AND stock.WhsCode = receipt.WhsCode
            """).fetchall()
            self.assertEqual(result, [(order, 6.125, 4, 3)])
            self.assertEqual(database.execute("SELECT CountQty, Difference FROM IQR1").fetchall(), [(3, -1)])
            self.assertEqual(database.execute("SELECT Type, Status FROM OWOR").fetchall(), [("P", "P")])
            self.assertEqual(database.execute("SELECT IssueType, PlannedQty FROM WOR1").fetchall(), [("M", 2)])
            self.assertEqual(database.execute("SELECT COUNT(*) FROM OITM WHERE ItemCode = 'FOREIGN'").fetchone(), (0,))
            with self.assertRaises(sqlite3.OperationalError):
                database.execute("DELETE FROM OPOR")

        sqlserver = self.deliver("sqlserver.sql", "--format", "sqlserver").read_text()
        hana = self.deliver("hana.sql", "--format", "hana").read_text()
        self.assertIn("CREATE TABLE dbo.[OPOR]", sqlserver)
        self.assertIn("CREATE COLUMN TABLE \"OPOR\"", hana)
        self.assertIn("Fournisseur d''Ouest, नेपाल", sqlserver)
        self.assertIn("N'Fournisseur d''Ouest, नेपाल'", hana)
        self.assertIn("DATE'2029-01-01'", hana)
        self.assertNotIn("\nGO\n", sqlserver)
        self.assertNotIn("$(TOKEN)", sqlserver)
        self.assertIn("NCHAR(36)", sqlserver)
        self.assertIn('CREATE COLUMN TABLE "WOR1" ("DocEntry"', hana)

    def test_hana_nvarchar_width_counts_supplementary_characters(self):
        with closing(Store(self.state / "state.sqlite3")) as store:
            store.create("PLANT", "BusinessPartners", {
                "CardCode": "V1", "CardName": "𐐀" * 100, "CardType": "cSupplier",
            })
            script = self.deliver("within-width.sql", "--format", "hana").read_text()
            self.assertIn("N'" + "𐐀" * 100 + "'", script)
            store.create("PLANT", "BusinessPartners", {
                "CardCode": "V2", "CardName": "𐐀" * 100 + "a", "CardType": "cSupplier",
            })
            output = self.root / "over-width.sql"
            failure = self.run_cli("export", "--format", "hana", "--output", output, succeeds=False)
            self.assertIn("reporting column width NVARCHAR(200)", failure.stderr)
            self.assertFalse(output.exists())
