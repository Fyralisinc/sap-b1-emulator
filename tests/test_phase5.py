"""Verify quantity-only document chains through the loopback HTTPS service."""

import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server
from test_phase2 import OTHER, READER, query


ORDERS = "Orders"
DELIVERIES = "DeliveryNotes"
INVOICES = "Invoices"
AP_INVOICES = "PurchaseInvoices"
CREDITS = "PurchaseCreditNotes"
PRODUCTION = "ProductionOrders"
RECEIPTS = "PurchaseDeliveryNotes"
RETURNS = "PurchaseReturns"
ENTRIES = "InventoryGenEntries"
EXITS = "InventoryGenExits"
OPEN = "bost_Open"
CLOSED = "bost_Close"


class PhaseFiveAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="b1emu-phase5-")
        self.addCleanup(temporary.cleanup)
        self.state_dir = Path(temporary.name) / "state"
        self.configure("init", CREDENTIALS)

    def configure(self, command, account, *options):
        subprocess.run([
            CLI, command, "--state-dir", self.state_dir,
            "--company", account["CompanyDB"], "--username", account["UserName"],
            "--password", account["Password"], *options,
        ], check=True, capture_output=True, text=True, timeout=20)

    def request(self, client, expected, path, **kwargs):
        status, body, headers = client.request(path, **kwargs)
        self.assertEqual(status, expected, f"{path}: {body}")
        return body, headers

    def login(self, url, account=CREDENTIALS):
        client = ServiceClient(url, self.state_dir)
        self.request(client, 200, "Login", method="POST", payload=account)
        return client

    def get(self, client, path):
        return self.request(client, 200, path)[0]

    def create(self, client, entity, payload):
        row, headers = self.request(client, 201, entity, method="POST", payload=payload)
        self.assertEqual(self.get(client, headers["Location"]), row)
        return row

    def reject(self, client, entity, payload=None, *, method="POST", status=400):
        error, _ = self.request(client, status, entity, method=method, payload=payload)
        self.assertTrue(error["error"]["message"])

    def seed(self, client):
        for partner, card_type in (("V1", "cSupplier"), ("V2", "cSupplier"),
                                   ("C1", "cCustomer"), ("C2", "cCustomer")):
            row = self.create(client, "BusinessPartners", {
                "CardCode": partner, "CardName": partner, "CardType": card_type,
            })
            self.assertEqual(row["CardType"], card_type)
        for warehouse in ("W1", "W2"):
            self.create(client, "Warehouses", {
                "WarehouseCode": warehouse, "WarehouseName": warehouse,
            })
        for item in ("I1", "I2", "FG"):
            self.create(client, "Items", {"ItemCode": item, "ItemName": item})

    @staticmethod
    def line(quantity, item="I1", warehouse="W1"):
        return {"ItemCode": item, "WarehouseCode": warehouse, "Quantity": quantity}

    @staticmethod
    def base(base_type, base_entry, quantity, **fields):
        return {"BaseType": base_type, "BaseEntry": base_entry, "BaseLine": 0,
                "Quantity": quantity, **fields}

    @staticmethod
    def document(partner, line, **fields):
        return {"CardCode": partner, "DocumentLines": [line], **fields}

    def stock(self, client, item="I1", warehouse="W1"):
        row = self.get(client, f"Items('{item}')")
        return next((line["InStock"] for line in row["ItemWarehouseInfoCollection"]
                     if line["WarehouseCode"] == warehouse), 0)

    def assert_header(self, row, entry, status=OPEN):
        for field in ("DocEntry", "DocNum"):
            self.assertIs(type(row[field]), int)
            self.assertEqual(row[field], entry)
        self.assertEqual(row["DocumentStatus"], status)
        date.fromisoformat(row["DocDate"])
        datetime.fromisoformat(f"{row['UpdateDate']}T{row['UpdateTime']}")

    def assert_open(self, client, entity, entry, remaining, status):
        row = self.get(client, f"{entity}({entry})")
        self.assertEqual(row["DocumentStatus"], status)
        line, = row["DocumentLines"]
        self.assertEqual((line["RemainingOpenQuantity"], line["LineStatus"]), (remaining, status))

    def test_purchasing_and_credit_share_the_receipt_copy_budget(self):
        with running_server(self.state_dir, page_size=1) as url:
            writer = self.login(url)
            self.seed(writer)
            order = self.create(writer, "PurchaseOrders", self.document("V1", self.line(12)))
            receipt = self.create(writer, RECEIPTS,
                                  self.document("V1", self.base(22, order["DocEntry"], 10)))
            entry = receipt["DocEntry"]
            self.assertEqual(self.stock(writer), 10)
            self.create(writer, RETURNS, self.document("V1", self.base(20, entry, 1)))
            for partner, base_entry, quantity in (("V2", entry, 1), ("V1", 999, 1), ("V1", entry, 10)):
                self.reject(writer, AP_INVOICES,
                            self.document(partner, self.base(20, base_entry, quantity)))
            invoice_line = self.base(20, entry, 4)
            invoice = self.create(writer, AP_INVOICES, self.document("V1", invoice_line))
            self.assert_header(invoice, 1)
            self.assertEqual(invoice["DocumentLines"], [{
                "LineNum": 0, **self.line(4), **invoice_line,
            }])
            self.assertEqual(self.get(writer, f"{RECEIPTS}({entry})")["DocumentStatus"], OPEN)
            self.assertEqual(self.stock(writer), 9)
            self.reject(writer, f"{RECEIPTS}({entry})/Cancel")
            self.reject(writer, RETURNS, self.document("V1", self.base(20, entry, 6)))
            self.create(writer, RETURNS, self.document("V1", self.base(20, entry, 2)))
            self.assertEqual(self.stock(writer), 7)

            credit_line = self.base(18, invoice["DocEntry"], 2, WithoutInventoryMovement="tYES")
            self.reject(writer, CREDITS, self.document("V1", {**credit_line, "WithoutInventoryMovement": "Y"}))
            self.reject(writer, CREDITS, self.document("V2", credit_line))
            credit = self.create(writer, CREDITS, self.document("V1", credit_line))
            self.assert_header(credit, 1)
            self.assertEqual(credit["DocumentLines"], [{"LineNum": 0, **self.line(2), **credit_line}])
            self.reject(writer, CREDITS, self.document("V1", {**credit_line, "Quantity": 3}))
            self.assert_header(self.create(writer, CREDITS, self.document("V1", credit_line)), 2)
            self.assertEqual(self.stock(writer), 7)

            self.reject(writer, RETURNS, self.document("V1", self.base(20, entry, 4)))
            self.reject(writer, AP_INVOICES, self.document("V1", self.base(20, entry, 4)))
            second = self.create(writer, AP_INVOICES, self.document("V1", self.base(20, entry, 3)))
            self.assert_header(second, 2)
            self.reject(writer, RETURNS, self.document("V1", self.base(20, entry, 1)))
            self.reject(writer, AP_INVOICES, self.document("V1", self.base(20, entry, 1)))
            saved_receipt = self.get(writer, f"{RECEIPTS}({entry})")
            self.assertEqual(saved_receipt["DocumentStatus"], CLOSED)
            self.assertEqual(saved_receipt["DocumentLines"], receipt["DocumentLines"])
            self.assertEqual(self.stock(writer), 7)

            self.reject(writer, AP_INVOICES, self.document("C1", self.line(2)))
            direct = self.create(writer, AP_INVOICES, self.document("V1", self.line(2)))
            self.assert_header(direct, 3)
            self.assertEqual(direct["DocumentLines"], [{"LineNum": 0, **self.line(2)}])
            self.assertEqual(self.stock(writer), 9)
            page = self.get(writer, query(
                AP_INVOICES, filter="CardCode eq 'V1'", orderby="DocNum desc",
                skip=1, top=2, select="DocEntry,DocumentLines",
            ))
            self.assertEqual(page["value"], [{"DocEntry": 2, "DocumentLines": second["DocumentLines"]}])
            last_page = self.get(writer, page["@odata.nextLink"])
            self.assertEqual(last_page["value"], [{"DocEntry": 1, "DocumentLines": invoice["DocumentLines"]}])
            self.assertNotIn("@odata.nextLink", last_page)

        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.assertEqual(self.get(writer, f"{RECEIPTS}({entry})"), saved_receipt)
            self.assertEqual(self.get(writer, f"{CREDITS}(1)"), credit)
            self.assertEqual(self.stock(writer), 9)

    def test_multiline_purchasing_tracks_receipt_copy_and_credit_by_line(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            order = self.create(writer, "PurchaseOrders", {"CardCode": "V1", "DocumentLines": [
                self.line(7), self.line(5, "I2", "W2"),
            ]})
            order_entry = order["DocEntry"]
            first = self.base(22, order_entry, 4)
            second = self.base(22, order_entry, 5, BaseLine=1)
            self.reject(writer, RECEIPTS, {"CardCode": "V1", "DocumentLines": [second, {**second, "Quantity": 1}]})
            self.assertEqual(self.get(writer, f"PurchaseOrders({order_entry})"), order)
            self.assertEqual(self.get(writer, RECEIPTS)["value"], [])
            self.assertEqual(self.stock(writer, "I2", "W2"), 0)

            receipt = self.create(writer, RECEIPTS, {"CardCode": "V1", "DocumentLines": [second, first]})
            entry = receipt["DocEntry"]
            self.assertEqual([line["BaseLine"] for line in receipt["DocumentLines"]], [1, 0])
            self.assertEqual([line["RemainingOpenQuantity"] for line in self.get(writer, f"PurchaseOrders({order_entry})")["DocumentLines"]],
                             [3, 0])
            returns = self.create(writer, RETURNS, {"CardCode": "V1", "DocumentLines": [
                self.base(20, entry, 1), self.base(20, entry, 1, BaseLine=1),
            ]})
            self.assertEqual([line["BaseLine"] for line in returns["DocumentLines"]], [0, 1])
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (3, 4))
            self.reject(writer, AP_INVOICES, self.document("V1", self.base(20, entry, 4, BaseLine=1)))
            invoice = self.create(writer, AP_INVOICES, {"CardCode": "V1", "DocumentLines": [
                self.base(20, entry, 3, BaseLine=1), self.base(20, entry, 4),
            ]})
            self.assertEqual(self.get(writer, f"{RECEIPTS}({entry})")["DocumentStatus"], CLOSED)
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (3, 4))
            self.reject(writer, f"{RECEIPTS}({entry})/Cancel")
            invoice_entry = invoice["DocEntry"]
            credit1 = self.base(18, invoice_entry, 2, BaseLine=1, WithoutInventoryMovement="tYES")
            credit2 = self.base(18, invoice_entry, 3, BaseLine=0, WithoutInventoryMovement="tYES")
            credit = self.create(writer, CREDITS, {"CardCode": "V1", "DocumentLines": [credit1, credit2]})
            self.assertEqual([line["BaseLine"] for line in credit["DocumentLines"]], [1, 0])
            self.reject(writer, CREDITS, self.document("V1", {**credit2, "Quantity": 1}))
            self.create(writer, CREDITS, self.document("V1", credit1))
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (3, 4))

        report = self.state_dir.parent / "purchasing.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", report],
                       check=True, capture_output=True, timeout=10)
        with closing(sqlite3.connect(report)) as db:
            self.assertEqual(db.execute("""
                SELECT inv.LineNum, receipt.BaseLine, po.ItemCode
                FROM PCH1 inv JOIN PDN1 receipt
                  ON inv.BaseType = 20 AND inv.BaseEntry = receipt.DocEntry AND inv.BaseLine = receipt.LineNum
                JOIN POR1 po ON receipt.BaseType = 22 AND receipt.BaseEntry = po.DocEntry AND receipt.BaseLine = po.LineNum
                ORDER BY inv.LineNum
            """).fetchall(), [(0, 0, "I1"), (1, 1, "I2")])

    def test_multiline_receipt_cancellation_reopens_exact_order_lines_atomically(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            order = self.create(writer, "PurchaseOrders", {"CardCode": "V1", "DocumentLines": [
                self.line(4), self.line(3, "I2", "W2"),
            ]})
            other = self.create(writer, "PurchaseOrders", self.document("V1", self.line(1, "I2", "W1")))
            entry = order["DocEntry"]
            receipt = self.create(writer, RECEIPTS, {"CardCode": "V1", "DocumentLines": [
                self.base(22, entry, 4), {"BaseType": 22, "BaseEntry": entry, "BaseLine": 1},
                self.base(22, other["DocEntry"], 1), self.line(2, "FG", "W2"),
            ]})
            self.assertNotIn("BaseEntry", receipt["DocumentLines"][-1])
            self.assertEqual(self.get(writer, f"PurchaseOrders({entry})")["DocumentStatus"], CLOSED)
            self.create(writer, EXITS, {"DocumentLines": [self.line(1, "FG", "W2")]})
            path = f"{RECEIPTS}({receipt['DocEntry']})/Cancel"
            self.reject(writer, path)
            self.assertEqual([row["DocEntry"] for row in self.get(writer, RECEIPTS)["value"]], [receipt["DocEntry"]])
            self.assertEqual(self.get(writer, f"{RECEIPTS}({receipt['DocEntry']})"), receipt)
            self.assertEqual(self.get(writer, f"PurchaseOrders({entry})")["DocumentStatus"], CLOSED)
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (4, 3))

            self.create(writer, ENTRIES, {"DocumentLines": [self.line(1, "FG", "W2")]})
            self.request(writer, 204, path, method="POST")
            reversal = self.get(writer, f"{RECEIPTS}(2)")
            self.assertEqual(reversal["CancelStatus"], "csCancellation")
            self.assertEqual([(line["BaseEntry"], line["BaseLine"]) for line in reversal["DocumentLines"]],
                             [(receipt["DocEntry"], number) for number in range(4)])
            reopened = self.get(writer, f"PurchaseOrders({entry})")
            self.assertEqual(reopened["DocumentStatus"], OPEN)
            self.assertEqual([line["RemainingOpenQuantity"] for line in reopened["DocumentLines"]], [4, 3])
            self.assert_open(writer, "PurchaseOrders", other["DocEntry"], 1, OPEN)
            self.assertEqual([self.stock(writer, item, whs) for item, whs in (("I1", "W1"), ("I2", "W2"), ("I2", "W1"), ("FG", "W2"))],
                             [0, 0, 0, 0])

    def test_purchase_invoice_can_mix_order_and_receipt_lines(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            order = self.create(writer, "PurchaseOrders", {"CardCode": "V1", "DocumentLines": [
                self.line(6), self.line(5, "I2", "W2"),
            ]})
            order_entry = order["DocEntry"]
            unrelated_receipt = self.create(writer, RECEIPTS, self.document("V1", self.line(1, "I2", "W1")))
            self.assertEqual(unrelated_receipt["DocEntry"], order_entry)
            receivable = self.base(22, order_entry, 2)
            receipt = self.create(writer, RECEIPTS, self.document("V1", receivable))
            receipt_entry = receipt["DocEntry"]
            from_order = self.base(22, order_entry, 4, BaseLine=1)
            from_receipt = self.base(20, receipt_entry, 2)
            invoice = self.create(writer, AP_INVOICES, {"CardCode": "V1", "DocumentLines": [
                from_order, from_receipt,
            ]})
            self.assertEqual(invoice["DocumentLines"], [
                {"LineNum": 0, **self.line(4, "I2", "W2"), **from_order},
                {"LineNum": 1, **self.line(2), **from_receipt},
            ])
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (2, 4))
            self.assertEqual(self.get(writer, f"{RECEIPTS}({receipt_entry})")["DocumentStatus"], CLOSED)
            self.request(writer, 204, f"{RECEIPTS}({order_entry})/Cancel", method="POST")
            self.assertEqual(self.stock(writer, "I2", "W1"), 0)
            self.reject(writer, RECEIPTS, self.document("V1", from_order))
            self.reject(writer, f"PurchaseOrders({order_entry})/Cancel")
            remaining_receipt = self.create(writer, RECEIPTS,
                                            self.document("V1", self.base(22, order_entry, 1, BaseLine=1)))
            self.create(writer, AP_INVOICES, self.document("V1", self.base(22, order_entry, 4)))
            self.assertEqual(self.get(writer, f"PurchaseOrders({order_entry})")["DocumentStatus"], CLOSED)
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (6, 5))
            self.request(writer, 204, f"{RECEIPTS}({remaining_receipt['DocEntry']})/Cancel", method="POST")
            order_line = self.get(writer, f"PurchaseOrders({order_entry})")["DocumentLines"][1]
            self.assertEqual(order_line["RemainingOpenQuantity"], 1)
            self.assertEqual(self.stock(writer, "I2", "W2"), 4)

    def test_stock_changing_credit_memos_share_line_limits_and_roll_back_shortages(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            invoice = self.create(writer, AP_INVOICES, {"CardCode": "V1", "DocumentLines": [
                self.line(5), self.line(4, "I1", "W2"),
            ]})
            entry = invoice["DocEntry"]
            self.create(writer, EXITS, {"DocumentLines": [self.line(3, "I1", "W2")]})
            first = self.base(18, entry, 2, WithoutInventoryMovement="tNO")
            second = self.base(18, entry, 2, BaseLine=1)
            self.reject(writer, CREDITS, {"CardCode": "V1", "DocumentLines": [first, second]})
            self.assertEqual(self.get(writer, CREDITS)["value"], [])
            self.assertEqual((self.stock(writer), self.stock(writer, "I1", "W2")), (5, 1))
            self.assertEqual(self.get(writer, f"{AP_INVOICES}({entry})"), invoice)

            moving_second = {**second, "Quantity": 1}
            neutral_second = {**second, "WithoutInventoryMovement": "tYES"}
            credit = self.create(writer, CREDITS, {"CardCode": "V1", "DocumentLines": [first, moving_second, neutral_second]})
            self.assertEqual(credit["DocEntry"], 1)
            self.assertEqual(credit["DocumentLines"], [
                {"LineNum": 0, **self.line(2), **first},
                {"LineNum": 1, **self.line(1, "I1", "W2"), **moving_second, "WithoutInventoryMovement": "tNO"},
                {"LineNum": 2, **self.line(2, "I1", "W2"), **neutral_second},
            ])
            self.assertEqual((self.stock(writer), self.stock(writer, "I1", "W2")), (3, 0))
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(4, "I1", "W2")]})
            self.reject(writer, CREDITS, self.document("V1", second))
            self.create(writer, CREDITS, self.document("V1", moving_second))
            self.assertEqual(self.stock(writer, "I1", "W2"), 3)

        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.assertEqual(self.get(writer, f"{CREDITS}(1)"), credit)
            self.assertEqual((self.stock(writer), self.stock(writer, "I1", "W2")), (3, 3))

    def test_sales_dispatch_and_direct_invoicing(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            self.reject(writer, ORDERS, self.document("V1", self.line(5)))
            order = self.create(writer, ORDERS, self.document("C1", self.line(5), DocDate="2025-03-04"))
            self.assert_header(order, 1)
            self.assertEqual(order["DocDate"], "2025-03-04")
            self.assert_open(writer, ORDERS, 1, 5, OPEN)
            self.assertEqual(self.stock(writer), 0)

            self.reject(writer, DELIVERIES, self.document("C1", self.base(17, 1, 2)))
            self.assert_open(writer, ORDERS, 1, 5, OPEN)
            self.assertEqual(self.get(writer, DELIVERIES)["value"], [])
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(7)]})
            self.reject(writer, DELIVERIES, self.document("C2", self.base(17, 1, 2)))
            self.reject(writer, DELIVERIES, self.document("C1", self.base(17, 1, 6)))
            delivery_base = self.base(17, 1, 2)
            partial = self.create(writer, DELIVERIES, self.document("C1", delivery_base))
            self.assert_header(partial, 1)
            self.assertEqual(partial["DocumentLines"], [{
                "LineNum": 0, **self.line(2), **delivery_base,
                "LineStatus": OPEN, "RemainingOpenQuantity": 2,
            }])
            self.assert_open(writer, ORDERS, 1, 3, OPEN)
            self.assertEqual(self.stock(writer), 5)
            self.reject(writer, DELIVERIES, self.document("C1", self.base(17, 1, 4)))
            self.assert_header(self.create(writer, DELIVERIES,
                                           self.document("C1", self.base(17, 1, 3))), 2)
            self.assert_open(writer, ORDERS, 1, 0, CLOSED)
            self.assertEqual(self.stock(writer), 2)

            self.reject(writer, INVOICES, self.document("C2", self.base(15, 1, 1)))
            self.reject(writer, INVOICES, self.document("C1", self.base(15, 1, 3)))
            invoice_line = self.base(15, 1, 1)
            invoice = self.create(writer, INVOICES, self.document("C1", invoice_line))
            self.assert_header(invoice, 1)
            self.assertEqual(invoice["DocumentLines"], [{"LineNum": 0, **self.line(1), **invoice_line}])
            self.assert_open(writer, DELIVERIES, 1, 1, OPEN)
            self.reject(writer, INVOICES, self.document("C1", self.base(15, 1, 2)))
            self.assert_header(self.create(writer, INVOICES, self.document("C1", invoice_line)), 2)
            self.assert_open(writer, DELIVERIES, 1, 0, CLOSED)
            self.assertEqual(self.stock(writer), 2)
            self.reject(writer, INVOICES, self.document("V1", self.line(1)))
            self.reject(writer, INVOICES, self.document("C1", self.line(3)))
            direct = self.create(writer, INVOICES, self.document("C1", self.line(2)))
            self.assert_header(direct, 3)
            self.assertEqual(direct["DocumentLines"], [{"LineNum": 0, **self.line(2)}])
            self.assertEqual(self.stock(writer), 0)

    def test_sales_invoice_can_mix_order_and_delivery_lines(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            order = self.create(writer, ORDERS, {"CardCode": "C1", "DocumentLines": [
                self.line(5), self.line(4, "I2", "W2"),
            ]})
            order_entry = order["DocEntry"]
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(5), self.line(3, "I2", "W2")]})
            shipment = self.create(writer, DELIVERIES, self.document("C1", self.base(17, order_entry, 2)))
            shipment_entry = shipment["DocEntry"]
            self.assertEqual(shipment_entry, order_entry)
            from_shipment = self.base(15, shipment_entry, 2)
            from_order = self.base(17, order_entry, 4, BaseLine=1)
            payload = {"CardCode": "C1", "DocumentLines": [from_shipment, from_order]}
            self.reject(writer, INVOICES, payload)
            self.assert_open(writer, DELIVERIES, shipment_entry, 2, OPEN)
            self.assertEqual(self.get(writer, INVOICES)["value"], [])
            self.assertEqual(self.stock(writer, "I2", "W2"), 3)
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(1, "I2", "W2")]})
            invoice = self.create(writer, INVOICES, payload)
            self.assertEqual(invoice["DocumentLines"], [
                {"LineNum": 0, **self.line(2), **from_shipment},
                {"LineNum": 1, **self.line(4, "I2", "W2"), **from_order},
            ])
            self.assert_open(writer, DELIVERIES, shipment_entry, 0, CLOSED)
            self.reject(writer, DELIVERIES, self.document("C1", self.base(17, order_entry, 1, BaseLine=1)))
            remainder = {"BaseType": 17, "BaseEntry": order_entry, "BaseLine": 0}
            final = self.create(writer, INVOICES, self.document("C1", remainder))
            self.assertEqual(final["DocumentLines"][0]["Quantity"], 3)
            self.assertEqual(self.get(writer, f"{ORDERS}({order_entry})")["DocumentStatus"], CLOSED)
            self.assertEqual((self.stock(writer), self.stock(writer, "I2", "W2")), (0, 0))

        report = self.state_dir.parent / "order-invoices.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", report],
                       check=True, capture_output=True, timeout=10)
        with closing(sqlite3.connect(report)) as db:
            bases = db.execute("SELECT BaseType, BaseEntry, BaseLine FROM INV1 ORDER BY DocEntry, LineNum")
            self.assertEqual(bases.fetchall(), [(15, shipment_entry, 0), (17, order_entry, 1), (17, order_entry, 0)])

    def test_multiline_sales_copies_exact_base_lines_and_rolls_back_shortages(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            order = self.create(writer, ORDERS, {"CardCode": "C1", "DocumentLines": [
                self.line(5), self.line(4, "I2", "W2"),
            ]})
            entry = order["DocEntry"]
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(6), self.line(3, "I2", "W2")]})
            first = self.base(17, entry, 2)
            second = self.base(17, entry, 4, BaseLine=1)
            self.reject(writer, DELIVERIES, {"CardCode": "C1", "DocumentLines": [first, second]})
            self.assertEqual(self.get(writer, f"Orders({entry})"), order)
            self.assertEqual(self.get(writer, DELIVERIES)["value"], [])
            self.assertEqual(self.stock(writer), 6)

            self.create(writer, ENTRIES, {"DocumentLines": [self.line(2, "I2", "W2")]})
            self.reject(writer, DELIVERIES, {"CardCode": "C1", "DocumentLines": [second, {**second, "Quantity": 1}]})
            shipment = self.create(writer, DELIVERIES, {"CardCode": "C1", "DocumentLines": [second, first]})
            self.assertEqual(shipment["DocEntry"], 1)
            self.assertEqual([line["BaseLine"] for line in shipment["DocumentLines"]], [1, 0])
            partial = self.get(writer, f"Orders({entry})")
            self.assertEqual(partial["DocumentStatus"], OPEN)
            self.assertEqual([(line["RemainingOpenQuantity"], line["LineStatus"]) for line in partial["DocumentLines"]],
                             [(3, OPEN), (0, CLOSED)])
            final = self.create(writer, DELIVERIES, self.document("C1", {"BaseType": 17, "BaseEntry": entry, "BaseLine": 0}))
            self.assertEqual(final["DocumentLines"][0]["Quantity"], 3)
            self.assertEqual(self.get(writer, f"Orders({entry})")["DocumentStatus"], CLOSED)
            invoice = self.create(writer, INVOICES, {"CardCode": "C1", "DocumentLines": [
                self.base(15, shipment["DocEntry"], 1, BaseLine=1),
                {"BaseType": 15, "BaseEntry": final["DocEntry"], "BaseLine": 0},
                self.line(1, "I2", "W2"),
            ]})
            self.assertEqual([line.get("BaseLine") for line in invoice["DocumentLines"]], [1, 0, None])
            self.assertEqual(self.stock(writer), 1)
            self.assertEqual(self.stock(writer, "I2", "W2"), 0)
            self.assertEqual(self.get(writer, f"DeliveryNotes({final['DocEntry']})")["DocumentStatus"], CLOSED)
            self.assertEqual(self.get(writer, "DeliveryNotes(1)")["DocumentStatus"], OPEN)
            standalone = self.create(writer, DELIVERIES, self.document("C1", self.line(1)))
            self.assertNotIn("BaseEntry", standalone["DocumentLines"][0])
            self.assertEqual(self.stock(writer), 0)

        with running_server(self.state_dir) as url:
            self.assertEqual(self.get(self.login(url), "Invoices(1)"), invoice)

        report = self.state_dir.parent / "dispatch.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", report],
                       check=True, capture_output=True, timeout=10)
        with closing(sqlite3.connect(report)) as db:
            self.assertEqual(db.execute("""
                SELECT invoice.LineNum, dispatch.BaseLine, dispatch.WhsCode
                FROM INV1 invoice JOIN DLN1 dispatch
                  ON invoice.BaseType = 15 AND invoice.BaseEntry = dispatch.DocEntry AND invoice.BaseLine = dispatch.LineNum
                ORDER BY invoice.LineNum
            """).fetchall(), [(0, 0, "W1"), (1, 0, "W1")])
            self.assertEqual(db.execute("SELECT LineNum, OpenQty FROM RDR1 ORDER BY LineNum").fetchall(), [(0, 0), (1, 0)])
            self.assertEqual(db.execute("SELECT BaseLine, WhsCode FROM DLN1 WHERE DocEntry = 1 ORDER BY LineNum").fetchall(),
                             [(1, "W2"), (0, "W1")])

    def test_legacy_sales_documents_migrate_with_open_quantities_and_links(self):
        with running_server(self.state_dir) as url:
            self.seed(self.login(url))
        with closing(sqlite3.connect(self.state_dir / "state.sqlite3")) as db, db:
            db.executescript("""
                DROP TABLE sales_invoices_lines;
                DROP TABLE delivery_notes_lines;
                DROP TABLE sales_orders_lines;
                DROP TABLE sales_invoices;
                DROP TABLE delivery_notes;
                DROP TABLE sales_orders;
                CREATE TABLE sales_orders (
                    company TEXT, entry INTEGER, card_code TEXT, doc_date TEXT, item_code TEXT,
                    warehouse_code TEXT, quantity INTEGER, remaining INTEGER, update_date TEXT, update_time TEXT,
                    PRIMARY KEY (company, entry)
                );
                CREATE TABLE delivery_notes (
                    company TEXT, entry INTEGER, card_code TEXT, doc_date TEXT, item_code TEXT,
                    warehouse_code TEXT, quantity INTEGER, remaining INTEGER, base_entry INTEGER,
                    update_date TEXT, update_time TEXT, PRIMARY KEY (company, entry),
                    FOREIGN KEY (company, base_entry) REFERENCES sales_orders (company, entry)
                );
                CREATE TABLE sales_invoices (
                    company TEXT, entry INTEGER, card_code TEXT, doc_date TEXT, item_code TEXT,
                    warehouse_code TEXT, quantity INTEGER, base_entry INTEGER, update_date TEXT, update_time TEXT,
                    PRIMARY KEY (company, entry),
                    FOREIGN KEY (company, base_entry) REFERENCES delivery_notes (company, entry)
                );
            """)
            company = CREDENTIALS["CompanyDB"]
            header = (company, 1, "C1", "2029-01-01", "I1", "W1")
            updated = ("2029-01-02", "01:02:03")
            db.execute("INSERT INTO sales_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (*header, 5_000_000, 2_000_000, *updated))
            db.execute("INSERT INTO delivery_notes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (*header, 3_000_000, 2_000_000, 1, *updated))
            db.execute("INSERT INTO sales_invoices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (*header, 1_000_000, 1, *updated))

        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.assert_open(writer, ORDERS, 1, 2, OPEN)
            self.assert_open(writer, DELIVERIES, 1, 2, OPEN)
            self.assertEqual(self.get(writer, "Invoices(1)")["DocumentLines"], [
                {"LineNum": 0, **self.line(1), **self.base(15, 1, 1)},
            ])
            second = self.create(writer, INVOICES, self.document("C1", self.base(15, 1, 2)))
            self.assertEqual(second["DocEntry"], 2)
            self.assert_open(writer, DELIVERIES, 1, 0, CLOSED)
            self.assertEqual(self.stock(writer), 0)

    def test_normalized_invoice_migration_keeps_base_links_and_neutral_credits(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            receipt = self.create(writer, RECEIPTS, self.document("V1", self.line(5)))
            ap_line = self.base(20, receipt["DocEntry"], 5)
            ap_invoice = self.create(writer, AP_INVOICES, self.document("V1", ap_line))
            credit_line = self.base(18, ap_invoice["DocEntry"], 2, WithoutInventoryMovement="tYES")
            credit = self.create(writer, CREDITS, self.document("V1", credit_line))
            delivery = self.create(writer, DELIVERIES, self.document("C1", self.line(1)))
            ar_line = self.base(15, delivery["DocEntry"], 1)
            ar_invoice = self.create(writer, INVOICES, self.document("C1", ar_line))

        # Restore the previous normalized schema, including its invoice-to-credit foreign key chain.
        old_tables = (
            ("purchase_credit_notes", "purchase_invoices"),
            ("purchase_invoices", "purchase_delivery_notes"),
            ("sales_invoices", "delivery_notes"),
        )
        columns = "company, entry, line_num, item_code, warehouse_code, quantity, remaining, base_entry, base_line"
        with closing(sqlite3.connect(self.state_dir / "state.sqlite3")) as db, db:
            for table, _ in old_tables:
                db.execute(f"ALTER TABLE {table}_lines RENAME TO current_{table}_lines")
            for table, base in reversed(old_tables):
                db.execute(f"""CREATE TABLE {table}_lines (
                    company TEXT NOT NULL, entry INTEGER NOT NULL, line_num INTEGER NOT NULL,
                    item_code TEXT NOT NULL, warehouse_code TEXT NOT NULL,
                    quantity INTEGER NOT NULL CHECK (quantity > 0),
                    remaining INTEGER CHECK (remaining BETWEEN 0 AND quantity),
                    base_entry INTEGER, base_line INTEGER,
                    CHECK ((base_entry IS NULL) = (base_line IS NULL)),
                    PRIMARY KEY (company, entry, line_num),
                    FOREIGN KEY (company, entry) REFERENCES {table} (company, entry),
                    FOREIGN KEY (company, base_entry, base_line) REFERENCES {base}_lines (company, entry, line_num)
                )""")
                db.execute(f"INSERT INTO {table}_lines SELECT {columns} FROM current_{table}_lines")
            for table, _ in old_tables:
                db.execute(f"DROP TABLE current_{table}_lines")

        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.assertEqual(self.get(writer, f"{AP_INVOICES}(1)"), ap_invoice)
            self.assertEqual(self.get(writer, f"{INVOICES}(1)"), ar_invoice)
            self.assertEqual(self.get(writer, f"{CREDITS}(1)"), credit)
            self.assertEqual(self.stock(writer), 4)
            self.reject(writer, CREDITS, self.document("V1", {**credit_line, "Quantity": 4}))
            remainder = self.base(18, 1, 3)
            self.create(writer, CREDITS, self.document("V1", remainder))
            self.assertEqual(self.stock(writer), 1)
        with closing(sqlite3.connect(self.state_dir / "state.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    @staticmethod
    def production_payload():
        return {
            "ItemNo": "FG", "Warehouse": "W2", "DueDate": "2025-04-09",
            "PlannedQuantity": 3, "ProductionOrderType": "bopotSpecial",
            "ProductionOrderLines": [
                {"ItemNo": "I1", "Warehouse": "W1", "BaseQuantity": 1.5,
                 "ProductionOrderIssueType": "im_Manual"},
                {"ItemNo": "I2", "Warehouse": "W2", "BaseQuantity": 2,
                 "ProductionOrderIssueType": "im_Manual"},
            ],
        }

    def assert_production(self, client, path, status, issued, completed):
        row = self.get(client, path)
        self.assertEqual(row["ProductionOrderStatus"], status)
        self.assertEqual(row["CompletedQuantity"], completed)
        self.assertEqual([line["IssuedQuantity"] for line in row["ProductionOrderLines"]], issued)
        return row

    def test_production_uses_inventory_units_and_backflushes_fixed_quantity_once(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            tonne, bag, pallet = [self.create(writer, "UnitOfMeasurements", {"Code": code, "Name": code})["AbsEntry"]
                                  for code in ("T", "BAG", "PLT")]
            group = self.create(writer, "UnitOfMeasurementGroups", {
                "Code": "PACK", "Name": "Packaging", "BaseUoM": tonne,
                "UoMGroupDefinitionCollection": [
                    {"AlternateUoM": bag, "AlternateQuantity": 20, "BaseQuantity": 1},
                    {"AlternateUoM": pallet, "AlternateQuantity": 1, "BaseQuantity": 2},
                ],
            })["AbsEntry"]
            for item, unit in (("I1", tonne), ("I2", bag), ("FG", bag)):
                self.request(writer, 204, f"Items('{item}')", method="PATCH", payload={
                    "UoMGroupEntry": group, "InventoryUoMEntry": unit,
                    "DefaultPurchasingUoMEntry": pallet, "DefaultSalesUoMEntry": pallet,
                })
            purchase = self.create(writer, AP_INVOICES, self.document("V1", self.line(1)))
            self.assertEqual((purchase["DocumentLines"][0]["UoMCode"], self.stock(writer)), ("PLT", 2))
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(3, "I2", "W2")]})
            tree = self.create(writer, "ProductTrees", {
                "TreeCode": "FG", "TreeType": "iProductionTree", "Quantity": 3, "ProductTreeLines": [
                    {"ItemCode": "I1", "Warehouse": "W1", "Quantity": 1, "IssueMethod": "im_Backflush", "AdditionalQuantity": "0.2"},
                    {"ItemCode": "I2", "Quantity": 1, "AdditionalQuantity": 2},
                ],
            })
            self.assertEqual([line["InventoryUOM"] for line in tree["ProductTreeLines"]], ["T", "BAG"])
            payload = {"ItemNo": "FG", "Warehouse": "W2", "PlannedQuantity": 3, "DueDate": "2029-01-01"}
            self.reject(writer, PRODUCTION, {**payload, "UoMEntry": pallet})
            order = self.create(writer, PRODUCTION, payload)
            entry = order["AbsoluteEntry"]
            path = f"{PRODUCTION}({entry})"
            self.assertEqual((order["UoMEntry"], order["InventoryUOM"]), (bag, "BAG"))
            self.assertEqual([(line["UoMCode"], line["PlannedQuantity"]) for line in order["ProductionOrderLines"]],
                             [("T", 1.2), ("BAG", 3)])
            self.request(writer, 204, path, method="PATCH", payload={"ProductionOrderStatus": "R"})
            self.reject(writer, ENTRIES, {"DocumentLines": [self.base(202, entry, 1, BaseLine=-1, UoMCode="PLT")]})
            self.reject(writer, EXITS, {"DocumentLines": [self.base(202, entry, 1, BaseLine=1, UoMEntry=tonne)]})
            manual = self.create(writer, EXITS, {"DocumentLines": [self.base(202, entry, 3, BaseLine=1, UoMEntry=bag)]})
            self.assertEqual(manual["DocumentLines"][0]["InventoryQuantity"], 3)
            self.create(writer, EXITS, {"DocumentLines": [self.line(1.5)]})
            self.reject(writer, ENTRIES, {"DocumentLines": [self.base(202, entry, 1, BaseLine=-1)]})
            self.assert_production(writer, path, "boposReleased", [0, 3], 0)
            self.assertEqual(self.stock(writer), 0.5)
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(1.5)]})
            for expected in (0.533333, 0.866667, 1.2):
                receipt = self.create(writer, ENTRIES, {"DocumentLines": [self.base(202, entry, 1, BaseLine=-1)]})
                self.assertEqual(receipt["DocumentLines"][0]["UoMCode"], "BAG")
                self.assertEqual(self.get(writer, path)["ProductionOrderLines"][0]["IssuedQuantity"], expected)
            self.assertEqual((self.stock(writer), self.stock(writer, "FG", "W2")), (0.8, 3))
            issues = [row for row in self.get(writer, EXITS)["value"] if row.get("Comments")]
            self.assertEqual([(issue["DocumentLines"][0]["UoMCode"], issue["DocumentLines"][0]["InventoryQuantity"])
                              for issue in issues], [("T", 0.533333), ("T", 0.333334), ("T", 0.333333)])
            sold = self.create(writer, INVOICES, self.document("C1", self.line("0.05", "FG", "W2")))
            self.assertEqual((sold["DocumentLines"][0]["InventoryQuantity"], self.stock(writer, "FG", "W2")), (2, 1))

        report = self.state_dir.parent / "production-units.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", report],
                       check=True, capture_output=True, timeout=10)
        with closing(sqlite3.connect(report)) as db:
            self.assertEqual(db.execute("SELECT Uom, UomEntry, CmpltQty FROM OWOR").fetchall(), [("BAG", bag, 3)])
            self.assertEqual(db.execute("SELECT UomCode, AdditQty, IssuedQty FROM WOR1 ORDER BY LineNum").fetchall(),
                             [("T", 0.2, 1.2), ("BAG", 2, 3)])
            self.assertEqual(db.execute("SELECT Uom, AddQuantit FROM ITT1 ORDER BY ChildNum").fetchall(), [("T", 0.2), ("BAG", 2)])

    def test_standard_production_snapshots_bill_of_materials(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            order_payload = {"ItemNo": "FG", "Warehouse": "W2", "PlannedQuantity": 3, "DueDate": "2029-01-01"}
            self.reject(writer, PRODUCTION, order_payload)
            tree = self.create(writer, "ProductTrees", {
                "TreeCode": "FG", "TreeType": "iProductionTree", "Quantity": 3,
                "ProductTreeLines": [{"ItemCode": "I1", "Warehouse": "W1", "Quantity": 1, "IssueMethod": "im_Backflush"},
                                     {"ItemCode": "I2", "Quantity": "1.5"}],
            })
            self.assertEqual(tree["ProductTreeLines"][1]["IssueMethod"], "im_Manual")
            self.reject(writer, "ProductTrees", {
                "TreeCode": "I1", "TreeType": "iProductionTree", "ProductTreeLines": [{"ItemCode": "FG", "Quantity": 1}],
            })
            order = self.create(writer, PRODUCTION, order_payload)
            self.assertEqual(order["ProductionOrderType"], "bopotStandard")
            path = f"{PRODUCTION}({order['AbsoluteEntry']})"
            self.assertEqual([(line["Warehouse"], line["PlannedQuantity"]) for line in order["ProductionOrderLines"]],
                             [("W1", 1), ("W2", 1.5)])
            self.request(writer, 204, "ProductTrees('FG')", method="PATCH", payload={"Quantity": 2})
            self.assertEqual(self.get(writer, path), order)
            later = self.create(writer, PRODUCTION, order_payload)
            self.assertEqual(later["ProductionOrderLines"][0]["PlannedQuantity"], 1.5)
            self.request(writer, 204, path, method="PATCH", payload={"ProductionOrderStatus": "R"})
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(1)]})
            output = {"BaseType": 202, "BaseEntry": order["AbsoluteEntry"], "Quantity": 1}
            for total in (0.333333, 0.666667, 1):
                self.create(writer, ENTRIES, {"DocumentLines": [output]})
                self.assertEqual(self.get(writer, path)["ProductionOrderLines"][0]["IssuedQuantity"], total)
            self.assertEqual(self.stock(writer), 0)

        report = self.state_dir.parent / "bom.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", report],
                       check=True, capture_output=True, timeout=10)
        with closing(sqlite3.connect(report)) as db:
            self.assertEqual(db.execute("SELECT Code, Qauntity FROM OITT").fetchall(), [("FG", 2)])
            self.assertEqual(db.execute("SELECT Code, IssueMthd FROM ITT1 ORDER BY ChildNum").fetchall(),
                             [("I1", "B"), ("I2", "M")])
            self.assertEqual(db.execute("SELECT Type FROM OWOR ORDER BY DocEntry").fetchall(), [("S",), ("S",)])

    def test_backflush_posts_linked_issues_and_rolls_back_on_shortage(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            payload = self.production_payload()
            payload["ProductionOrderLines"][0]["ProductionOrderIssueType"] = "im_Backflush"
            order = self.create(writer, PRODUCTION, payload)
            path = f"{PRODUCTION}({order['AbsoluteEntry']})"
            self.request(writer, 204, path, method="PATCH", payload={"ProductionOrderStatus": "R"})
            output = {"BaseType": 202, "BaseEntry": order["AbsoluteEntry"], "Quantity": 1}
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(2), self.line(2, "I2", "W2")]})
            self.reject(writer, EXITS, {"DocumentLines": [self.base(202, order["AbsoluteEntry"], 1)]})
            self.reject(writer, ENTRIES, {"DocumentLines": [output, output]})
            self.assert_production(writer, path, "boposReleased", [0, 0], 0)
            self.assertEqual(self.get(writer, EXITS)["value"], [])
            self.assertEqual(self.stock(writer), 2)
            self.assertEqual(self.stock(writer, "FG", "W2"), 0)

            receipt = self.create(writer, ENTRIES, {"DocDate": "2029-01-02", "DocumentLines": [output]})
            issue, = self.get(writer, EXITS)["value"]
            self.assertEqual(issue["DocDate"], "2029-01-02")
            self.assertEqual(issue["Comments"], f"Automatic backflush for production receipt {receipt['DocEntry']}.")
            self.assertEqual(issue["DocumentLines"], [{
                "LineNum": 0, **self.line(1.5), **self.base(202, order["AbsoluteEntry"], 1.5),
            }])
            self.assert_production(writer, path, "boposReleased", [1.5, 0], 1)
            self.assertEqual(self.stock(writer), 0.5)
            self.assertEqual(self.stock(writer, "I2", "W2"), 2)
            self.assertEqual(self.stock(writer, "FG", "W2"), 1)

        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.create(writer, ENTRIES, {"DocumentLines": [self.line(2.5)]})
            self.create(writer, ENTRIES, {"DocumentLines": [{**output, "Quantity": 2}]})
            self.assert_production(writer, path, "boposReleased", [4.5, 0], 3)
            self.assertEqual(self.stock(writer), 0)
            self.assertEqual(self.stock(writer, "FG", "W2"), 3)

        report = self.state_dir.parent / "production.sqlite3"
        subprocess.run([CLI, "export", "--state-dir", self.state_dir, "--format", "sqlite", "--output", report],
                       check=True, capture_output=True, timeout=10)
        with closing(sqlite3.connect(report)) as db:
            self.assertEqual(db.execute("SELECT IssueType, IssuedQty FROM WOR1 ORDER BY LineNum").fetchall(),
                             [("B", 4.5), ("M", 0)])
            self.assertEqual(db.execute("SELECT BaseEntry, BaseLine, Quantity FROM IGE1 ORDER BY DocEntry").fetchall(),
                             [(order["AbsoluteEntry"], 0, 1.5), (order["AbsoluteEntry"], 0, 3)])

    def test_manual_production_movements_are_atomic(self):
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.seed(writer)
            payload = self.production_payload()
            component, other = payload["ProductionOrderLines"]
            self.reject(writer, PRODUCTION, {**payload, "PlannedQuantity": 0.000001,
                                             "ProductionOrderLines": [component]})
            self.reject(writer, PRODUCTION, {**payload, "ProductionOrderLines": []})
            self.reject(writer, PRODUCTION, {**payload, "ProductionOrderLines": [
                {**component, "ProductionOrderIssueType": "Automatic"},
            ]})
            before = datetime.now(timezone.utc).date().isoformat()
            order = self.create(writer, PRODUCTION, payload)
            after = datetime.now(timezone.utc).date().isoformat()
            self.assertEqual(order["AbsoluteEntry"], 1)
            self.assertEqual(order["DocumentNumber"], 1)
            self.assertIn(order["PostingDate"], (before, after))
            datetime.fromisoformat(f"{order['UpdateDate']}T{order['UpdateTime']}")
            self.assertEqual(order["ProductionOrderLines"], [
                {**component, "LineNumber": 0, "PlannedQuantity": 4.5, "IssuedQuantity": 0},
                {**other, "LineNumber": 1, "PlannedQuantity": 6, "IssuedQuantity": 0},
            ])

            path = f"{PRODUCTION}(1)"
            issue = self.base(202, 1, 1.5)
            output = self.base(202, 1, 1)
            del output["BaseLine"]
            self.assert_production(writer, path, "boposPlanned", [0, 0], 0)
            self.reject(writer, EXITS, {"DocumentLines": [issue]})
            self.reject(writer, ENTRIES, {"DocumentLines": [output]})
            self.reject(writer, path, {"ProductionOrderStatus": "boposClosed"}, method="PATCH")
            self.reject(writer, path, {"ProductionOrderStatus": "R", "PlannedQuantity": 1}, method="PATCH")
            self.request(writer, 204, path, method="PATCH", payload={"ProductionOrderStatus": "R"})
            self.assert_production(writer, path, "boposReleased", [0, 0], 0)
            self.assertEqual(self.stock(writer, "FG", "W2"), 0)

            self.create(writer, ENTRIES, {"DocumentLines": [self.line(5), self.line(1, "I2", "W2")]})
            self.reject(writer, EXITS, {"DocumentLines": [issue, self.base(202, 1, 2, BaseLine=1)]})
            self.reject(writer, EXITS, {"DocumentLines": [issue, self.line(1)]})
            self.reject(writer, EXITS, {"DocumentLines": [{**issue, "ItemCode": "I2"}]})
            self.reject(writer, ENTRIES, {"DocumentLines": [{**output, "WarehouseCode": "W1"}]})
            self.reject(writer, ENTRIES, {"DocumentLines": [{**output, "BaseLine": 0}]})
            self.assertEqual(self.get(writer, EXITS)["value"], [])
            self.assert_production(writer, path, "boposReleased", [0, 0], 0)
            self.assertEqual(self.stock(writer), 5)
            self.assertEqual(self.stock(writer, "I2", "W2"), 1)

            receipt = self.create(writer, ENTRIES, {"DocumentLines": [output]})
            self.assertEqual(receipt["DocumentLines"], [
                {"LineNum": 0, **self.line(1, "FG", "W2"), **output, "BaseLine": None},
            ])
            self.assert_production(writer, path, "boposReleased", [0, 0], 1)
            self.assertEqual(self.stock(writer), 5)
            self.assertEqual(self.stock(writer, "FG", "W2"), 1)

            movement = self.create(writer, EXITS, {"DocumentLines": [
                {**issue, "ItemCode": "I1", "WarehouseCode": "W1"},
                self.base(202, 1, 1, BaseLine=1),
            ]})
            self.assert_header(movement, 1)
            self.assertEqual(movement["DocumentLines"], [
                {"LineNum": 0, **self.line(1.5), **issue},
                {"LineNum": 1, **self.line(1, "I2", "W2"), **self.base(202, 1, 1, BaseLine=1)},
            ])
            self.assertEqual(self.stock(writer), 3.5)
            self.assertEqual(self.stock(writer, "I2", "W2"), 0)
            self.assert_production(writer, path, "boposReleased", [1.5, 1], 1)
            self.reject(writer, EXITS, {"DocumentLines": [{**issue, "Quantity": 3.5}]})
            self.reject(writer, ENTRIES, {"DocumentLines": [output, {**output, "Quantity": 2}]})
            self.assert_production(writer, path, "boposReleased", [1.5, 1], 1)
            self.assertEqual(self.stock(writer, "FG", "W2"), 1)

            remainder = self.create(writer, ENTRIES, {
                "DocumentLines": [{**output, "Quantity": 2, "BaseLine": -1}],
            })
            self.assertEqual(remainder["DocumentLines"][0]["BaseLine"], -1)
            self.assert_production(writer, path, "boposReleased", [1.5, 1], 3)
            self.request(writer, 204, path, method="PATCH",
                         payload={"ProductionOrderStatus": "boposClosed"})
            self.reject(writer, path, {"ProductionOrderStatus": "boposReleased"}, method="PATCH")
            self.reject(writer, EXITS, {"DocumentLines": [issue]})
            self.reject(writer, ENTRIES, {"DocumentLines": [output]})
            saved = self.assert_production(writer, path, "boposClosed", [1.5, 1], 3)
            self.assertEqual(self.stock(writer, "FG", "W2"), 3)

        with running_server(self.state_dir) as url:
            writer = self.login(url)
            self.assertEqual(self.get(writer, path), saved)
            self.assertEqual(self.get(writer, "InventoryGenExits(1)"), movement)
            self.assertEqual(self.stock(writer, "FG", "W2"), 3)

    def test_permissions_company_isolation_and_restart(self):
        self.configure("add-user", READER, "--role", "reader")
        self.configure("add-user", OTHER, "--role", "writer")
        with running_server(self.state_dir) as url:
            writer = self.login(url)
            reader = self.login(url, READER)
            other = self.login(url, OTHER)
            entities = (ORDERS, DELIVERIES, INVOICES, AP_INVOICES, CREDITS, PRODUCTION)
            for entity in entities:
                with self.subTest(entity=entity):
                    self.assertEqual(self.get(writer, entity)["value"], [])
                    self.assertEqual(self.get(reader, entity)["value"], [])
                    self.reject(reader, entity, {}, status=403)
            self.seed(writer)
            self.seed(other)
            order = self.create(writer, ORDERS, self.document("C1", self.line(2)))
            production = self.create(writer, PRODUCTION, self.production_payload())
            self.assertEqual(self.get(reader, "Orders(1)"), order)
            self.assertEqual(self.get(reader, "ProductionOrders(1)"), production)
            self.reject(reader, "ProductionOrders(1)", {"ProductionOrderStatus": "R"},
                        method="PATCH", status=403)
            self.assertEqual(self.get(other, ORDERS)["value"], [])
            self.request(other, 404, "ProductionOrders(1)")
            self.reject(other, DELIVERIES, self.document("C1", self.base(17, 1, 1)))
            self.reject(other, ENTRIES, {"DocumentLines": [self.base(202, 1, 1, BaseLine=-1)]})
            self.assert_header(self.create(other, ORDERS, self.document("C1", self.line(1))), 1)

        with running_server(self.state_dir) as url:
            reader = self.login(url, READER)
            self.assertEqual(self.get(reader, "Orders(1)"), order)
            self.assertEqual(self.get(reader, "ProductionOrders(1)"), production)
            self.assertEqual(self.stock(reader), 0)


if __name__ == "__main__":
    unittest.main()
