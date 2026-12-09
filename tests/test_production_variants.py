"""Exercise production variants with disposable company data."""

import re
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from b1emu_lib.reporting import ENTITIES, project
from b1emu_lib.state import StateError, Store
from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server


COMPANY = "DEMO"


class ProductionVariants(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "production.sqlite3"

    def create(self, store, entity, **payload):
        return store.create(COMPANY, entity, payload)

    def setup_masters(self, store):
        for warehouse in ("MAIN", "SECOND"):
            self.create(store, "Warehouses", WarehouseCode=warehouse, WarehouseName=warehouse)
        for item in ("FINISHED", "FASTENER", "CASING"):
            self.create(store, "Items", ItemCode=item, ItemName=item)
        self.create(store, "ProductTrees", TreeCode="FINISHED", TreeType="iProductionTree",
                    ProductTreeLines=[
                        {"ItemCode": "FASTENER", "Quantity": 2, "IssueMethod": "im_Backflush", "AdditionalQuantity": 1},
                        {"ItemCode": "CASING", "Quantity": 1, "Warehouse": "SECOND"},
                    ])

    def movement(self, store, entity, *lines):
        return self.create(store, entity, DocumentLines=list(lines))

    def quantity(self, store, item, warehouse="MAIN"):
        row = store.get(COMPANY, "Items", item)
        return next(row["InStock"] for row in row["ItemWarehouseInfoCollection"] if row["WarehouseCode"] == warehouse)

    def order(self, store, order_type="bopotStandard"):
        order = self.create(store, "ProductionOrders", ItemNo="FINISHED", Warehouse="MAIN", PlannedQuantity=3,
                            DueDate="2026-12-23", ProductionOrderType=order_type)
        entry = order["AbsoluteEntry"]
        store.patch(COMPANY, "ProductionOrders", entry, {"ProductionOrderStatus": "boposReleased"})
        return {"BaseType": 202, "BaseEntry": entry}

    def test_rejected_quantity_uses_stock_and_backflush_and_survives_restart(self):
        with closing(Store(self.path)) as store:
            self.setup_masters(store)
            self.movement(store, "InventoryGenEntries", {"ItemCode": "FASTENER", "WarehouseCode": "MAIN", "Quantity": 7})
            base = self.order(store)
            rejected = {**base, "Quantity": 1, "TransactionType": "botrntReject"}
            with self.assertRaisesRegex(StateError, "remaining planned"):
                self.movement(store, "InventoryGenEntries", rejected, {**base, "Quantity": 3})
            self.assertEqual(self.quantity(store, "FASTENER"), 7)
            self.assertEqual(store.list(COMPANY, "InventoryGenExits"), [])
            posted = self.movement(store, "InventoryGenEntries", rejected,
                                   {**base, "Quantity": 2, "TransactionType": "botrntComplete"})
            self.assertEqual([line["TransactionType"] for line in posted["DocumentLines"]],
                             ["botrntReject", "botrntComplete"])
            self.assertEqual((self.quantity(store, "FINISHED"), self.quantity(store, "FASTENER")), (3, 0))
        with closing(Store(self.path)) as store:
            order = store.get(COMPANY, "ProductionOrders", base["BaseEntry"])
            self.assertEqual((order["CompletedQuantity"], order["RejectedQuantity"]), (2, 1))
            self.assertEqual(order["ProductionOrderLines"][0]["IssuedQuantity"], 7)
            rows = project(store.snapshot(COMPANY, ENTITIES, include_reporting_data=True))
            self.assertEqual(rows["OWOR"][0]["RjctQty"], 1)
            self.assertEqual([line["TranType"] for line in rows["IGN1"]], [None, "R", "C"])

    def test_legacy_production_order_migrates_with_links_and_progress_in_place(self):
        with closing(Store(self.path)) as store:
            self.setup_masters(store)
            self.movement(store, "InventoryGenEntries", {"ItemCode": "FASTENER", "WarehouseCode": "MAIN", "Quantity": 7})
            base = self.order(store)
            self.movement(store, "InventoryGenEntries", {**base, "Quantity": 1})
        with closing(sqlite3.connect(self.path)) as db, db:
            header = db.execute("SELECT sql FROM sqlite_master WHERE name = 'production_orders'").fetchone()[0]
            detail = db.execute("SELECT sql FROM sqlite_master WHERE name = 'production_order_lines'").fetchone()[0]
            legacy_header = re.sub(r"^    (rejected_quantity|start_date) .+\n", "", header, flags=re.MULTILINE)
            legacy_header = legacy_header.replace(", 'bopotDisassembly'", "")
            db.execute("ALTER TABLE production_order_lines RENAME TO newer_production_order_lines")
            db.execute("ALTER TABLE production_orders RENAME TO newer_production_orders")
            db.execute(legacy_header)
            db.execute(detail)
            columns = ", ".join(row[1] for row in db.execute("PRAGMA table_info(production_orders)"))
            db.execute(f"INSERT INTO production_orders ({columns}) SELECT {columns} FROM newer_production_orders")
            db.execute("INSERT INTO production_order_lines SELECT * FROM newer_production_order_lines")
            db.execute("DROP TABLE newer_production_order_lines")
            db.execute("DROP TABLE newer_production_orders")
        with closing(Store(self.path)) as store:
            order = store.get(COMPANY, "ProductionOrders", base["BaseEntry"])
            self.assertEqual((order["CompletedQuantity"], order["RejectedQuantity"]), (1, 0))
            self.assertEqual(order["ProductionOrderLines"][0]["IssuedQuantity"], 3)
            disassembly = self.order(store, "bopotDisassembly")
            self.assertEqual(disassembly["BaseEntry"], base["BaseEntry"] + 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_backflush_uses_default_bin_then_other_stocked_bins(self):
        with closing(Store(self.path)) as store:
            self.create(store, "Warehouses", WarehouseCode="MAIN", WarehouseName="Binned",
                        EnableBinLocations="tYES")
            for item in ("FINISHED", "FASTENER"):
                self.create(store, "Items", ItemCode=item, ItemName=item)
            self.create(store, "ProductTrees", TreeCode="FINISHED", TreeType="iProductionTree",
                        ProductTreeLines=[{"ItemCode": "FASTENER", "Quantity": 3, "IssueMethod": "im_Backflush"}])
            alternate, default = [
                self.create(store, "BinLocations", BinCode=code, Warehouse="MAIN")["AbsEntry"]
                for code in ("ALTERNATE", "DEFAULT")
            ]
            store.patch(COMPANY, "Warehouses", "MAIN", {"DefaultBin": default})
            loose = {"ItemCode": "FASTENER", "WarehouseCode": "MAIN"}
            self.movement(store, "InventoryGenEntries", {**loose, "Quantity": 1},
                          {**loose, "Quantity": 2, "DocumentLinesBinAllocations": [
                              {"BinAbsEntry": alternate, "Quantity": 2},
                          ]})
            base = self.order(store)
            receipt = self.movement(store, "InventoryGenEntries", {**base, "Quantity": 1})
            issue, = store.list(COMPANY, "InventoryGenExits")
            self.assertEqual([(row["BinAbsEntry"], row["Quantity"])
                              for row in issue["DocumentLines"][0]["DocumentLinesBinAllocations"]],
                             [(default, 1), (alternate, 2)])
            self.assertEqual(receipt["DocumentLines"][0]["DocumentLinesBinAllocations"][0]["BinAbsEntry"], default)
            self.assertEqual(self.quantity(store, "FASTENER"), 0)

    def test_disassembly_receives_components_and_books_the_variance(self):
        with closing(Store(self.path)) as store:
            self.setup_masters(store)
            store.configure_valuation(COMPANY, "perpetual", "warehouse", {})
            self.movement(store, "InventoryGenEntries",
                          {"ItemCode": "FINISHED", "WarehouseCode": "MAIN", "Quantity": 3, "Price": 20},
                          {"ItemCode": "FASTENER", "WarehouseCode": "MAIN", "Quantity": 1, "Price": 2})
            base = self.order(store, "bopotDisassembly")
            casing = {**base, "BaseLine": 1, "Quantity": 1, "Price": 3}
            with self.assertRaisesRegex(StateError, "remaining planned"):
                self.movement(store, "InventoryGenEntries", casing)
            self.movement(store, "InventoryGenExits", {**base, "BaseLine": -1, "Quantity": 1})
            self.movement(store, "InventoryGenEntries", casing)
            with self.assertRaisesRegex(StateError, "automatically"):
                self.movement(store, "InventoryGenEntries", {**casing, "BaseLine": 0})
            self.assertEqual((self.quantity(store, "FINISHED"), self.quantity(store, "FASTENER"),
                              self.quantity(store, "CASING", "SECOND")), (2, 4, 1))
            key = base["BaseEntry"]
            store.patch(COMPANY, "ProductionOrders", key, {"ProductionOrderStatus": "boposClosed"})
            order = store.get(COMPANY, "ProductionOrders", key)
            self.assertEqual((order["CompletedQuantity"], order["RejectedQuantity"]), (1, 0))
            self.assertEqual([line["IssuedQuantity"] for line in order["ProductionOrderLines"]], [3, 1])
            journal = store.get(COMPANY, "JournalEntries", order["TransactionNumber"])["JournalEntryLines"]
            self.assertEqual([(line["Debit"], line["Credit"]) for line in journal], [(0, 11), (11, 0)])

    def test_byproducts_post_positive_receipts_and_reduce_parent_cost_at_closure(self):
        with closing(Store(self.path)) as store:
            self.setup_masters(store)
            store.configure_valuation(COMPANY, "perpetual", "warehouse", {})
            for item in ("TRIM", "SCRAP", "BUNDLE"):
                self.create(store, "Items", ItemCode=item, ItemName=item)
            tree = self.create(store, "ProductTrees", TreeCode="BUNDLE", TreeType="iProductionTree",
                               ProductTreeLines=[
                                   {"ItemCode": "CASING", "Quantity": 1},
                                   {"ItemCode": "TRIM", "Quantity": -2, "IssueMethod": "im_Backflush"},
                                   {"ItemCode": "SCRAP", "Quantity": -1},
                               ])
            self.assertEqual([line["Quantity"] for line in tree["ProductTreeLines"]], [1, -2, -1])
            self.movement(store, "InventoryGenEntries",
                          {"ItemCode": "CASING", "WarehouseCode": "MAIN", "Quantity": 1, "Price": 14},
                          {"ItemCode": "TRIM", "WarehouseCode": "MAIN", "Quantity": 1, "Price": 1})
            order = self.create(store, "ProductionOrders", ItemNo="BUNDLE", Warehouse="MAIN", PlannedQuantity=1,
                                DueDate="2026-12-23")
            entry = order["AbsoluteEntry"]
            store.patch(COMPANY, "ProductionOrders", entry, {"ProductionOrderStatus": "boposReleased"})
            base = {"BaseType": 202, "BaseEntry": entry, "Quantity": 1}
            with self.assertRaisesRegex(StateError, "By-products must be received"):
                self.movement(store, "InventoryGenExits", {**base, "BaseLine": 2})
            self.movement(store, "InventoryGenExits", {**base, "BaseLine": 0})
            receipt = self.movement(store, "InventoryGenEntries", {**base, "Price": 6},
                                    {**base, "BaseLine": 2, "Price": 3, "TransactionType": "botrntReject"})
            self.assertEqual([(line["ItemCode"], line["Quantity"]) for line in receipt["DocumentLines"]],
                             [("BUNDLE", 1), ("SCRAP", 1), ("TRIM", 2)])
            order = store.get(COMPANY, "ProductionOrders", entry)
            self.assertEqual(order["RejectedQuantity"], 0)
            self.assertEqual([line["IssuedQuantity"] for line in order["ProductionOrderLines"]], [1, -2, -1])
            store.patch(COMPANY, "ProductionOrders", entry, {"ProductionOrderStatus": "boposClosed"})
            prices = {item: store.get(COMPANY, "Items", item)["ItemWarehouseInfoCollection"][0]["StandardAveragePrice"]
                      for item in ("BUNDLE", "TRIM", "SCRAP")}
            self.assertEqual(prices, {"BUNDLE": 9, "TRIM": 1, "SCRAP": 3})

    def test_availability_and_multilevel_requirements_use_open_quantities_and_dates(self):
        state = self.path.parent / "http"
        company = CREDENTIALS["CompanyDB"]
        subprocess.run([CLI, "init", "--state-dir", state, "--company", company,
                        "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                       check=True, capture_output=True, timeout=20)

        def create(store, entity, **payload):
            return store.create(company, entity, payload)

        def line(code, quantity, warehouse="MAIN"):
            return {"ItemCode": code, "WarehouseCode": warehouse, "Quantity": quantity}

        with closing(Store(state / "state.sqlite3")) as store:
            for warehouse in ("MAIN", "SECOND"):
                create(store, "Warehouses", WarehouseCode=warehouse, WarehouseName=warehouse)
            for item in ("FINISHED", "FASTENER", "CASING"):
                create(store, "Items", ItemCode=item, ItemName=item)
            store.patch(company, "Items", "FINISHED",
                        {"ProcurementMethod": "bom_Make", "MinOrderQuantity": 4, "OrderMultiple": 2, "LeadTime": 2})
            store.patch(company, "Items", "CASING", {"LeadTime": 1})
            create(store, "ProductTrees", TreeCode="FINISHED", TreeType="iProductionTree",
                   ProductTreeLines=[{"ItemCode": "FASTENER", "Quantity": 2, "AdditionalQuantity": 1},
                                     {"ItemCode": "CASING", "Quantity": 1, "Warehouse": "SECOND"}])
            create(store, "ProductTrees", TreeCode="CASING", TreeType="iProductionTree",
                   ProductTreeLines=[{"ItemCode": "FASTENER", "Quantity": 1, "Warehouse": "MAIN"}])
            create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            create(store, "BusinessPartners", CardCode="V", CardName="Vendor", CardType="cSupplier")
            create(store, "InventoryGenEntries", DocumentLines=[line("FINISHED", 1), line("CASING", 1, "SECOND"),
                                                                  line("FASTENER", 1)])
            create(store, "Orders", CardCode="C", DocDate="2027-01-01", DocDueDate="2027-01-12",
                   DocumentLines=[line("FINISHED", 5)])
            create(store, "PurchaseOrders", CardCode="V", DocDate="2027-01-01", DocDueDate="2027-01-10",
                   DocumentLines=[line("FASTENER", 6)])
            create(store, "ProductionOrders", ItemNo="FINISHED", Warehouse="MAIN", PlannedQuantity=1,
                   PostingDate="2027-01-01", StartDate="2027-01-09", DueDate="2027-01-12")
        endpoint = "b1emu.MaterialRequirements"
        with running_server(state) as url:
            client = ServiceClient(url, state)
            self.assertEqual(client.request(f"{endpoint}?ThroughDate=2027-01-12")[0], 401)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            self.assertEqual(client.request(f"{endpoint}?ThroughDate=2027-01-32")[0], 400)
            status, item, _ = client.request("Items('FINISHED')")
            self.assertEqual(status, 200)
            self.assertEqual(item["ItemWarehouseInfoCollection"][0],
                             {"WarehouseCode": "MAIN", "InStock": 1, "Committed": 5, "Ordered": 1})
            status, result, _ = client.request(f"{endpoint}?ThroughDate=2027-01-12")
            self.assertEqual(status, 200, result)
            self.assertEqual(
                [(row["ItemCode"], row["WarehouseCode"], row["DueDate"], row["StartDate"], row["Quantity"], row["OrderType"])
                 for row in result["Recommendations"]],
                [("FASTENER", "MAIN", "2027-01-09", "2027-01-09", 6, "PurchaseOrder"),
                 ("CASING", "SECOND", "2027-01-10", "2027-01-09", 4, "ProductionOrder"),
                 ("FASTENER", "MAIN", "2027-01-10", "2027-01-10", 3, "PurchaseOrder"),
                 ("FINISHED", "MAIN", "2027-01-12", "2027-01-10", 4, "ProductionOrder")],
            )
        with closing(Store(state / "state.sqlite3")) as store:
            self.assertEqual(len(store.list(company, "ProductionOrders")), 1)
            self.assertEqual(len(store.list(company, "PurchaseOrders")), 1)

    def test_stock_return_requests_supply_open_quantity_until_fulfilled_or_closed(self):
        with closing(Store(self.path)) as store:
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            line = {"ItemCode": "FINISHED", "WarehouseCode": "MAIN", "Quantity": 3}
            request = self.create(store, "ReturnRequest", CardCode="C", DocumentLines=[line])
            self.create(store, "ReturnRequest", CardCode="C", DocumentLines=[{**line, "WithoutInventoryMovement": "tYES"}])
            self.assertEqual(store.get(COMPANY, "Items", "FINISHED")["ItemWarehouseInfoCollection"][0]["Ordered"], 3)
            self.create(store, "Returns", CardCode="C", DocumentLines=[
                {"BaseType": 234000031, "BaseEntry": request["DocEntry"], "BaseLine": 0, "Quantity": 1}])
            balance = store.get(COMPANY, "Items", "FINISHED")["ItemWarehouseInfoCollection"][0]
            self.assertEqual((balance["InStock"], balance["Ordered"]), (1, 2))
            store.action(COMPANY, "ReturnRequest", request["DocEntry"], "Close")
            balance = store.get(COMPANY, "Items", "FINISHED")["ItemWarehouseInfoCollection"][0]
            self.assertEqual(balance, {"WarehouseCode": "MAIN", "InStock": 1})
