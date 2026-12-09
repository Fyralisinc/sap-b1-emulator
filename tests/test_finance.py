"""Exercise finance posting, historical aging, and native reporting in disposable companies."""

import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from b1emu_lib.reporting import ENTITIES, project
from b1emu_lib.state import StateError, Store, _modification_time
from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server

COMPANY = CREDENTIALS["CompanyDB"]


class FinanceTest(unittest.TestCase):
    def create(self, store, entity, **data):
        return store.create(COMPANY, entity, data)

    def setup_masters(self, store):
        self.create(store, "BusinessPartners", CardCode="V", CardName="Vendor", CardType="cSupplier")
        self.create(store, "BusinessPartners", CardCode="C", CardName="Customer", CardType="cCustomer")
        self.create(store, "Items", ItemCode="I", ItemName="Inventory")
        for warehouse in ("A", "B"):
            self.create(store, "Warehouses", WarehouseCode=warehouse, WarehouseName=warehouse, StockAccount=f"INV-{warehouse}")

    def journal(self, store, entry):
        lines = store.get(COMPANY, "JournalEntries", entry)["JournalEntryLines"]
        self.assertEqual(sum(line["Debit"] for line in lines), sum(line["Credit"] for line in lines))
        return {line["AccountCode"]: (line["Debit"] - line["Credit"], line["ShortName"]) for line in lines}

    def test_fifo_landed_cost_broker_invoice_and_native_payment_export(self):
        with closing(Store(":memory:")) as store:
            self.setup_masters(store)
            store.configure_valuation(COMPANY, "perpetual", "warehouse", {"price-difference": "DIFFERENCE"}, method="fifo")
            self.create(store, "LandedCostsCodes", Code="FR", Name="Freight", AllocationBy="asQuantity",
                        LandedCostsAllocationAccount="FREIGHT")
            receipt = self.create(store, "PurchaseDeliveryNotes", CardCode="V", DocDate="2025-01-01",
                                  DocumentLines=[{"ItemCode": "I", "WarehouseCode": "A", "Quantity": 10, "UnitPrice": 10}])
            self.create(store, "InventoryGenExits", DocDate="2025-01-02",
                        DocumentLines=[{"ItemCode": "I", "WarehouseCode": "A", "Quantity": 3}])
            self.create(store, "StockTransfers", DocDate="2025-01-03", FromWarehouse="A", ToWarehouse="B",
                        StockTransferLines=[{"ItemCode": "I", "Quantity": 2}])
            data = {
                "PostingDate": "2025-01-04", "ActualCustoms": 10, "CustomsAffectsInventory": "tNO",
                "LandedCost_ItemLines": [{"BaseDocumentType": "asGoodsReceiptPO", "BaseEntry": receipt["DocEntry"], "BaseLine": 0}],
                "LandedCost_CostLines": [{"LandedCostCode": "FR", "Amount": 30}],
            }
            landed = self.create(store, "LandedCosts", **data)
            self.assertEqual(self.journal(store, landed["TransactionNumber"]), {
                "INV-A": (15, "INV-A"), "INV-B": (6, "INV-B"), "DIFFERENCE": (9, "DIFFERENCE"),
                "FREIGHT": (-30, "FREIGHT"), "210300": (-10, "210300"), "510910": (10, "510910"),
            })
            with self.assertRaisesRegex(StateError, "already assigned"):
                self.create(store, "LandedCosts", **data)
            self.assertEqual(len(store.list(COMPANY, "LandedCosts")), 1)
            with self.assertRaisesRegex(StateError, "active landed cost"):
                store.action(COMPANY, "PurchaseDeliveryNotes", receipt["DocEntry"], "Cancel")
            invoice = self.create(store, "PurchaseInvoices", CardCode="V", DocDate="2025-01-05",
                                  DocType="dDocument_Service", DocDueDate="2025-02-01",
                                  DocumentLines=[{"AccountCode": "FREIGHT", "LineTotal": 30}])
            payment = self.create(store, "VendorPayments", CardCode="V", DocDate="2025-02-02", TransferAccount="BANK",
                                  TransferSum=20, PaymentInvoices=[{"DocEntry": invoice["DocEntry"], "SumApplied": 20}])
            self.assertEqual(self.journal(store, payment["TransNum"]), {"BANK": (-20, "BANK"), "210200": (20, "V")})
            snapshot = project(store.snapshot(COMPANY, ENTITIES, include_reporting_data=True))
            self.assertEqual((snapshot["OIPF"][0]["CostSum"], snapshot["IPF1"][0]["TtlExpndLC"],
                              snapshot["OPCH"][0]["PaidToDate"], snapshot["VPM2"][0]["SumApplied"]), (30, 30, 20, 20))
            self.assertEqual((snapshot["IPF1"][0]["BaseType"], snapshot["PCH1"][0]["AcctCode"]), (20, "FREIGHT"))
            self.assertEqual([(row["InStock"], row["StandardAveragePrice"])
                              for row in store.get(COMPANY, "Items", "I")["ItemWarehouseInfoCollection"]], [(5, 13), (2, 13)])
            store.action(COMPANY, "LandedCosts", landed["DocEntry"], "CancelLandedCost")
            original, reversal = store.list(COMPANY, "LandedCosts")
            self.assertEqual((original["Cancelled"], reversal["CancellationOf"]), ("tYES", original["DocEntry"]))
            self.assertEqual([(row["InStock"], row["StandardAveragePrice"])
                              for row in store.get(COMPANY, "Items", "I")["ItemWarehouseInfoCollection"]], [(5, 10), (2, 10)])

    def test_foreign_receivables_vat_aging_payment_cancellation_and_posting_periods_over_https(self):
        with tempfile.TemporaryDirectory(prefix="b1emu-finance-") as scratch:
            root = Path(scratch)
            subprocess.run([CLI, "init", "--state-dir", root, "--company", COMPANY,
                            "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                           check=True, capture_output=True, timeout=20)
            with closing(Store(root / "state.sqlite3")) as store:
                self.setup_masters(store)
            with running_server(root) as url:
                client = ServiceClient(url, root)

                def post(entity, data, expected=201):
                    status, body, _ = client.request(entity, method="POST", payload=data)
                    self.assertEqual(status, expected, body)
                    return body

                post("Login", CREDENTIALS, 200)
                post("Currencies", {"Code": "NPR", "Name": "Rupee", "IsLocalCurrency": "tYES"})
                post("Currencies", {"Code": "USD", "Name": "Dollar", "DocumentsCode": "USD"})
                post("VatGroups", {"Code": "VAT", "Name": "Output VAT", "TaxAccount": "TAX",
                                   "Category": "bovcOutputTax", "VatGroups_Lines": [
                                       {"Effectivefrom": "20250101", "Rate": 10}, {"Effectivefrom": "2025-02-01", "Rate": 13},
                                   ]})
                post("PostingPeriods", {"Code": "P1", "Name": "January", "PostingDateFrom": "2025-01-01",
                                        "PostingDateTo": "2025-01-31", "DueDateTo": "2025-06-30"})
                post("PostingPeriods", {"Code": "P2", "Name": "February", "PostingDateFrom": "2025-02-01",
                                        "PostingDateTo": "2025-02-28", "PeriodStatus": "ltUnlockedExceptSales"})
                for date, rate in (("20250102", 2), ("20250204", 3)):
                    post("SBOBobService_SetCurrencyRate", {"Currency": "USD", "RateDate": date, "Rate": rate}, 204)
                invoice = post("Invoices", {"CardCode": "C", "DocType": "dDocument_Service", "DocDate": "2025-01-02",
                                            "DocDueDate": "2025-02-02", "DocCurrency": "USD",
                                            "DocumentLines": [{"AccountCode": "REVENUE", "LineTotal": 100, "VatGroup": "VAT"}]})
                self.assertEqual((invoice["DocTotal"], invoice["DocTotalFc"], invoice["VatSum"]), (220, 110, 20))
                self.assertEqual(invoice["DocumentLines"][0]["TaxPercentagePerRow"], 10)
                post("Invoices", {"CardCode": "C", "DocType": "dDocument_Service", "DocDate": "2025-02-04",
                                  "DocumentLines": [{"AccountCode": "REVENUE", "LineTotal": 1}]}, 400)
                post("Invoices", {"CardCode": "C", "DocType": "dDocument_Service", "DocDate": "2025-01-02",
                                  "DocDueDate": "2025-07-01", "DocumentLines": [{"AccountCode": "REVENUE", "LineTotal": 1}]}, 400)
                payment_data = {"CardCode": "C", "DocDate": "2025-02-04", "DocCurrency": "USD",
                                "CashSum": 210, "CashAccount": "CASH", "PaymentInvoices": [{"DocEntry": 1, "AppliedFC": 60}]}
                payment = post("IncomingPayments", payment_data)
                self.assertEqual((payment["CashSumFC"], payment["PaymentInvoices"][0]["SumApplied"], payment["NoDocSumFC"]),
                                 (70, 120, 10))
                post("IncomingPayments", payment_data, 400)
                before = post("b1emu_Aging", {"AsOfDate": "2025-02-01", "CardType": "cCustomer"}, 200)
                self.assertEqual((before["OpenAmountLC"], before["Buckets"]["Future"]), (220, 220))
                after = post("b1emu_Aging", {"AsOfDate": "2025-02-05", "CardType": "cCustomer"}, 200)
                self.assertEqual((after["OpenAmountLC"], len(after["Items"])), (70, 2))
                with closing(Store(root / "state.sqlite3")) as store:
                    self.assertEqual(self.journal(store, payment["TransNum"]), {
                        "CASH": (210, "CASH"), "130000": (-150, "C"), "620000": (-60, "620000"),
                    })
                post("IncomingPayments(1)/Cancel", {}, 204)
                restored = post("b1emu_Aging", {"AsOfDate": "2025-02-05", "CardType": "cCustomer"}, 200)
                self.assertEqual((restored["OpenAmountLC"], len(restored["Items"])), (220, 1))
                post("IncomingPayments(1)/Cancel", {}, 400)
                status, body, _ = client.request("PostingPeriods('P1')", method="PATCH", payload={"PeriodStatus": "ltLocked"})
                self.assertEqual(status, 204, body)
                post("InventoryGenEntries", {"DocDate": "2025-01-02", "DocumentLines": [
                    {"ItemCode": "I", "WarehouseCode": "A", "Quantity": 1}]}, 400)

    def test_manual_reconciliation_supports_on_account_and_credit_history(self):
        with tempfile.TemporaryDirectory(prefix="b1emu-reconciliation-") as scratch:
            root = Path(scratch)
            subprocess.run([CLI, "init", "--state-dir", root, "--company", COMPANY,
                            "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"]],
                           check=True, capture_output=True, timeout=20)
            with closing(Store(root / "state.sqlite3")) as store:
                self.setup_masters(store)
            with running_server(root) as url:
                client = ServiceClient(url, root)

                def request(entity, status, payload=None):
                    actual, body, _ = client.request(entity, method="GET" if payload is None else "POST", payload=payload)
                    self.assertEqual(actual, status, body)
                    return body

                request("Login", 200, CREDENTIALS)
                request("Invoices", 201, {"CardCode": "C", "DocDate": "2025-01-01", "DocType": "dDocument_Service",
                                          "DocumentLines": [{"AccountCode": "REV", "LineTotal": 100}]})
                request("IncomingPayments", 201, {"CardCode": "C", "DocDate": "2025-01-02", "CashAccount": "CASH",
                                                  "CashSum": 60})
                request("IncomingPayments", 201, {"CardCode": "C", "DocDate": "2025-01-10", "CashAccount": "CASH",
                                                  "CashSum": 100, "PaymentInvoices": [{"DocEntry": 1, "SumApplied": 100}]})
                request("IncomingPayments(2)/CancelbyCurrentSystemDate", 204, {})
                request("CreditNotes", 201, {"CardCode": "C", "DocDate": "2025-01-03", "DocumentLines": [
                    {"ItemCode": "I", "WarehouseCode": "A", "Quantity": 1, "UnitPrice": 40, "WithoutInventoryMovement": "tYES"},
                ]})

                def open_transactions(date):
                    return request("InternalReconciliationsService_GetOpenTransactions", 200, {
                        "InternalReconciliationOpenTransParams": {"CardOrAccount": "coaCard", "ReconDate": date,
                                                                   "InternalReconciliationBPs": [{"BPCode": "C"}]},
                    })["InternalReconciliationOpenTransRows"]

                def apply(date, expected):
                    lines = [{**line, "Selected": "tYES"} for line in open_transactions(date)]
                    return request("InternalReconciliations", expected, {
                        "CardOrAccount": "coaCard", "ReconDate": date, "InternalReconciliationOpenTransRows": lines,
                    })

                self.assertEqual(len(open_transactions("2025-01-05")), 3)
                self.assertEqual(len(open_transactions("2025-01-10")), 2)
                self.assertIn("historical open balance", str(apply("2025-01-05", 400)))
                today = _modification_time()[0]
                result = apply(today, 201)
                self.assertEqual(result["Total"], 100)
                self.assertEqual(len(result["InternalReconciliationOpenTransRows"]), 3)
                self.assertEqual(request("InternalReconciliations(1)", 200)["Canceled"], "tNO")
                self.assertEqual(request("IncomingPayments(1)", 200)["OpenBalance"], 0)
                self.assertEqual(request("Invoices(1)", 200)["DocumentStatus"], "bost_Close")
                self.assertEqual(request("CreditNotes(1)", 200)["BalanceDue"], 0)
                request("IncomingPayments(1)/Cancel", 400, {})
                request("CreditNotes(1)/Cancel", 400, {})
                self.assertEqual(open_transactions(today), [])
                with closing(Store(root / "state.sqlite3")) as store:
                    native = project(store.snapshot(COMPANY, ENTITIES, include_reporting_data=True))
                    self.assertEqual((native["OITR"][0]["Total"], native["OITR"][0]["Canceled"]), (100, "N"))
                    self.assertEqual([row["ReconSum"] for row in native["ITR1"]], [100, 60, 40])
                request("InternalReconciliationsService_Cancel", 204, {"InternalReconciliationParams": {"ReconNum": "1"}})
                self.assertEqual(request("InternalReconciliations(1)", 200)["Canceled"], "tYES")
                self.assertEqual(len(open_transactions(today)), 3)
                self.assertEqual(len(open_transactions("2025-01-10")), 2)
                self.assertEqual(request("Invoices(1)", 200)["BalanceDue"], 100)


if __name__ == "__main__":
    unittest.main()
