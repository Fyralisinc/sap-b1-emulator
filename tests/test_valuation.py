"""Exercise disposable company valuation across documents and reporting."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from b1emu_lib.state import StateError, Store
from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server
from test_phase2 import query

COMPANY = CREDENTIALS["CompanyDB"]


class InventoryValuation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="b1emu-valuation-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        subprocess.run([CLI, "init", "--state-dir", self.state, "--company", COMPANY,
                        "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                       check=True, capture_output=True, timeout=20)
        self.database = self.state / "state.sqlite3"

    def configure(self, mode, scope, method="moving-average"):
        return subprocess.run([CLI, "configure-valuation", "--state-dir", self.state, "--mode", mode,
                               "--cost-scope", scope, "--method", method, "--account", "purchasing=GRPO"],
                              capture_output=True, text=True, timeout=20)

    def create(self, store, entity, **payload):
        return store.create(COMPANY, entity, payload)

    def setup_masters(self, store):
        self.create(store, "BusinessPartners", CardCode="V", CardName="Vendor", CardType="cSupplier")
        self.create(store, "Items", ItemCode="I", ItemName="Stock item")
        for warehouse in ("W1", "W2"):
            self.create(store, "Warehouses", WarehouseCode=warehouse, WarehouseName=warehouse, StockAccount=f"INV-{warehouse}")

    def line(self, quantity, warehouse="W1", **fields):
        return {"ItemCode": "I", "WarehouseCode": warehouse, "Quantity": quantity, **fields}

    def movement(self, store, entity, quantity, warehouse="W1", **fields):
        return self.create(store, entity, DocDate="2025-01-01", DocumentLines=[self.line(quantity, warehouse, **fields)])

    def balances(self, store):
        return [(row["WarehouseCode"], row["InStock"], row.get("StandardAveragePrice"))
                for row in store.get(COMPANY, "Items", "I")["ItemWarehouseInfoCollection"]]

    def journal(self, store, origin, entry):
        result, = [row for row in store.list(COMPANY, "JournalEntries")
                   if row["OriginalJournal"] == origin and row["Original"] == entry]
        self.assertEqual(sum(line["Debit"] for line in result["JournalEntryLines"]),
                         sum(line["Credit"] for line in result["JournalEntryLines"]))
        return {row["AccountCode"]: (row["Debit"], row["Credit"]) for row in result["JournalEntryLines"]}

    def export(self):
        output = self.root / "report.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state, "--format", "sqlite", "--output", output],
                       check=True, capture_output=True, timeout=20)
        return closing(sqlite3.connect(output))

    def test_ap_batch_price_adjustments_follow_sap_examples_through_https(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="B", ItemName="Batch item", ManageBatchNumbers="tYES")
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")

            def batch(quantity, **fields):
                return self.line(quantity, ItemCode="B", BatchNumbers=[{"BatchNumber": "L1", "Quantity": quantity}], **fields)

            receipt = self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocumentLines=[batch(10, UnitPrice=10)])
            self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[batch(3, UnitPrice=20)])

        invoice_line = {"BaseType": 20, "BaseEntry": receipt["DocEntry"], "BaseLine": 0, "Quantity": 8, "UnitPrice": 15}
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            status, invoice, _ = client.request("PurchaseInvoices", method="POST", payload={
                "CardCode": "V", "DocumentLines": [invoice_line],
            })
            self.assertEqual(status, 201, invoice)
            status, credit, _ = client.request("PurchaseCreditNotes", method="POST", payload={
                "CardCode": "V", "DocumentLines": [{"BaseType": 18, "BaseEntry": invoice["DocEntry"], "BaseLine": 0,
                                                  "Quantity": 2, "UnitPrice": 10, "WithoutInventoryMovement": "tYES"}],
            })
            self.assertEqual(status, 201, credit)

        with closing(Store(self.database)) as store:
            self.assertEqual(self.journal(store, "ttAPInvoice", invoice["DocEntry"]),
                             {"GRPO": (80, 0), "INV-W1": (28, 0), "510500": (12, 0), "210200": (0, 120)})
            self.assertEqual(self.journal(store, "ttAPCreditNote", credit["DocEntry"]),
                             {"210200": (20, 0), "INV-W1": (0, 14), "510500": (0, 6)})
            stock = store.get(COMPANY, "Items", "B")["ItemWarehouseInfoCollection"]
            self.assertEqual([(row["WarehouseCode"], row["InStock"]) for row in stock if row["InStock"]], [("W1", 7)])
        with self.export() as db:
            self.assertEqual(db.execute("""SELECT DocType, Quantity, CalcPrice, TransValue, PriceDiff
                                          FROM OBVL WHERE DocType IN (18, 19) ORDER BY AbsEntry""").fetchall(),
                             [(18, 0, 14, 28, 12), (19, 0, 12, -14, -6)])
            self.assertEqual(db.execute("SELECT Quantity, CostTotal, Balance FROM OBTN").fetchall(), [(10, 120, 84)])
            self.assertEqual(db.execute("SELECT TransId FROM OPCH").fetchone(), (3,))

    def test_ap_price_adjustments_respect_average_fifo_and_standard_cost(self):
        for company, method in (("AVG", "moving-average"), ("FIFO", "fifo"), ("STD", "standard"),
                                ("NON", "moving-average")):
            with self.subTest(method=method, company=company), closing(Store(":memory:")) as store:
                mode = "nonperpetual" if company == "NON" else "perpetual"
                store.configure_valuation(company, mode, "warehouse", {}, method=method)

                def create(entity, **payload):
                    return store.create(company, entity, payload)

                create("BusinessPartners", CardCode="V", CardName="Vendor", CardType="cSupplier")
                create("Warehouses", WarehouseCode="W1", WarehouseName="Main")
                create("Warehouses", WarehouseCode="W2", WarehouseName="Other", StockAccount="OTHER")
                create("Items", ItemCode="I", ItemName="Inventory", **(
                    {"ItemWarehouseInfoCollection": [{"WarehouseCode": "W1", "StandardAveragePrice": 8}]}
                    if method == "standard" else {}))
                create("PurchaseDeliveryNotes", CardCode="V", DocumentLines=[self.line(10, UnitPrice=10)])
                create("InventoryGenExits", DocumentLines=[self.line(3)])
                if method == "fifo":
                    create("StockTransfers", FromWarehouse="W1", ToWarehouse="W2",
                           StockTransferLines=[{"ItemCode": "I", "Quantity": 2}])
                create("PurchaseInvoices", CardCode="V", DocumentLines=[
                    {"BaseType": 20, "BaseEntry": 1, "BaseLine": 0, "UnitPrice": 15}])
                result = {row["WarehouseCode"]: row["StandardAveragePrice"]
                          for row in store.get(company, "Items", "I")["ItemWarehouseInfoCollection"] if row["InStock"]}
                expected = {"W1": 15, "W2": 15} if method == "fifo" else {"W1": 8 if method == "standard" else 15}
                self.assertEqual(result, expected)
                journals = [row for row in store.list(company, "JournalEntries") if row["OriginalJournal"] == "ttAPInvoice"]
                if company == "NON":
                    self.assertEqual(len(journals), 1)
                    self.assertEqual({line["AccountCode"]: (line["Debit"], line["Credit"])
                                      for line in journals[0]["JournalEntryLines"]},
                                     {"210200": (0, 150), "510000": (150, 0)})
                    continue
                debits = {row["AccountCode"]: row["Debit"] for row in journals[0]["JournalEntryLines"] if row["Debit"]}
                self.assertEqual(debits, {"210100": 100, **({"510600": 50} if method == "standard"
                                 else {"110000": 25, "OTHER": 10, "510500": 15} if method == "fifo"
                                 else {"110000": 35, "510500": 15})})

    def test_ap_partial_serial_attribution_and_failed_adjustment_is_atomic(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="S", ItemName="Serial item", ManageSerialNumbers="tYES")

            def serial(*names):
                return {"SerialNumbers": [{"InternalSerialNumber": name} for name in names]}

            self.create(store, "PurchaseDeliveryNotes", CardCode="V",
                        DocumentLines=[self.line(2, ItemCode="S", Price=10, **serial("A", "B"))])
            self.movement(store, "InventoryGenExits", 1, ItemCode="S", **serial("B"))
            base = {"BaseType": 20, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1, "Price": 12}
            self.create(store, "PurchaseInvoices", CardCode="V", DocumentLines=[{**base, **serial("B")}])
            self.assertEqual(self.journal(store, "ttAPInvoice", 1), {"GRPO": (10, 0), "510500": (2, 0), "210200": (0, 12)})
            with self.assertRaisesRegex(StateError, "remaining quantity"):
                self.create(store, "PurchaseInvoices", CardCode="V", DocumentLines=[{**base, **serial("B")}])
            self.create(store, "PurchaseInvoices", CardCode="V", DocumentLines=[base])
            self.assertEqual(self.journal(store, "ttAPInvoice", 2), {"GRPO": (10, 0), "INV-W1": (2, 0), "210200": (0, 12)})
            credit = {"BaseType": 18, "BaseEntry": 2, "BaseLine": 0, "Quantity": 1, "WithoutInventoryMovement": "tYES"}
            with self.assertRaisesRegex(StateError, "carrying value"):
                self.create(store, "PurchaseCreditNotes", CardCode="V", DocumentLines=[{**credit, "Price": 13}])
            self.create(store, "PurchaseCreditNotes", CardCode="V", DocumentLines=[{**credit, "Price": 2}])
            self.assertEqual(self.journal(store, "ttAPCreditNote", 1), {"210200": (2, 0), "INV-W1": (0, 2)})

    def test_production_and_gross_profit_recalculation_preview_and_incremental_posting(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)

        def batch(name, quantity):
            return {"BatchNumbers": [{"BatchNumber": name, "Quantity": quantity}]}

        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            for item in ("C", "F"):
                self.create(store, "Items", ItemCode=item, ItemName=item, ManageBatchNumbers="tYES")
            self.create(store, "PurchaseDeliveryNotes", CardCode="V",
                        DocumentLines=[self.line(10, ItemCode="C", UnitPrice=10, **batch("C01", 10))])
            self.create(store, "ProductTrees", TreeType="iProductionTree", TreeCode="F",
                        ProductTreeLines=[{"ItemCode": "C", "Quantity": 2}])
            order = self.create(store, "ProductionOrders", ItemNo="F", Warehouse="W1", DueDate="2025-01-01", PlannedQuantity=3)
            key = order["AbsoluteEntry"]
            progress = {"BaseType": 202, "BaseEntry": key}
            store.patch(COMPANY, "ProductionOrders", key, {"ProductionOrderStatus": "boposReleased"})
            self.create(store, "InventoryGenExits", DocumentLines=[{**progress, "BaseLine": 0, "Quantity": 6, **batch("C01", 6)}])
            self.create(store, "InventoryGenEntries", DocumentLines=[{**progress, "Quantity": 3, "UnitPrice": 20,
                                                                     **batch("F01", 3)}])
            self.create(store, "DeliveryNotes", CardCode="C",
                        DocumentLines=[self.line(2, ItemCode="F", UnitPrice=30, **batch("F01", 2))])
            for price in (30, 40):
                invoice = self.create(store, "Invoices", CardCode="C", DocumentLines=[
                    {"BaseType": 15, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1, "UnitPrice": price}])
                self.assertEqual(invoice["DocumentLines"][0]["GrossProfit"], price - 20)
            self.create(store, "PurchaseInvoices", CardCode="V",
                        DocumentLines=[{"BaseType": 20, "BaseEntry": 1, "BaseLine": 0, "UnitPrice": 15}])
            preview = store.recalculate_costs(COMPANY, "production")
            self.assertEqual(preview["Production"], [])
            store.patch(COMPANY, "ProductionOrders", key, {"ProductionOrderStatus": "boposClosed"})

        command = [CLI, "recalculate-costs", "--state-dir", self.state, "--mode", "gross-profit",
                   "--posting-date", "2025-02-01"]
        preview = json.loads(subprocess.check_output(command, text=True, timeout=20))
        self.assertFalse(preview["Applied"])
        self.assertEqual([order["CostAdjustment"] for order in preview["Production"]], [30])
        self.assertEqual([(line["Entity"], line["GrossProfit"], line["CogsPosting"]) for line in preview["Sales"]],
                         [("DeliveryNotes", 0, 20), ("Invoices", 0, 0), ("Invoices", 10, 0)])
        with closing(Store(self.database)) as store:
            self.assertEqual(store.list(COMPANY, "MaterialRevaluation"), [])
            self.assertEqual(store.get(COMPANY, "Invoices", 1)["DocumentLines"][0]["GrossProfit"], 10)

        posted = json.loads(subprocess.check_output([*command, "--apply"], text=True, timeout=20))
        self.assertTrue(posted["Applied"])
        self.assertEqual(posted["Production"], preview["Production"])
        self.assertEqual(posted["Sales"], preview["Sales"])
        with closing(Store(self.database)) as store:
            self.assertEqual(self.journal(store, "ttInventoryValuation", 1),
                             {"INV-W1": (10, 0), "510500": (20, 0), "510700": (0, 30)})
            self.assertEqual(self.journal(store, "ttJournalEntry", 1), {"510300": (20, 0), "510500": (0, 20)})
            again = store.recalculate_costs(COMPANY, "gross-profit", apply=True)
            self.assertEqual((again["Production"], again["Sales"], again["CogsJournalEntry"]), ([], [], None))
        with self.export() as db:
            self.assertEqual(db.execute("SELECT GrossBuyPr, GPTtlBasPr, GrssProfit FROM INV1 ORDER BY DocEntry").fetchall(),
                             [(30, 30, 0), (30, 30, 10)])
            self.assertEqual(db.execute("SELECT GrossBuyPr, GPTtlBasPr, GrssProfit FROM DLN1").fetchone(), (30, 60, 0))
            self.assertEqual(db.execute("SELECT NewCost, DebCred, RToStock FROM MRV3").fetchone(), (30, 30, 10))
            self.assertEqual(db.execute("SELECT TransType, RefDate FROM OJDT WHERE TransId = ?",
                                        (posted["CogsJournalEntry"],)).fetchone(), ("30", "2025-02-01"))

        with closing(Store(self.database)) as store:
            self.create(store, "PurchaseCreditNotes", CardCode="V",
                        DocumentLines=[{"BaseType": 18, "BaseEntry": 1, "BaseLine": 0, "UnitPrice": 2,
                                        "WithoutInventoryMovement": "tYES"}])
            production = store.recalculate_costs(COMPANY, "production", apply=True)
            self.assertEqual([row["CostAdjustment"] for row in production["Production"]], [-12])
            sales = store.recalculate_costs(COMPANY, "gross-profit", apply=True)
            self.assertEqual(sales["Production"], [])
            self.assertEqual([row["CostAdjustment"] for row in sales["Sales"]], [-8, -4, -4])
            self.assertEqual(self.journal(store, "ttJournalEntry", 2), {"510300": (0, 8), "510500": (8, 0)})

    def test_production_cost_recalculation_orders_subassemblies_before_their_consumers(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)

        def batch(item):
            return {"BatchNumbers": [{"BatchNumber": f"{item}-LOT", "Quantity": 1}]}

        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            for item in ("C", "F", "G"):
                self.create(store, "Items", ItemCode=item, ItemName=item, ManageBatchNumbers="tYES")
            self.create(store, "PurchaseDeliveryNotes", CardCode="V",
                        DocumentLines=[self.line(1, ItemCode="C", Price=5, **batch("C"))])
            orders = {}
            for output, component in (("F", "C"), ("G", "F")):
                self.create(store, "ProductTrees", TreeType="iProductionTree", TreeCode=output,
                            ProductTreeLines=[{"ItemCode": component, "Quantity": 1}])
            for output in ("G", "F"):
                order = self.create(store, "ProductionOrders", ItemNo=output, Warehouse="W1",
                                    DueDate="2025-01-01", PlannedQuantity=1)
                orders[output] = order["AbsoluteEntry"]
                store.patch(COMPANY, "ProductionOrders", orders[output], {"ProductionOrderStatus": "boposReleased"})
            for output, component in (("F", "C"), ("G", "F")):
                progress = {"BaseType": 202, "BaseEntry": orders[output], "Quantity": 1}
                self.create(store, "InventoryGenExits", DocumentLines=[{**progress, "BaseLine": 0, **batch(component)}])
                self.create(store, "InventoryGenEntries", DocumentLines=[{**progress, "Price": 5, **batch(output)}])
                store.patch(COMPANY, "ProductionOrders", orders[output], {"ProductionOrderStatus": "boposClosed"})
            self.create(store, "PurchaseInvoices", CardCode="V",
                        DocumentLines=[{"BaseType": 20, "BaseEntry": 1, "BaseLine": 0, "Price": 7}])
            result = store.recalculate_costs(COMPANY, "production", apply=True)
            self.assertEqual([(row["ProductionOrder"], row["CostAdjustment"]) for row in result["Production"]],
                             [(orders["F"], 2), (orders["G"], 2)])
            self.assertEqual(store.recalculate_costs(COMPANY, "production", apply=True)["Production"], [])

    def test_gross_profit_recalculation_preserves_original_rounding_until_cost_changes(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            self.create(store, "Items", ItemCode="B", ItemName="Batch item", ManageBatchNumbers="tYES")

            def batch(quantity, price):
                return self.line(quantity, ItemCode="B", Price=price,
                                 BatchNumbers=[{"BatchNumber": "LOT", "Quantity": quantity}])

            self.create(store, "InventoryGenEntries", DocumentLines=[batch(3, 1)])
            tracking = store.list(COMPANY, "BatchNumberDetails")[0]["DocEntry"]

            def adjust(amount):
                self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[
                    {"ItemCode": "B", "SNBLinesCollection": [{"SnbAbsEntry": tracking, "DebitCredit": amount}]}])

            adjust("-2.999999")
            for _ in range(2):
                self.create(store, "Invoices", CardCode="C", DocumentLines=[batch(1, 2)])
            self.assertEqual(store.recalculate_costs(COMPANY, "gross-profit", apply=True)["Sales"], [])
            adjust(3)
            result = store.recalculate_costs(COMPANY, "gross-profit", apply=True)
            self.assertEqual([row["CogsPosting"] for row in result["Sales"]], [1, 1])
            self.assertEqual(store.recalculate_costs(COMPANY, "gross-profit", apply=True)["Sales"], [])

    def test_production_close_settles_variance_with_method_specific_inventory_treatment(self):
        for method in ("moving-average", "fifo", "standard", "serial-batch", "nonperpetual"):
            with self.subTest(method=method), closing(Store(":memory:")) as store:
                mode = "nonperpetual" if method == "nonperpetual" else "perpetual"
                setup_method = "moving-average" if method in ("standard", "nonperpetual") else method
                store.configure_valuation(COMPANY, mode, "warehouse", {"wip-variance": "WIP-VAR"}, method=setup_method)
                self.setup_masters(store)
                self.create(store, "Items", ItemCode="F", ItemName="Output", **(
                    {"ManageBatchNumbers": "tYES"} if method == "serial-batch" else
                    {"CostAccountingMethod": "bis_Standard", "AvgStdPrice": 10} if method == "standard" else {}))
                self.movement(store, "InventoryGenEntries", 6, UnitPrice=10)
                self.create(store, "ProductTrees", TreeCode="F", TreeType="iProductionTree", ProductTreeLines=[
                    {"ItemCode": "I", "Quantity": 2, "IssueMethod": "im_Backflush"}])
                order = self.create(store, "ProductionOrders", ItemNo="F", Warehouse="W1",
                                    DueDate="2025-01-01", PlannedQuantity=3)["AbsoluteEntry"]
                store.patch(COMPANY, "ProductionOrders", order, {"ProductionOrderStatus": "boposReleased"})

                def batch(quantity):
                    return {"BatchNumbers": [{"BatchNumber": "PROD", "Quantity": quantity}]} if method == "serial-batch" else {}

                self.create(store, "InventoryGenEntries", DocDate="2025-01-01", DocumentLines=[
                    {"BaseType": 202, "BaseEntry": order, "Quantity": 3,
                     "UnitPrice": 99 if method == "standard" else 10, **batch(3)}])
                self.movement(store, "InventoryGenExits", 1, ItemCode="F", **batch(1))
                if method == "fifo":
                    self.create(store, "StockTransfers", FromWarehouse="W1", ToWarehouse="W2",
                                StockTransferLines=[{"ItemCode": "F", "Quantity": 1}])
                close = {"ProductionOrderStatus": "boposClosed", "ClosingDate": "2025-02-01"}
                store.patch(COMPANY, "ProductionOrders", order, close)
                saved = store.get(COMPANY, "ProductionOrders", order)
                self.assertEqual(saved["ClosingDate"], "2025-02-01")
                with self.assertRaises(StateError):
                    store.patch(COMPANY, "ProductionOrders", order, close)
                if method == "nonperpetual":
                    self.assertIsNone(saved["TransactionNumber"])
                    self.assertEqual(store.list(COMPANY, "JournalEntries"), [])
                    continue
                journal = self.journal(store, "ttProductionOrder", order)
                expected = {
                    "moving-average": {"INV-W1": (20, 0), "WIP-VAR": (10, 0)},
                    "fifo": {"INV-W1": (10, 0), "INV-W2": (10, 0), "WIP-VAR": (10, 0)},
                    "standard": {"WIP-VAR": (30, 0)},
                    "serial-batch": {"INV-W1": (20, 0), "510500": (10, 0)},
                }[method]
                self.assertEqual(journal, {"120000": (0, 30), **expected})
                journals = [row for row in store.list(COMPANY, "JournalEntries") if row["OriginalJournal"] == "ttProductionOrder"]
                self.assertEqual([(row["JdtNum"], row["ReferenceDate"]) for row in journals],
                                 [(saved["TransactionNumber"], "2025-02-01")])

    def test_issue_only_production_close_clears_wip_to_variance_through_https(self):
        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="F", ItemName="Output")
            self.movement(store, "InventoryGenEntries", 2, UnitPrice=9)
            self.create(store, "ProductTrees", TreeCode="F", TreeType="iProductionTree",
                        ProductTreeLines=[{"ItemCode": "I", "Quantity": 1}])
            order = self.create(store, "ProductionOrders", ItemNo="F", Warehouse="W1",
                                DueDate="2025-01-01", PlannedQuantity=2)["AbsoluteEntry"]
            store.patch(COMPANY, "ProductionOrders", order, {"ProductionOrderStatus": "boposReleased"})
            self.create(store, "InventoryGenExits", DocDate="2025-01-02", DocumentLines=[
                {"BaseType": 202, "BaseEntry": order, "BaseLine": 0, "Quantity": 1}])
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            path = f"ProductionOrders({order})"
            status, _, _ = client.request(path, method="PATCH",
                                          payload={"ProductionOrderStatus": "boposClosed", "ClosingDate": "2025-02-01"})
            self.assertEqual(status, 204)
            status, body, _ = client.request(path + "?$select=ClosingDate,TransactionNumber")
            self.assertEqual((status, body["ClosingDate"], body["TransactionNumber"]), (200, "2025-02-01", 3))
        with self.export() as db:
            self.assertEqual(db.execute("""SELECT CloseDate, TransType, Account, Debit, Credit FROM OWOR
                                          JOIN OJDT USING (TransId) JOIN JDT1 USING (TransId)
                                          ORDER BY Account""").fetchall(),
                             [("2025-02-01", "202", "120000", 0, 9), ("2025-02-01", "202", "510900", 9, 0)])

    def test_alternate_gross_profit_bases_are_snapshotted_and_excluded_from_recalculation(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)

        def lot(quantity, **fields):
            return self.line(quantity, ItemCode="B", BatchNumbers=[{"BatchNumber": "B1", "Quantity": quantity}], **fields)

        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="B", ItemName="Batch", ManageBatchNumbers="tYES")
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocDate="2025-01-01",
                        DocumentLines=[lot(12, UnitPrice=5)])
            self.create(store, "PurchaseInvoices", CardCode="V", DocDate="2025-01-05", DocumentLines=[
                {"BaseType": 20, "BaseEntry": 1, "BaseLine": 0, "UnitPrice": 7}])
        for command in (("set-gross-profit-price", "--base", "11", "--item", "B", "--price", "4"),
                        ("set-gross-profit-price", "--base", "-2", "--item", "B", "--price", "9"),
                        ("configure-gross-profit", "--base", "11")):
            subprocess.run([CLI, *command, "--state-dir", self.state], capture_output=True, check=True, timeout=20)

        with closing(Store(self.database)) as store:
            order = self.create(store, "Orders", CardCode="C", DocumentLines=[
                self.line(2, ItemCode="B", UnitPrice=20)])["DocumentLines"][0]
            self.assertEqual((order["GrossBase"], order["GrossProfit"]), (11, 32))
            store.set_gross_profit_price(COMPANY, 11, "B", 6)
            store.configure_gross_profit(COMPANY, -5)
            delivery = self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[
                {"BaseType": 17, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1,
                 "BatchNumbers": lot(1)["BatchNumbers"]}])
            invoice = self.create(store, "Invoices", CardCode="C", DocumentLines=[
                {"BaseType": 15, "BaseEntry": delivery["DocEntry"], "BaseLine": 0}])["DocumentLines"][0]
            self.assertEqual((invoice["GrossBase"], invoice["GrossBuyPrice"], invoice["GrossProfit"]), (11, 4, 16))
            for base, price in ((11, 6), (-1, 7), (-2, 9), (-10, 3), (-5, 7)):
                line = lot(1, UnitPrice=20, GrossBase=base)
                if base == -10:
                    line["GrossProfitTotalBasePrice"] = 3
                invoice = self.create(store, "Invoices", CardCode="C", DocDate="2025-01-09",
                                      DocumentLines=[line])["DocumentLines"][0]
                self.assertEqual((invoice["GrossBase"], invoice["GrossBuyPrice"], invoice["GrossProfit"]), (base, price, 20 - price))
            with self.assertRaisesRegex(StateError, "require manual"):
                self.create(store, "Invoices", CardCode="C", DocumentLines=[lot(1, UnitPrice=20, GrossBuyPrice=8)])
            self.assertEqual(len(store.list(COMPANY, "Invoices")), 6)
            tracking = store.list(COMPANY, "BatchNumberDetails")[0]["DocEntry"]
            self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[
                {"ItemCode": "B", "SNBLinesCollection": [{"SnbAbsEntry": tracking, "DebitCredit": 36}]}])
            result = store.recalculate_costs(COMPANY, "gross-profit", apply=True)
            self.assertEqual([(line["DocEntry"], line["CogsPosting"]) for line in result["Sales"]], [(6, 3)])
            self.assertEqual(store.get(COMPANY, "Invoices", 1)["DocumentLines"][0]["GrossProfit"], 16)
        with self.export() as db:
            self.assertEqual(db.execute("SELECT GrossBase, GrossBuyPr, GrssProfit FROM INV1 ORDER BY DocEntry").fetchall(),
                             [(11, 4, 16), (11, 6, 14), (-1, 7, 13), (-2, 9, 11), (-10, 3, 17), (-5, 10, 10)])

    def test_ar_fifo_return_credit_and_financial_only_credit_share_source_without_double_posting(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "fifo").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            for quantity, price in ((2, 10), (2, 20), (1, 60)):
                self.movement(store, "InventoryGenEntries", quantity, UnitPrice=price)
            self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[self.line(3, Price=30)])

        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)

            def post(entity, base_type, base_entry, **fields):
                status, result, _ = client.request(entity, method="POST", payload={
                    "CardCode": "C", "DocumentLines": [{"BaseType": base_type, "BaseEntry": base_entry, "BaseLine": 0, **fields}]})
                self.assertEqual(status, 201, result)
                return result["DocumentLines"][0]

            returned = post("Returns", 15, 1, Quantity=1)
            self.assertEqual((returned["BaseType"], returned["GrossProfitTotalBasePrice"], returned["GrossProfit"]), (15, 10, -20))
            billed = post("Invoices", 15, 1)
            self.assertEqual((billed["Quantity"], billed["GrossProfitTotalBasePrice"], billed["GrossProfit"]), (2, 30, 30))
            linked = post("CreditNotes", 16, 1)
            physical = post("CreditNotes", 13, 1, Quantity=1)
            financial = post("CreditNotes", 13, 1, WithoutInventoryMovement="tYES", UnitPrice=4)
            self.assertEqual([(row["BaseType"], row["WithoutInventoryMovement"], row["GrossProfit"])
                              for row in (linked, physical, financial)],
                             [(16, "tYES", -20), (13, "tNO", -20), (13, "tYES", -4)])
            for entity, base_type in (("Returns", 15), ("CreditNotes", 13), ("CreditNotes", 16)):
                status, result, _ = client.request(entity, method="POST", payload={
                    "CardCode": "C", "DocumentLines": [{"BaseType": base_type, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1}]})
                self.assertEqual(status, 400, result)
            status, body, _ = client.request("Returns(1)")
            self.assertEqual((status, body["DocumentStatus"]), (200, "bost_Close"))

        with closing(Store(self.database)) as store:
            self.assertEqual(self.journal(store, "ttReturn", 1), {"INV-W1": (10, 0), "510300": (0, 10)})
            self.assertEqual(self.journal(store, "ttARInvoice", 1), {"130000": (60, 0), "410000": (0, 60)})
            self.assertEqual(self.journal(store, "ttARCredItnote", 1), {"410000": (30, 0), "130000": (0, 30)})
            self.assertEqual(self.journal(store, "ttARCredItnote", 2),
                             {"INV-W1": (10, 0), "510300": (0, 10), "410000": (30, 0), "130000": (0, 30)})
            self.assertEqual(self.journal(store, "ttARCredItnote", 3), {"410000": (4, 0), "130000": (0, 4)})
            self.movement(store, "InventoryGenExits", 2)
            self.assertEqual(self.journal(store, "ttGeneralReleaseFromStock", 1), {"510200": (20, 0), "INV-W1": (0, 20)})
        with self.export() as db:
            self.assertEqual(db.execute("SELECT BaseType, GrossBuyPr, GrssProfit FROM RDN1").fetchall(), [(15, 10, -20)])
            self.assertEqual(db.execute("SELECT BaseType, NoInvtryMv, GrssProfit FROM RIN1 ORDER BY DocEntry").fetchall(),
                             [(16, "Y", -20), (13, "N", -20), (13, "Y", -4)])
            self.assertEqual(db.execute("""SELECT TransType, CreatedBy, InQty FROM OIVL WHERE TransType IN (14, 16)
                                          ORDER BY TransSeq""").fetchall(), [(16, 1, 1), (14, 2, 1)])

    def test_ar_batch_return_excludes_its_numbers_from_later_invoice_and_recalculates_net_cogs(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)

        def batch(name, quantity):
            return {"BatchNumbers": [{"BatchNumber": name, "Quantity": quantity}]}

        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="B", ItemName="Batch", ManageBatchNumbers="tYES")
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            self.create(store, "InventoryGenEntries", DocumentLines=[
                self.line(2, ItemCode="B", Price=10, **batch("L1", 2)), self.line(2, ItemCode="B", Price=20, **batch("L2", 2))])
            self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[
                self.line(4, ItemCode="B", Price=50, BatchNumbers=batch("L1", 2)["BatchNumbers"] + batch("L2", 2)["BatchNumbers"])])
            self.create(store, "Returns", CardCode="C", DocumentLines=[
                {"BaseType": 15, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1, "WarehouseCode": "W2", **batch("L2", 1)}])
            invoice = self.create(store, "Invoices", CardCode="C", DocumentLines=[
                {"BaseType": 15, "BaseEntry": 1, "BaseLine": 0}])["DocumentLines"][0]
            self.assertEqual((invoice["Quantity"], invoice["GrossProfitTotalBasePrice"]), (3, 40))
            base = {"BaseType": 13, "BaseEntry": 1, "BaseLine": 0}
            with self.assertRaisesRegex(StateError, "stock attribution"):
                self.create(store, "CreditNotes", CardCode="C", DocumentLines=[{**base, "Quantity": 2, **batch("L2", 2)}])
            credit = self.create(store, "CreditNotes", CardCode="C", DocumentLines=[
                {**base, "Quantity": 1, **batch("L1", 1)}])["DocumentLines"][0]
            self.assertEqual(credit["GrossProfitTotalBasePrice"], 10)
            self.assertEqual(self.journal(store, "ttReturn", 1), {"INV-W2": (20, 0), "510300": (0, 20)})
            original = next(row for row in store.list(COMPANY, "BatchNumberDetails") if row["Batch"] == "L2")
            self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[
                {"ItemCode": "B", "SNBLinesCollection": [{"SnbAbsEntry": original["DocEntry"], "DebitCredit": 20}]}])
            changes = store.recalculate_costs(COMPANY, "gross-profit", apply=True)["Sales"]
            self.assertEqual([(row["Entity"], row["CostAdjustment"], row["CogsPosting"]) for row in changes],
                             [("DeliveryNotes", 20, 20), ("Invoices", 10, 0), ("Returns", 10, -10)])
            self.assertEqual(self.journal(store, "ttJournalEntry", 1), {"510300": (10, 0), "510500": (0, 10)})
            self.assertEqual(store.recalculate_costs(COMPANY, "gross-profit", apply=True)["Sales"], [])

    def test_ar_standalone_return_cost_is_independent_of_document_price_and_stock_neutral_credit_has_zero_cogs(self):
        for method, expected in (("moving-average", 7), ("standard", 9)):
            with self.subTest(method=method), closing(Store(":memory:")) as store:
                store.configure_valuation(COMPANY, "perpetual", "warehouse", {}, method=method)
                self.setup_masters(store)
                self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
                if method == "standard":
                    store.patch(COMPANY, "Items", "I", {"AvgStdPrice": 9})
                credit = self.create(store, "CreditNotes", CardCode="C",
                                     DocumentLines=[self.line(1, Price=20, ReturnCost=7)])
                self.assertEqual((credit["DocumentLines"][0]["ReturnCost"], credit["DocumentLines"][0]["GrossProfit"]),
                                 (7, expected - 20))
                financial = self.create(store, "CreditNotes", CardCode="C", DocumentLines=[
                    self.line(5, Price=3, WithoutInventoryMovement="tYES")])
                self.assertEqual(financial["DocumentLines"][0]["GrossProfitTotalBasePrice"], 0)
                self.assertEqual(self.journal(store, "ttARCredItnote", 2), {"410000": (15, 0), "130000": (0, 15)})
                self.assertEqual(self.balances(store)[0], ("W1", 1, expected))

    def test_ar_serial_credit_restores_only_the_sold_serial_into_the_selected_bin(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="S", ItemName="Spare", ManageSerialNumbers="tYES")
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            self.create(store, "Warehouses", WarehouseCode="RET", WarehouseName="Returns", EnableBinLocations="tYES",
                        StockAccount="RETURN-STOCK")
            location = self.create(store, "BinLocations", Warehouse="RET", BinCode="RET-01")["AbsEntry"]

            def serial(number):
                return {"SerialNumbers": [{"InternalSerialNumber": number}]}

            self.create(store, "InventoryGenEntries", DocumentLines=[
                self.line(1, ItemCode="S", Price=4, **serial("S1")),
                self.line(1, ItemCode="S", Price=7, **serial("S2"))])
            self.create(store, "Invoices", CardCode="C", DocumentLines=[self.line(1, ItemCode="S", Price=10, **serial("S2"))])
            base = {"BaseType": 13, "BaseEntry": 1, "BaseLine": 0, "WarehouseCode": "RET",
                    "DocumentLinesBinAllocations": [{"BinAbsEntry": location, "Quantity": 1,
                                                     "SerialAndBatchNumbersBaseLine": 0}]}
            with self.assertRaisesRegex(StateError, "stock attribution"):
                self.create(store, "CreditNotes", CardCode="C", DocumentLines=[{**base, **serial("S1")}])
            self.create(store, "CreditNotes", CardCode="C", DocumentLines=[{**base, **serial("S2")}])
            self.assertEqual(self.journal(store, "ttARCredItnote", 1),
                             {"RETURN-STOCK": (7, 0), "510300": (0, 7), "410000": (10, 0), "130000": (0, 10)})
        with self.export() as db:
            self.assertEqual(db.execute("""SELECT n.DistNumber, q.OnHandQty FROM OSBQ q
                                          JOIN OSRN n ON n.AbsEntry = q.SnBMDAbs WHERE q.BinAbs = ?""",
                                        (location,)).fetchall(), [("S2", 1)])

    def test_ar_return_request_partial_copy_cancel_and_reopen_through_https(self):
        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            self.movement(store, "InventoryGenEntries", 5, UnitPrice=7)
            self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[self.line(5, Price=12)])
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)

            def calculate_source(base_type, entry=1, **other):
                return {"BaseType": base_type, "BaseEntry": entry, "BaseLine": 0, **other}

            def create(entity, line, expected=201):
                status, result, _ = client.request(entity, method="POST", payload={"CardCode": "C", "DocumentLines": [line]})
                self.assertEqual(status, expected, result)
                return result

            def action(path, expected=204):
                status, result, _ = client.request(path, method="POST")
                self.assertEqual(status, expected, result)

            def read(path):
                status, result, _ = client.request(path)
                self.assertEqual(status, 200, result)
                return result

            request = create("ReturnRequest", calculate_source(15, Quantity=3, ReturnReason=2, ReturnAction=4))
            self.assertEqual(request["DocumentLines"][0]["RemainingOpenQuantity"], 3)
            self.assertEqual(read("DeliveryNotes(1)")["DocumentLines"][0]["RemainingOpenQuantity"], 2)
            self.assertEqual(len(read("JournalEntries")["value"]), 2)
            create("Returns", calculate_source(15, Quantity=3), 400)
            create("CreditNotes", calculate_source(234000031, Quantity=1), 400)
            returned = create("Returns", calculate_source(234000031, Quantity=2))
            self.assertEqual(returned["DocumentLines"][0]["GrossProfit"], -10)
            self.assertEqual(read("ReturnRequest(1)")["DocumentLines"][0]["RemainingOpenQuantity"], 1)
            create("CreditNotes", calculate_source(16, Quantity=1))
            action("Returns(1)/Cancel", 400)
            action("CreditNotes(1)/Cancel")
            action("Returns(1)/Cancel")
            action("Returns(1)/Cancel", 400)
            self.assertEqual(read("ReturnRequest(1)")["DocumentLines"][0]["RemainingOpenQuantity"], 3)
            for entity, base_type, profit in (("Returns", 16, 10), ("CreditNotes", 14, 5)):
                canceled = read(f"{entity}(2)")
                self.assertEqual(canceled["CancelStatus"], "csCancellation")
                row = canceled["DocumentLines"][0]
                self.assertEqual((row["BaseType"], row["BaseEntry"], row["GrossProfit"]), (base_type, 1, profit))
            action("ReturnRequest(1)/Close")
            self.assertEqual(read("DeliveryNotes(1)")["DocumentLines"][0]["RemainingOpenQuantity"], 5)
            action("ReturnRequest(1)/Reopen")
            self.assertEqual(read("DeliveryNotes(1)")["DocumentLines"][0]["RemainingOpenQuantity"], 2)
            action("ReturnRequest(1)/Close")
            create("Invoices", calculate_source(15))
            action("ReturnRequest(1)/Reopen", 400)
            action("ReturnRequest(1)/Cancel")
            create("ReturnRequest", calculate_source(13, Quantity=2, WithoutInventoryMovement="tYES"))
            create("Returns", calculate_source(234000031, 2, Quantity=1), 400)
            create("CreditNotes", calculate_source(234000031, 2, Quantity=2, WithoutInventoryMovement="tNO"), 400)
            financial = create("CreditNotes", calculate_source(234000031, 2, Quantity=2))
            self.assertEqual(financial["DocumentLines"][0]["GrossProfit"], -24)
            action("CreditNotes(3)/Cancel")
            self.assertEqual(read("ReturnRequest(2)")["DocumentLines"][0]["RemainingOpenQuantity"], 2)
            action("ReturnRequest(2)/Close")
            create("ReturnRequest", calculate_source(13, Quantity=2))
            physical = create("CreditNotes", calculate_source(234000031, 3, Quantity=2))
            self.assertEqual(physical["DocumentLines"][0]["GrossProfit"], -10)
            action("CreditNotes(5)/Cancel")
            self.assertEqual(read("ReturnRequest(3)")["DocumentLines"][0]["RemainingOpenQuantity"], 2)
        with closing(Store(self.database)) as store:
            self.assertEqual(self.balances(store)[0][1], 0)
            self.assertEqual(self.journal(store, "ttReturn", 2), {"INV-W1": (0, 14), "510300": (14, 0)})
            self.assertEqual(self.journal(store, "ttARCredItnote", 4), {"130000": (24, 0), "410000": (0, 24)})
        with self.export() as db:
            self.assertEqual(db.execute("SELECT BaseType, ReturnRsn, ReturnAct, NoInvtryMv FROM RRR1 ORDER BY DocEntry").fetchall(),
                             [(15, 2, 4, "N"), (13, None, None, "Y"), (13, None, None, "N")])
            self.assertEqual(db.execute("SELECT CANCELED, TransId IS NULL FROM ORRR ORDER BY DocEntry").fetchall(),
                             [("Y", 1), ("N", 1), ("N", 1)])

    def test_replacement_delivery_uses_return_cost_and_shares_return_quantity_with_credits(self):
        for method in ("moving-average", "fifo"):
            with self.subTest(method=method), closing(Store(":memory:")) as store:
                store.configure_valuation(COMPANY, "perpetual", "warehouse", {}, method=method)
                self.setup_masters(store)
                self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
                self.movement(store, "InventoryGenEntries", 2, UnitPrice=5)
                self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[self.line(2, Price=12)])
                self.movement(store, "InventoryGenEntries", 4, UnitPrice=15)
                self.create(store, "Returns", CardCode="C", DocumentLines=[{"BaseType": 15, "BaseEntry": 1, "BaseLine": 0}])
                base = {"BaseType": 16, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1}
                delivery = self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[base])
                row = delivery["DocumentLines"][0]
                self.assertEqual((row["BaseType"], row["GrossProfitTotalBasePrice"]), (16, 5))
                self.assertEqual(self.journal(store, "ttDelivery", 2), {"510300": (5, 0), "INV-W1": (0, 5)})
                self.create(store, "CreditNotes", CardCode="C", DocumentLines=[base])
                with self.assertRaisesRegex(StateError, "remaining quantity"):
                    self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[base])
                with self.assertRaisesRegex(StateError, "active credit note or replacement"):
                    store.action(COMPANY, "Returns", 1, "Cancel")
                store.action(COMPANY, "CreditNotes", 1, "Cancel")
                self.assertEqual(store.get(COMPANY, "Returns", 1)["DocumentLines"][0]["RemainingOpenQuantity"], 1)
                self.assertEqual(self.balances(store)[0][1], 5)

    def test_fifo_cancellation_cannot_take_unrelated_stock_when_the_return_layer_is_consumed(self):
        with closing(Store(":memory:")) as store:
            store.configure_valuation(COMPANY, "perpetual", "warehouse", {}, method="fifo")
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            for price in (6, 10):
                self.movement(store, "InventoryGenEntries", 1, UnitPrice=price)
            self.create(store, "DeliveryNotes", CardCode="C", DocumentLines=[self.line(1, Price=20)])
            self.create(store, "Returns", CardCode="C", DocumentLines=[{"BaseType": 15, "BaseEntry": 1, "BaseLine": 0}])
            self.movement(store, "InventoryGenExits", 1)
            with self.assertRaisesRegex(StateError, "FIFO stock layers"):
                store.action(COMPANY, "Returns", 1, "Cancel")
            self.assertEqual(self.balances(store)[0], ("W1", 1, 10))
            self.assertEqual([row["CancelStatus"] for row in store.list(COMPANY, "Returns")], ["csNo"])

    def test_ar_credit_cancellation_preserves_batch_purchase_basis_and_reverses_recalculated_cogs(self):
        with closing(Store(":memory:")) as store:
            store.configure_valuation(COMPANY, "perpetual", "warehouse", {}, method="serial-batch")
            self.setup_masters(store)
            self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
            self.create(store, "Items", ItemCode="B", ItemName="Batch", ManageBatchNumbers="tYES")

            def batch(quantity):
                return {"BatchNumbers": [{"BatchNumber": "L1", "Quantity": quantity}]}

            self.movement(store, "InventoryGenEntries", 3, ItemCode="B", Price=10, **batch(3))
            self.create(store, "Invoices", CardCode="C", DocumentLines=[self.line(2, ItemCode="B", Price=30, **batch(2))])
            base = {"BaseType": 13, "BaseEntry": 1, "BaseLine": 0, "Quantity": 1, **batch(1)}
            self.create(store, "CreditNotes", CardCode="C", DocumentLines=[base])
            number = store.list(COMPANY, "BatchNumberDetails")[0]["DocEntry"]
            self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[
                {"ItemCode": "B", "SNBLinesCollection": [{"SnbAbsEntry": number, "DebitCredit": 15}]}])
            store.recalculate_costs(COMPANY, "gross-profit", apply=True)
            canceled = store.action(COMPANY, "CreditNotes", 1, "Cancel")
            self.assertEqual(canceled["DocumentLines"][0]["GrossProfit"], 15)
            self.assertEqual(self.journal(store, "ttARCredItnote", 2),
                             {"INV-W1": (0, 15), "510300": (15, 0), "130000": (30, 0), "410000": (0, 30)})
            again = self.create(store, "CreditNotes", CardCode="C", DocumentLines=[base])
            self.assertEqual(again["DocumentLines"][0]["GrossProfitTotalBasePrice"], 15)
            self.assertEqual(store.recalculate_costs(COMPANY, "gross-profit", apply=True)["Sales"], [])

    def test_warehouse_average_transfer_and_receipt_cancellation(self):
        config = self.configure("perpetual", "warehouse")
        self.assertEqual(config.returncode, 0, config.stderr)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            with self.assertRaisesRegex(StateError, "UnitPrice"):
                self.movement(store, "InventoryGenEntries", 1)
            self.assertEqual(store.list(COMPANY, "InventoryGenEntries"), [])
            po = self.create(store, "PurchaseOrders", CardCode="V", DocumentLines=[self.line(10, UnitPrice=2)])
            receipt = self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocDate="2025-01-01", DocumentLines=[
                {"BaseType": 22, "BaseEntry": po["DocEntry"], "BaseLine": 0, "Quantity": 10},
            ])
            self.assertEqual(receipt["DocumentLines"][0]["UnitPrice"], 2)
            self.assertEqual(self.journal(store, "ttPurchaseDeliveryNote", 1), {"INV-W1": (20, 0), "GRPO": (0, 20)})
            self.movement(store, "InventoryGenEntries", 10, UnitPrice=4)
            self.movement(store, "InventoryGenEntries", 2, "W2", UnitPrice=8)
            self.movement(store, "InventoryGenExits", 3)
            transfer = self.create(store, "StockTransfers", FromWarehouse="W1", ToWarehouse="W2",
                                   StockTransferLines=[{"ItemCode": "I", "Quantity": 4}])
            self.assertEqual(self.balances(store), [("W1", 13, 3), ("W2", 6, 4.666667)])
            self.assertEqual(self.journal(store, "ttTransferBetweenWarehouses", transfer["DocEntry"]),
                             {"INV-W1": (0, 12), "INV-W2": (12, 0)})
            journals = store.list(COMPANY, "JournalEntries")
            with self.assertRaisesRegex(StateError, "Insufficient stock"):
                self.create(store, "InventoryGenExits", DocumentLines=[self.line(1), self.line(14)])
            self.assertEqual(store.list(COMPANY, "JournalEntries"), journals)
            self.assertEqual(self.balances(store), [("W1", 13, 3), ("W2", 6, 4.666667)])
            store.action(COMPANY, "PurchaseDeliveryNotes", receipt["DocEntry"], "Cancel")
            self.assertEqual(self.journal(store, "ttPurchaseDeliveryNote", 2),
                             {"GRPO": (20, 0), "INV-W1": (0, 30), "510500": (10, 0)})
            count = self.create(store, "InventoryCountings", InventoryCountingLines=[
                {"ItemCode": "I", "WarehouseCode": "W1", "Counted": "tYES", "CountedQuantity": 5},
            ])
            posting = self.create(store, "InventoryPostings", InventoryPostingLines=[
                {"BaseType": 1470000065, "BaseEntry": count["DocumentEntry"], "BaseLine": 1},
            ])
            self.assertEqual(self.journal(store, "ttInventoryPosting", posting["DocumentEntry"]),
                             {"INV-W1": (6, 0), "510400": (0, 6)})
            self.assertEqual(self.balances(store), [("W1", 5, 3), ("W2", 6, 4.666667)])

        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        self.assertIn("before this company records stock", self.configure("perpetual", "company").stderr)
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            path = query("JournalEntries", filter="OriginalJournal eq SAPB1.TransTypesEnum'ttTransferBetweenWarehouses'")
            status, body, _ = client.request(path)
            self.assertEqual(status, 200, body)
            journal, = body["value"]
            status, body, _ = client.request(f"JournalEntries({journal['JdtNum']})")
            self.assertEqual((status, body["Original"], body["BaseReference"]), (200, transfer["DocEntry"], "1"))

        with self.export() as db:
            balances = db.execute("""SELECT LocCode, SUM(InQty - OutQty), SUM(TransValue) FROM OIVL
                                     JOIN IVL1 USING (TransSeq) GROUP BY LocCode ORDER BY LocCode""").fetchall()
            self.assertEqual(balances, [("W1", 5, 15), ("W2", 6, 28)])
            self.assertEqual(db.execute("""SELECT OJDT.TransType, SUM(Debit), SUM(Credit) FROM OWTR
                                          JOIN OJDT USING (TransId) JOIN JDT1 USING (TransId)
                                          GROUP BY OJDT.TransId, OJDT.TransType""").fetchall(), [("67", 12, 12)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM OJDT").fetchone(), (7,))

    def test_nonperpetual_company_cost_follows_uom_and_uses_no_journals(self):
        self.assertEqual(self.configure("nonperpetual", "company").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            tonne, bag = [self.create(store, "UnitOfMeasurements", Code=code, Name=code)["AbsEntry"] for code in ("T", "BAG")]
            group = self.create(store, "UnitOfMeasurementGroups", Code="CEMENT", Name="Cement", BaseUoM=tonne,
                                UoMGroupDefinitionCollection=[{"AlternateUoM": bag, "AlternateQuantity": 20, "BaseQuantity": 1}])
            store.patch(COMPANY, "Items", "I", {"UoMGroupEntry": group["AbsEntry"]})
            self.movement(store, "InventoryGenEntries", 40, UnitPrice=1, UoMEntry=bag)
            self.movement(store, "InventoryGenEntries", 2, "W2", UnitPrice=60)
            self.movement(store, "InventoryGenExits", 2, "W2")
            self.assertEqual(self.balances(store), [("W1", 2, 40), ("W2", 0, 40)])
            self.assertEqual(store.list(COMPANY, "JournalEntries"), [])
        with self.export() as db:
            self.assertEqual(db.execute("SELECT TransValue FROM IVL1 ORDER BY TransSeq").fetchall(), [(40,), (120,), (-80,)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM OJDT").fetchone(), (0,))

    def test_rounding_reconciles_when_the_last_unit_leaves(self):
        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.movement(store, "InventoryGenEntries", 2, UnitPrice="0.333333")
            self.movement(store, "InventoryGenEntries", 1, UnitPrice="0.333334")
            for _ in range(3):
                self.movement(store, "InventoryGenExits", 1)
        with self.export() as db:
            values = db.execute("SELECT TransValue FROM IVL1 ORDER BY TransSeq").fetchall()
            self.assertEqual(values, [(0.666666,), (0.333334,), (-0.333333,), (-0.333334,), (-0.333333,)])
            self.assertEqual(db.execute("SELECT OnHand FROM OITW WHERE WhsCode = 'W1'").fetchone(), (0,))

    def test_file_exports_preserve_large_six_decimal_amounts(self):
        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.movement(store, "InventoryGenEntries", 17, UnitPrice="999999999.999999")
        expected = Decimal("16999999999.999983")
        options = [CLI, "export", "--state-dir", self.state]
        csv_path, json_path, delta_path = [self.root / name for name in ("csv.zip", "json.zip", "delta.zip")]
        for format_, path in (("csv", csv_path), ("jsonl", json_path)):
            subprocess.run([*options, "--format", format_, "--output", path], check=True, capture_output=True, timeout=20)
        with zipfile.ZipFile(json_path) as bundle:
            record = json.loads(bundle.read("IVL1.jsonl"), parse_float=Decimal)
            self.assertEqual(record["TransValue"], expected)
            entry = [json.loads(line, parse_float=Decimal) for line in bundle.read("JDT1.jsonl").splitlines()]
            self.assertEqual(sum(row["Debit"] for row in entry), expected)
            self.assertEqual(sum(row["Credit"] for row in entry), expected)
        subprocess.run([*options, "--format", "jsonl", "--output", delta_path, "--base", csv_path],
                       check=True, capture_output=True, timeout=20)
        with zipfile.ZipFile(delta_path) as bundle:
            self.assertEqual(bundle.read("IVL1.jsonl"), b"")
            self.assertEqual(bundle.read("JDT1.jsonl"), b"")

    def test_production_receipt_values_automatic_issue_and_output_atomically(self):
        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="F", ItemName="Output")
            self.movement(store, "InventoryGenEntries", 5, UnitPrice=2)
            self.create(store, "ProductTrees", TreeCode="F", TreeType="iProductionTree",
                        ProductTreeLines=[{"ItemCode": "I", "Quantity": 2, "IssueMethod": "im_Backflush"}])
            order = self.create(store, "ProductionOrders", ItemNo="F", Warehouse="W1", DueDate="2025-01-01", PlannedQuantity=2)
            entry = order["AbsoluteEntry"]
            store.patch(COMPANY, "ProductionOrders", entry, {"ProductionOrderStatus": "boposReleased"})
            receipt = {"BaseType": 202, "BaseEntry": entry, "Quantity": 1}
            with self.assertRaisesRegex(StateError, "UnitPrice"):
                self.create(store, "InventoryGenEntries", DocumentLines=[receipt])
            self.assertEqual(store.list(COMPANY, "InventoryGenExits"), [])
            self.assertEqual(self.balances(store)[0], ("W1", 5, 2))
            document = self.create(store, "InventoryGenEntries", DocumentLines=[{**receipt, "UnitPrice": 4}])
            issue, = store.list(COMPANY, "InventoryGenExits")
            self.assertEqual(self.journal(store, "ttGeneralReleaseFromStock", issue["DocEntry"]),
                             {"120000": (4, 0), "INV-W1": (0, 4)})
            self.assertEqual(self.journal(store, "ttGeneralReceiptToStock", document["DocEntry"]),
                             {"INV-W1": (4, 0), "120000": (0, 4)})
            self.assertEqual(self.balances(store)[0], ("W1", 3, 2))

    def test_fifo_transfer_keeps_layer_age_and_issue_crosses_receipt_costs(self):
        config = self.configure("perpetual", "warehouse", "fifo")
        self.assertEqual(config.returncode, 0, config.stderr)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.movement(store, "InventoryGenEntries", 2, UnitPrice=10)
            self.movement(store, "InventoryGenEntries", 3, UnitPrice=20)
            self.movement(store, "InventoryGenEntries", 2, "W2", UnitPrice=30)
            transfer = self.create(store, "StockTransfers", FromWarehouse="W1", ToWarehouse="W2",
                                   StockTransferLines=[{"ItemCode": "I", "Quantity": 3}])
            self.assertEqual(self.journal(store, "ttTransferBetweenWarehouses", transfer["DocEntry"]),
                             {"INV-W1": (0, 40), "INV-W2": (40, 0)})
            with self.assertRaisesRegex(StateError, "Insufficient stock"):
                self.create(store, "InventoryGenExits", DocumentLines=[self.line(1, "W2"), self.line(5, "W2")])
            issue = self.movement(store, "InventoryGenExits", 4, "W2")
            self.assertEqual(self.journal(store, "ttGeneralReleaseFromStock", issue["DocEntry"]),
                             {"510200": (70, 0), "INV-W2": (0, 70)})
            self.assertEqual(self.balances(store), [("W1", 2, 20), ("W2", 1, 30)])
            with self.assertRaisesRegex(StateError, "before its first stock movement"):
                store.patch(COMPANY, "Items", "I", {"CostAccountingMethod": "bis_MovingAverage"})

        with self.export() as db:
            rows = db.execute("""SELECT LayerOutQ, CalcPrice, TransValue FROM OIVL JOIN IVL1 USING (TransSeq)
                                 WHERE TransType = 60 ORDER BY CalcPrice""").fetchall()
            self.assertEqual(rows, [(2, 10, -20), (1, 20, -20), (1, 30, -30)])
            self.assertEqual(db.execute("SELECT LocCode, OpenQty, OpenValue FROM OIVQ ORDER BY LocCode").fetchall(),
                             [("W1", 2, 40), ("W2", 1, 30)])
            self.assertEqual(db.execute("SELECT DISTINCT CostMethod FROM OIVL").fetchall(), [("F",)])

    def test_fifo_company_scope_and_linked_return_prefer_the_base_receipt(self):
        result = self.configure("nonperpetual", "company", "fifo")
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.movement(store, "InventoryGenEntries", 3, UnitPrice=10)
            order = self.create(store, "PurchaseOrders", CardCode="V", DocumentLines=[self.line(2, "W2", UnitPrice=30)])
            receipt = self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocumentLines=[
                {"BaseType": 22, "BaseEntry": order["DocEntry"], "BaseLine": 0, "Quantity": 2},
            ])
            self.create(store, "PurchaseReturns", CardCode="V", DocumentLines=[
                {"BaseType": 20, "BaseEntry": receipt["DocEntry"], "BaseLine": 0, "Quantity": 1},
            ])
            self.movement(store, "InventoryGenExits", 1, "W2")
            self.assertEqual(store.list(COMPANY, "JournalEntries"), [])
        with self.export() as db:
            self.assertEqual(db.execute("""SELECT TransType, TransValue FROM OIVL JOIN IVL1 USING (TransSeq)
                                          WHERE OutQty > 0 ORDER BY TransSeq""").fetchall(), [(21, -30), (60, -10)])
            self.assertEqual(db.execute("SELECT LocCode, OpenQty, OpenValue FROM OIVQ ORDER BY LayerID").fetchall(),
                             [("", 2, 20), ("", 1, 30)])

    def test_per_item_standard_cost_posts_purchase_and_transfer_variances(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "fifo").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            store.patch(COMPANY, "Items", "I", {
                "CostAccountingMethod": "bis_Standard", "AvgStdPrice": 10,
                "ItemWarehouseInfoCollection": [{"WarehouseCode": "W2", "StandardAveragePrice": 14}],
            })
            item = store.get(COMPANY, "Items", "I")
            self.assertEqual((item["CostAccountingMethod"], item["AvgStdPrice"]), ("bis_Standard", 10))
            self.assertEqual(self.balances(store), [("W1", 0, 10), ("W2", 0, 14)])
            order = self.create(store, "PurchaseOrders", CardCode="V", DocumentLines=[self.line(5, UnitPrice=12)])
            self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocumentLines=[
                {"BaseType": 22, "BaseEntry": order["DocEntry"], "BaseLine": 0, "Quantity": 5},
            ])
            self.assertEqual(self.journal(store, "ttPurchaseDeliveryNote", 1),
                             {"GRPO": (0, 60), "INV-W1": (50, 0), "510600": (10, 0)})
            extra = self.create(store, "PurchaseOrders", CardCode="V", DocumentLines=[self.line(1, UnitPrice=7)])
            cancellable = self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocumentLines=[
                {"BaseType": 22, "BaseEntry": extra["DocEntry"], "BaseLine": 0, "Quantity": 1},
            ])
            store.action(COMPANY, "PurchaseDeliveryNotes", cancellable["DocEntry"], "Cancel")
            self.assertEqual(self.journal(store, "ttPurchaseDeliveryNote", 3),
                             {"GRPO": (7, 0), "INV-W1": (0, 10), "510600": (3, 0)})
            transfer = self.create(store, "StockTransfers", FromWarehouse="W1", ToWarehouse="W2",
                                   StockTransferLines=[{"ItemCode": "I", "Quantity": 2}])
            self.assertEqual(self.journal(store, "ttTransferBetweenWarehouses", transfer["DocEntry"]),
                             {"INV-W1": (0, 20), "INV-W2": (28, 0), "510600": (0, 8)})
            self.movement(store, "InventoryGenExits", 1, "W2")
            self.assertEqual(self.balances(store), [("W1", 3, 10), ("W2", 1, 14)])
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            path = query("Items", filter="CostAccountingMethod eq SAPB1.BoInventorySystem'bis_Standard'",
                         select="ItemCode,AvgStdPrice")
            status, body, _ = client.request(path)
            self.assertEqual((status, body["value"]), (200, [{"ItemCode": "I", "AvgStdPrice": 10}]))
        with self.export() as db:
            self.assertEqual(db.execute("""SELECT LocCode, SUM(TransValue) FROM OIVL JOIN IVL1 USING (TransSeq)
                                          GROUP BY LocCode ORDER BY LocCode""").fetchall(), [("W1", 30), ("W2", 14)])
            self.assertEqual(db.execute("SELECT EvalSystem, AvgPrice FROM OITM").fetchall(), [("S", 10)])

    def test_batch_cost_spans_warehouses_and_revaluation_splits_issued_units(self):
        self.assertEqual(self.configure("perpetual", "warehouse", "serial-batch").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.assertEqual(store.get(COMPANY, "Items", "I")["CostAccountingMethod"], "bis_MovingAverage")
            self.create(store, "Items", ItemCode="B", ItemName="Batch item", ManageBatchNumbers="tYES")

            def batch(quantity, warehouse, **line):
                return self.line(quantity, warehouse, ItemCode="B",
                                 BatchNumbers=[{"BatchNumber": "LOT-1", "Quantity": quantity}], **line)

            for quantity, cost, warehouse in ((10, 10, "W1"), (10, 30, "W2")):
                self.create(store, "InventoryGenEntries", DocumentLines=[batch(quantity, warehouse, Price=cost)])
            self.create(store, "InventoryGenExits", DocumentLines=[batch(5, "W1")])
            self.assertEqual(self.journal(store, "ttGeneralReleaseFromStock", 1), {"510200": (100, 0), "INV-W1": (0, 100)})
            self.create(store, "InventoryGenEntries", DocumentLines=[batch(5, "W1", Price=50)])
            self.assertEqual(self.journal(store, "ttGeneralReceiptToStock", 3),
                             {"INV-W1": (160, 0), "INV-W2": (60, 0), "510500": (30, 0), "510100": (0, 250)})
            self.create(store, "StockTransfers", FromWarehouse="W1", ToWarehouse="W2", StockTransferLines=[
                {"ItemCode": "B", "Quantity": 2, "BatchNumbers": [{"BatchNumber": "LOT-1", "Quantity": 2}]},
            ])
            self.assertEqual(self.journal(store, "ttTransferBetweenWarehouses", 1), {"INV-W1": (0, 52), "INV-W2": (52, 0)})
            number, = store.list(COMPANY, "BatchNumberDetails")
            tracking = number["DocEntry"]

        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            line = {"ItemCode": "B", "SNBLinesCollection": [{"SnbAbsEntry": tracking, "NewCost": 30}]}
            path = "MaterialRevaluation"
            status, body, _ = client.request(path, method="POST", payload={"RevalType": "P", "MaterialRevaluationLines": [line, line]})
            self.assertEqual(status, 400, body)
            status, body, _ = client.request(path, method="POST", payload={"RevalType": "P", "MaterialRevaluationLines": [line]})
            self.assertEqual(status, 201, body)
            detail = body["MaterialRevaluationLines"][0]["SNBLinesCollection"][0]
            self.assertEqual((body["DocEntry"], detail["CurrentCost"], detail["NewCost"],
                              detail["DebitCredit"], detail["RevalAmountToStock"]), (1, 26, 30, 100, 80))
            self.assertEqual(client.request("MaterialRevaluation(1)")[0], 200)

        with closing(Store(self.database)) as store:
            self.assertEqual(self.journal(store, "ttInventoryValuation", 1),
                             {"INV-W1": (32, 0), "INV-W2": (48, 0), "510500": (20, 0), "510700": (0, 100)})
        with self.export() as db:
            self.assertEqual(db.execute("SELECT Quantity, QuantOut, CostTotal, Balance FROM OBTN").fetchall(), [(25, 5, 750, 600)])
            self.assertEqual(db.execute("""SELECT OIVL.LocCode, OBVL.Quantity, OBVL.TransValue FROM OBVL
                                          JOIN OIVL ON OIVL.TransSeq = OBVL.AbsEntry WHERE OBVL.DocType = 162
                                          ORDER BY OIVL.LocCode""").fetchall(), [("W1", 0, 32), ("W2", 0, 48)])
            self.assertEqual(db.execute("SELECT SnbAbsEnt, DebCred, RToStock FROM MRV3").fetchall(), [(tracking, 100, 80)])

    def test_serial_cost_is_independent_and_debit_credit_can_adjust_an_issued_number(self):
        self.assertEqual(self.configure("perpetual", "company").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            with self.assertRaisesRegex(StateError, "requires batch or serial management"):
                store.patch(COMPANY, "Items", "I", {"CostAccountingMethod": "bis_SNB"})
            self.create(store, "Items", ItemCode="S", ItemName="Serial item", ManageSerialNumbers="tYES",
                        CostAccountingMethod="bis_SNB")

            def serial(name, price=None):
                line = self.line(1, ItemCode="S", SerialNumbers=[{"InternalSerialNumber": name}])
                if price is not None:
                    line["UnitPrice"] = price
                return line

            self.create(store, "InventoryGenEntries", DocumentLines=[serial("A", 12), serial("B", 30)])
            self.create(store, "InventoryGenExits", DocumentLines=[serial("B")])
            self.assertEqual(self.journal(store, "ttGeneralReleaseFromStock", 1), {"INV-W1": (0, 30), "510200": (30, 0)})
            issued = store.list(COMPANY, "SerialNumberDetails")[1]["DocEntry"]
            unchanged = self.create(store, "MaterialRevaluation", RevalType="P", MaterialRevaluationLines=[
                {"ItemCode": "S", "SNBLinesCollection": [{"SnbAbsEntry": issued, "NewCost": 500}]},
            ])
            self.assertIsNone(unchanged["TransNum"])
            value_only = self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[
                {"ItemCode": "S", "SNBLinesCollection": [{"SnbAbsEntry": issued, "DebitCredit": 5}]},
            ])
            self.assertEqual(self.journal(store, "ttInventoryValuation", value_only["DocEntry"]),
                             {"510500": (5, 0), "510700": (0, 5)})
            self.create(store, "InventoryGenEntries", DocumentLines=[serial("B", 44)])
        with self.export() as db:
            self.assertEqual(db.execute("SELECT DistNumber, CostTotal, Balance FROM OSRN ORDER BY DistNumber").fetchall(),
                             [("A", 12, 12), ("B", 44, 44)])

    def test_revaluation_updates_average_standard_and_fifo_without_quantity_changes(self):
        self.assertEqual(self.configure("perpetual", "warehouse").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="F", ItemName="FIFO", CostAccountingMethod="bis_FIFO")
            self.create(store, "Items", ItemCode="S", ItemName="STD", CostAccountingMethod="bis_Standard")
            self.movement(store, "InventoryGenEntries", 10, Price=5)
            for price in (4, 10):
                self.create(store, "InventoryGenEntries", DocumentLines=[self.line(2, ItemCode="F", Price=price)])
            average = {"ItemCode": "I", "WarehouseCode": "W1", "Price": 7}
            standard = {"ItemCode": "S", "WarehouseCode": "W1", "Price": 6}
            with self.assertRaisesRegex(StateError, "distinct layer"):
                self.create(store, "MaterialRevaluation", MaterialRevaluationLines=[average, {
                    "ItemCode": "F", "WarehouseCode": "W1",
                    "FIFOLayers": [{"LayerID": 1, "TransactionSequenceNum": 4, "Price": 7}],
                }])
            self.assertEqual(self.balances(store)[0], ("W1", 10, 5))
            price_doc = self.create(store, "MaterialRevaluation", MaterialRevaluationLines=[average, standard, {
                "ItemCode": "F", "WarehouseCode": "W1", "FIFOLayers": [
                    {"LayerID": 1, "TransactionSequenceNum": 2, "Price": 7},
                ],
            }])
            self.assertEqual(price_doc["DocEntry"], 1)
            self.assertEqual(self.journal(store, "ttInventoryValuation", 1), {"INV-W1": (26, 0), "510700": (0, 26)})
            debit_doc = self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[{
                "ItemCode": "I", "WarehouseCode": "W1", "Quantity": 20, "DebitCredit": 40,
            }])
            self.assertEqual(self.journal(store, "ttInventoryValuation", debit_doc["DocEntry"]),
                             {"INV-W1": (20, 0), "510500": (20, 0), "510700": (0, 40)})
            self.assertEqual(self.balances(store)[0], ("W1", 10, 9))
            self.create(store, "InventoryGenEntries", DocumentLines=[self.line(2, ItemCode="S")])
            self.create(store, "MaterialRevaluation", MaterialRevaluationLines=[
                {"ItemCode": "S", "WarehouseCode": "W1", "Price": 8},
            ])
            self.create(store, "InventoryGenExits", DocumentLines=[self.line(1, ItemCode="S"), self.line(1, ItemCode="F")])
        with self.export() as db:
            self.assertEqual(db.execute("""SELECT ItemCode, InQty, OutQty, TransValue FROM OIVL JOIN IVL1 USING (TransSeq)
                                          WHERE TransType = 60 ORDER BY ItemCode""").fetchall(), [("F", 0, 1, -7), ("S", 0, 1, -8)])
            self.assertEqual(db.execute("""SELECT SUM(InQty), SUM(OutQty), SUM(TransValue) FROM OIVL
                                          JOIN IVL1 USING (TransSeq) WHERE TransType = 162""").fetchone(), (0, 0, 50))
            self.assertEqual(db.execute("SELECT IVLLayerID, RToStock FROM MRV2").fetchall(), [(1, 6)])

    def test_nonperpetual_debit_credit_adjusts_the_average_report_only(self):
        self.assertEqual(self.configure("nonperpetual", "company").returncode, 0)
        with closing(Store(self.database)) as store:
            self.setup_masters(store)
            self.create(store, "Items", ItemCode="F", ItemName="FIFO", CostAccountingMethod="bis_FIFO")
            self.movement(store, "InventoryGenEntries", 2, Price=10)
            self.create(store, "InventoryGenEntries", DocumentLines=[self.line(2, ItemCode="F", Price=5)])
            with self.assertRaisesRegex(StateError, "supports Inventory Debit/Credit"):
                self.create(store, "MaterialRevaluation", MaterialRevaluationLines=[{"ItemCode": "I", "Price": 15}])
            document = self.create(store, "MaterialRevaluation", RevalType="M", MaterialRevaluationLines=[
                {"ItemCode": "I", "Quantity": 5, "DebitCredit": 10},
                {"ItemCode": "F", "Quantity": 2, "DebitCredit": 10},
            ])
            self.assertIsNone(document["TransNum"])
            self.assertEqual(self.balances(store)[0], ("W1", 2, 15))
        with self.export() as db:
            self.assertEqual(db.execute("SELECT OpenValue FROM OIVQ").fetchall(), [(10,)])
            self.assertEqual(db.execute("SELECT ItemCode, RToStock FROM MRV1 ORDER BY LineNum").fetchall(), [("I", 10), ("F", 0)])
