#!/usr/bin/env python3
"""Load and query a reporting export on a disposable loopback database instance."""

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
COMPANY = "NATIVE_SMOKE"
SUPPLIER = "Fournisseur d'Ouest, नेपाल"
COMMENTS = "line; one\r\nGO\n$(TOKEN)"
DOC_DATE = "2029-01-05"
SQLSERVER_DRIVER = "ODBC Driver 18 for SQL Server"


class CheckError(Exception):
    pass


def export_fixture(directory, dialect):
    # The CLI uses an isolated state directory for both initialization and export.
    sys.path.insert(0, str(ROOT))
    from b1emu_lib.state import Store

    state = directory / "state"
    subprocess.run([sys.executable, ROOT / "b1emu", "init", "--state-dir", state, "--company", COMPANY],
                   check=True, capture_output=True, timeout=30)
    with closing(Store(state / "state.sqlite3")) as store:
        store.configure_valuation(COMPANY, "perpetual", "warehouse", {})
        store.create(COMPANY, "BusinessPartners", {"CardCode": "V1", "CardName": SUPPLIER, "CardType": "cSupplier"})
        store.create(COMPANY, "Items", {"ItemCode": "I1", "ItemName": "Cement"})
        store.create(COMPANY, "Items", {"ItemCode": "FIN", "ItemName": "Finished product"})
        store.create(COMPANY, "Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Primary"})
        order = store.create(COMPANY, "PurchaseOrders", {
            "CardCode": "V1", "DocDate": DOC_DATE,
            "DocumentLines": [{"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": "10.125", "UnitPrice": "7.125"}],
        })
        store.patch(COMPANY, "PurchaseOrders", order["DocEntry"], {"Comments": COMMENTS})
        store.create(COMPANY, "PurchaseDeliveryNotes", {"CardCode": "V1", "DocumentLines": [
            {"BaseType": 22, "BaseEntry": order["DocEntry"], "BaseLine": 0, "Quantity": 4},
        ]})
        tonne, bag = [store.create(COMPANY, "UnitOfMeasurements", {"Code": code, "Name": code})["AbsEntry"]
                      for code in ("T", "BAG")]
        group = store.create(COMPANY, "UnitOfMeasurementGroups", {
            "Code": "CEMENT", "Name": "Cement", "BaseUoM": tonne,
            "UoMGroupDefinitionCollection": [{"AlternateUoM": bag, "AlternateQuantity": 20, "BaseQuantity": 1}],
        })
        store.patch(COMPANY, "Items", "FIN", {"UoMGroupEntry": group["AbsEntry"]})
        store.create(COMPANY, "ProductTrees", {
            "TreeCode": "FIN", "TreeType": "iProductionTree", "Quantity": 3,
            "ProductTreeLines": [{"ItemCode": "I1", "Quantity": 2, "Warehouse": "W1", "IssueMethod": "im_Backflush",
                                  "AdditionalQuantity": "0.5"}],
        })
        store.create(COMPANY, "ProductionOrders", {
            "ItemNo": "FIN", "Warehouse": "W1", "DueDate": DOC_DATE, "PlannedQuantity": 3,
        })
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
            {"ItemCode": "FIN", "WarehouseCode": "W1", "Quantity": 30, "UoMEntry": bag, "UnitPrice": "0.5"},
        ]})
        invoice = store.create(COMPANY, "PurchaseInvoices", {"CardCode": "V1", "DocumentLines": [
            {"ItemCode": "FIN", "WarehouseCode": "W1", "Quantity": 40, "UoMEntry": bag},
        ]})
        line = {"BaseType": 18, "BaseEntry": invoice["DocEntry"], "BaseLine": 0, "Quantity": 20}
        store.create(COMPANY, "PurchaseCreditNotes", {"CardCode": "V1", "DocumentLines": [
            line, {**line, "WithoutInventoryMovement": "tYES"},
        ]})
        count = store.create(COMPANY, "InventoryCountings", {"InventoryCountingLines": [{
            "ItemCode": "FIN", "WarehouseCode": "W1", "Counted": "tYES",
            "InventoryCountingLineUoMs": [
                {"UoMCode": "BAG", "UoMCountedQuantity": 30}, {"UoMCode": "T", "UoMCountedQuantity": 1},
            ],
        }]})
        other = store.create(COMPANY, "InventoryCountings", {"InventoryCountingLines": [
            {"ItemCode": "I1", "WarehouseCode": "W1", "Counted": "tYES", "CountedQuantity": 4},
        ]})
        store.create(COMPANY, "InventoryPostings", {"InventoryPostingLines": [
            {"BaseType": 1470000065, "BaseEntry": count["DocumentEntry"], "BaseLine": 1},
            {"BaseType": 1470000065, "BaseEntry": other["DocumentEntry"], "BaseLine": 1},
        ]})
        store.create(COMPANY, "Items", {"ItemCode": "LOT", "ItemName": "Managed item", "ManageBatchNumbers": "tYES"})
        store.create(COMPANY, "Warehouses", {"WarehouseCode": "W2", "WarehouseName": "Allocated",
                                            "EnableBinLocations": "tYES"})
        location = store.create(COMPANY, "BinLocations", {"Warehouse": "W2", "BinCode": "W2-A"})
        store.patch(COMPANY, "Warehouses", "W2", {"DefaultBin": location["AbsEntry"], "DefaultBinEnforced": "tYES"})
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
            {"ItemCode": "LOT", "WarehouseCode": "W2", "Quantity": "2.125", "UnitPrice": "7.2",
             "BatchNumbers": [{"BatchNumber": "LOT-01", "Quantity": "2.125"}]},
        ]})
        store.create(COMPANY, "Items", {
            "ItemCode": "FIFO", "ItemName": "FIFO product", "CostAccountingMethod": "bis_FIFO",
        })
        for quantity, price in ((2, 10), (3, 20)):
            store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
                {"ItemCode": "FIFO", "WarehouseCode": "W1", "Quantity": quantity, "Price": price},
            ]})
        store.create(COMPANY, "InventoryGenExits", {"DocumentLines": [
            {"ItemCode": "FIFO", "WarehouseCode": "W1", "Quantity": 3},
        ]})
        store.create(COMPANY, "Items", {
            "ItemCode": "STD", "ItemName": "Standard cost product", "CostAccountingMethod": "bis_Standard", "AvgStdPrice": 5,
        })
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
            {"ItemCode": "STD", "WarehouseCode": "W1", "Quantity": 2, "Price": 7},
        ]})
        store.create(COMPANY, "Items", {"ItemCode": "BATCH", "ItemName": "Valued batch",
                                        "CostAccountingMethod": "bis_SNB", "ManageBatchNumbers": "tYES"})
        stock_line = {"ItemCode": "BATCH", "WarehouseCode": "W1", "Quantity": 4,
                      "BatchNumbers": [{"BatchNumber": "REVAL-LOT", "Quantity": 4}]}
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [{**stock_line, "Price": 8}]})
        store.create(COMPANY, "InventoryGenExits", {"DocumentLines": [
            {**stock_line, "Quantity": 1, "BatchNumbers": [{"BatchNumber": "REVAL-LOT", "Quantity": 1}]},
        ]})
        batch = next(row for row in store.list(COMPANY, "BatchNumberDetails") if row["ItemCode"] == "BATCH")
        store.create(COMPANY, "MaterialRevaluation", {"RevalType": "P", "MaterialRevaluationLines": [
            {"ItemCode": "BATCH", "SNBLinesCollection": [{"SnbAbsEntry": batch["DocEntry"], "NewCost": 10}]},
        ]})
        store.create(COMPANY, "BusinessPartners", {"CardCode": "C1", "CardName": "Customer", "CardType": "cCustomer"})
        store.create(COMPANY, "Items", {"ItemCode": "PRICE", "ItemName": "Price adjustment batch",
                                        "CostAccountingMethod": "bis_SNB", "ManageBatchNumbers": "tYES"})
        price_receipt = store.create(COMPANY, "PurchaseDeliveryNotes", {"CardCode": "V1", "DocumentLines": [
            {"ItemCode": "PRICE", "WarehouseCode": "W1", "Quantity": 4, "Price": 8,
             "BatchNumbers": [{"BatchNumber": "PRICE-LOT", "Quantity": 4}]},
        ]})
        store.create(COMPANY, "Invoices", {"CardCode": "C1", "DocumentLines": [
            {"ItemCode": "PRICE", "WarehouseCode": "W1", "Quantity": 1, "Price": 20,
             "BatchNumbers": [{"BatchNumber": "PRICE-LOT", "Quantity": 1}]},
        ]})
        store.create(COMPANY, "PurchaseInvoices", {"CardCode": "V1", "DocumentLines": [
            {"BaseType": 20, "BaseEntry": price_receipt["DocEntry"], "BaseLine": 0, "Price": 10},
        ]})
        store.recalculate_costs(COMPANY, "gross-profit", date=DOC_DATE, apply=True)
        for code in ("CLOSE-C", "CLOSE-F"):
            store.create(COMPANY, "Items", {"ItemCode": code, "ItemName": code})
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
            {"ItemCode": "CLOSE-C", "WarehouseCode": "W1", "Quantity": 3, "Price": 9}
        ]})
        store.create(COMPANY, "ProductTrees", {"TreeCode": "CLOSE-F", "TreeType": "iProductionTree",
                     "ProductTreeLines": [{"ItemCode": "CLOSE-C", "Quantity": 1, "IssueMethod": "im_Backflush"}]})
        close_order = store.create(COMPANY, "ProductionOrders", {"ItemNo": "CLOSE-F", "Warehouse": "W1",
                                   "DueDate": DOC_DATE, "PlannedQuantity": 3})["AbsoluteEntry"]
        store.patch(COMPANY, "ProductionOrders", close_order, {"ProductionOrderStatus": "boposReleased"})
        store.create(COMPANY, "InventoryGenEntries", {"DocDate": DOC_DATE, "DocumentLines": [
            {"BaseType": 202, "BaseEntry": close_order, "Quantity": 3, "Price": 6}
        ]})
        store.set_gross_profit_price(COMPANY, -2, "CLOSE-F", 5)
        store.create(COMPANY, "Invoices", {"CardCode": "C1", "DocumentLines": [
            {"ItemCode": "CLOSE-F", "WarehouseCode": "W1", "Quantity": 1, "Price": 10, "GrossBase": -2}
        ]})
        store.patch(COMPANY, "ProductionOrders", close_order, {"ProductionOrderStatus": "boposClosed", "ClosingDate": DOC_DATE})
        dispatched = store.create(COMPANY, "DeliveryNotes", {"CardCode": "C1", "DocumentLines": [
            {"ItemCode": "CLOSE-F", "WarehouseCode": "W1", "Quantity": 1, "Price": 12}
        ]})
        request = store.create(COMPANY, "ReturnRequest", {"CardCode": "C1", "DocumentLines": [
            {"BaseType": 15, "BaseEntry": dispatched["DocEntry"], "BaseLine": 0, "ReturnReason": 2, "ReturnAction": 4}
        ]})
        returned = store.create(COMPANY, "Returns", {"CardCode": "C1", "DocumentLines": [
            {"BaseType": 234000031, "BaseEntry": request["DocEntry"], "BaseLine": 0}
        ]})
        credit = store.create(COMPANY, "CreditNotes", {"CardCode": "C1", "DocumentLines": [
            {"BaseType": 16, "BaseEntry": returned["DocEntry"], "BaseLine": 0}
        ]})
        store.action(COMPANY, "CreditNotes", credit["DocEntry"], "Cancel")
        store.create(COMPANY, "DeliveryNotes", {"CardCode": "C1", "DocumentLines": [
            {"BaseType": 16, "BaseEntry": returned["DocEntry"], "BaseLine": 0}
        ]})
        store.create(COMPANY, "Items", {"ItemCode": "LND-SMOKE", "ItemName": "Landed cost smoke"})
        landed_receipt = store.create(COMPANY, "PurchaseDeliveryNotes", {"CardCode": "V1", "DocDate": DOC_DATE,
            "DocumentLines": [{"ItemCode": "LND-SMOKE", "WarehouseCode": "W1", "Quantity": 2, "Price": 25}]})
        store.create(COMPANY, "LandedCostsCodes", {"Code": "FR", "Name": "Freight", "AllocationBy": "asQuantity",
                                                "LandedCostsAllocationAccount": "220300"})
        store.create(COMPANY, "LandedCosts", {"PostingDate": DOC_DATE, "LandedCost_ItemLines": [
            {"BaseDocumentType": "asGoodsReceiptPO", "BaseEntry": landed_receipt["DocEntry"], "BaseLine": 0}],
            "LandedCost_CostLines": [{"LandedCostCode": "FR", "Amount": 20}]})
        store.create(COMPANY, "VatGroups", {"Code": "VAT10", "Name": "Input VAT", "Category": "bovcInputTax",
                                          "TaxAccount": "120300", "VatGroups_Lines": [{"Effectivefrom": DOC_DATE, "Rate": 10}]})
        freight_invoice = store.create(COMPANY, "PurchaseInvoices", {
            "CardCode": "V1", "DocType": "dDocument_Service", "DocDate": DOC_DATE,
            "DocumentLines": [{"AccountCode": "220300", "LineTotal": 20, "VatGroup": "VAT10"}],
        })
        store.create(COMPANY, "VendorPayments", {"CardCode": "V1", "DocDate": DOC_DATE,
                     "TransferAccount": "100000", "TransferSum": 10,
                     "PaymentInvoices": [{"DocEntry": freight_invoice["DocEntry"], "SumApplied": 10}]})
        store.create(COMPANY, "BusinessPartners", {"CardCode": "RECON-SMOKE", "CardName": "Reconciliation supplier",
                                                   "CardType": "cSupplier"})
        store.create(COMPANY, "PurchaseInvoices", {
            "CardCode": "RECON-SMOKE", "DocDate": DOC_DATE, "DocType": "dDocument_Service",
            "DocumentLines": [{"AccountCode": "220300", "LineTotal": 30}],
        })
        store.create(COMPANY, "VendorPayments", {"CardCode": "RECON-SMOKE", "DocDate": DOC_DATE,
                                                  "TransferAccount": "100000", "TransferSum": 15})
        opened = store.finance_action(COMPANY, "InternalReconciliationsService_GetOpenTransactions", {
            "InternalReconciliationOpenTransParams": {"CardOrAccount": "coaCard", "ReconDate": DOC_DATE,
                                                        "InternalReconciliationBPs": [{"BPCode": "RECON-SMOKE"}]},
        })
        store.create(COMPANY, "InternalReconciliations", {
            "CardOrAccount": "coaCard", "ReconDate": DOC_DATE,
            "InternalReconciliationOpenTransRows": [
                {**row, "Selected": "tYES", "ReconcileAmount": 15}
                for row in opened["InternalReconciliationOpenTransRows"]
            ],
        })
        for code in ("YIELD-C", "YIELD-F"):
            store.create(COMPANY, "Items", {"ItemCode": code, "ItemName": code})
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
            {"ItemCode": "YIELD-C", "WarehouseCode": "W1", "Quantity": 2, "Price": 4},
        ]})
        store.create(COMPANY, "ProductTrees", {"TreeCode": "YIELD-F", "TreeType": "iProductionTree",
                     "ProductTreeLines": [{"ItemCode": "YIELD-C", "Quantity": 1, "IssueMethod": "im_Backflush"}]})
        yield_order = store.create(COMPANY, "ProductionOrders", {"ItemNo": "YIELD-F", "Warehouse": "W1",
                                  "DueDate": DOC_DATE, "PlannedQuantity": 2})["AbsoluteEntry"]
        store.patch(COMPANY, "ProductionOrders", yield_order, {"ProductionOrderStatus": "boposReleased"})
        store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
            {"BaseType": 202, "BaseEntry": yield_order, "Quantity": 1, "Price": 4, "TransactionType": "botrntReject"},
        ]})
    output = directory / f"{dialect}.sql"
    subprocess.run([sys.executable, ROOT / "b1emu", "export", "--state-dir", state,
                    "--format", dialect, "--output", output], check=True, capture_output=True, timeout=30)
    return output, order["DocNum"]


def execute_file(cursor, script, dialect):
    if dialect == "sqlserver":
        cursor.execute(script.read_text(encoding="utf-8"))
        while cursor.nextset():
            pass  # ODBC may surface a later statement's error on the next result.
    else:
        # The HANA exporter emits one statement per physical line and escapes CR and LF in data.
        with script.open(encoding="utf-8") as statements:
            for line in statements:
                if line.startswith("--") or not line.strip():
                    continue
                statement = line.rstrip()
                if not statement.endswith(";"):
                    raise CheckError("Expected one terminated HANA statement per line.")
                cursor.execute(statement[:-1])


def sqlserver_error_codes(error):
    # pyodbc reports the SQLSTATE first, then ODBC diagnostics with parenthesized native codes.
    return {int(code) for field in error.args[1:] if isinstance(field, str)
            for code in re.findall(r"\((-?\d+)\)(?=\s*(?:\([^()]*\))?(?:;|$))", field)}


def hana_error_codes(error):
    return {error.args[0]} if error.args and isinstance(error.args[0], int) else set()


@contextmanager
def driver_operation(driver, codes, operation):
    try:
        yield
    except driver.Error as error:
        details = sorted(codes(error))
        if not details and error.args and isinstance(error.args[0], str):
            if re.fullmatch(r"[A-Z0-9]{5}", error.args[0]):
                details = [error.args[0]]
        suffix = f" (driver codes {', '.join(map(str, details))})" if details else ""
        raise CheckError(f"{operation} failed{suffix}.") from None


def joined_report(cursor, dialect, schema, doc_number):
    quote = (lambda name: f"[{name}]") if dialect == "sqlserver" else (lambda name: f'"{name}"')
    sources = {table: f"{quote(schema)}.{quote(table)}" for table in ("OPOR", "POR1", "PDN1", "OITW", "OCRD")}
    cursor.execute(f"""
        SELECT po.{quote('DocNum')}, detail.{quote('OpenQty')}, receipt.{quote('Quantity')},
               stock.{quote('OnHand')}, supplier.{quote('CardName')},
               po.{quote('Comments')}, po.{quote('DocDate')}, detail.{quote('BaseEntry')}
        FROM {sources['OPOR']} po
        JOIN {sources['POR1']} detail ON po.{quote('DocEntry')} = detail.{quote('DocEntry')}
        JOIN {sources['PDN1']} receipt ON receipt.{quote('BaseEntry')} = detail.{quote('DocEntry')}
            AND receipt.{quote('BaseType')} = 22 AND receipt.{quote('BaseLine')} = detail.{quote('LineNum')}
        JOIN {sources['OITW']} stock ON stock.{quote('ItemCode')} = receipt.{quote('ItemCode')}
            AND stock.{quote('WhsCode')} = receipt.{quote('WhsCode')}
        JOIN {sources['OCRD']} supplier ON supplier.{quote('CardCode')} = po.{quote('CardCode')}
    """)
    rows = [tuple(row) for row in cursor.fetchall()]
    expected = [(doc_number, Decimal("6.125"), Decimal("4"), Decimal("4"), SUPPLIER,
                 COMMENTS, date.fromisoformat(DOC_DATE), None)]
    if rows != expected or not all(isinstance(value, Decimal) for value in rows[0][1:4]):
        raise CheckError("The purchase, receipt, supplier and stock join differed from the fixture.")
    cursor.execute(f"""
        SELECT tree.{quote('Qauntity')}, component.{quote('Quantity')}, component.{quote('IssueMthd')},
               component.{quote('Warehouse')}, item.{quote('ItemCode')}
        FROM {quote(schema)}.{quote('OITT')} tree
        JOIN {quote(schema)}.{quote('ITT1')} component ON component.{quote('Father')} = tree.{quote('Code')}
        JOIN {quote(schema)}.{quote('OITM')} item ON item.{quote('ItemCode')} = component.{quote('Code')}
        WHERE tree.{quote('Code')} = 'FIN'
    """)
    bom = [tuple(row) for row in cursor.fetchall()]
    if bom != [(Decimal("3"), Decimal("2"), "B", "W1", "I1")]:
        raise CheckError("The bill of materials and component join differed from the fixture.")
    cursor.execute(f"""
        SELECT production.{quote('Uom')}, detail.{quote('PlannedQty')}, detail.{quote('AdditQty')}, component.{quote('AddQuantit')}
        FROM {quote(schema)}.{quote('OWOR')} production
        JOIN {quote(schema)}.{quote('WOR1')} detail ON detail.{quote('DocEntry')} = production.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('ITT1')} component ON component.{quote('Father')} = production.{quote('ItemCode')}
            AND component.{quote('ChildNum')} = detail.{quote('LineNum')}
        WHERE production.{quote('ItemCode')} = 'FIN'
    """)
    production = [tuple(row) for row in cursor.fetchall()]
    if production != [("T", Decimal("2.5"), Decimal("0.5"), Decimal("0.5"))]:
        raise CheckError("The production inventory unit and fixed component quantity differed from the fixture.")
    cursor.execute(f"""
        SELECT unit.{quote('UomCode')}, movement.{quote('Quantity')}, movement.{quote('InvQty')}, stock.{quote('OnHand')}
        FROM {quote(schema)}.{quote('IGN1')} movement
        JOIN {quote(schema)}.{quote('OUOM')} unit ON unit.{quote('UomEntry')} = movement.{quote('UomEntry')}
        JOIN {quote(schema)}.{quote('OITW')} stock
            ON stock.{quote('ItemCode')} = movement.{quote('ItemCode')} AND stock.{quote('WhsCode')} = movement.{quote('WhsCode')}
    """)
    movement = [tuple(row) for row in cursor.fetchall()]
    if movement != [("BAG", Decimal("30"), Decimal("1.5"), Decimal("2.5"))]:
        raise CheckError("The warehouse stock and converted movement quantities differed from the fixture.")
    cursor.execute(f"""
        SELECT invoice.{quote('InvQty')}, credit.{quote('UomCode')}, credit.{quote('Quantity')},
               credit.{quote('InvQty')}, credit.{quote('NoInvtryMv')}
        FROM {quote(schema)}.{quote('PCH1')} invoice
        JOIN {quote(schema)}.{quote('RPC1')} credit ON credit.{quote('BaseEntry')} = invoice.{quote('DocEntry')}
            AND credit.{quote('BaseLine')} = invoice.{quote('LineNum')} AND credit.{quote('BaseType')} = 18
        ORDER BY credit.{quote('LineNum')}
    """)
    credit_lines = [tuple(row) for row in cursor.fetchall()]
    if credit_lines != [(Decimal("2"), "BAG", Decimal("20"), Decimal("1"), flag) for flag in ("N", "Y")]:
        raise CheckError("The credit memo's converted quantities or inventory movement flags differed from the fixture.")
    cursor.execute(f"""
        SELECT count_unit.{quote('UomCode')}, count_unit.{quote('UomQty')}, posted_unit.{quote('CountQty')},
               posting.{quote('CountQty')}, posting.{quote('Quantity')}
        FROM {quote(schema)}.{quote('IQR1')} posting
        JOIN {quote(schema)}.{quote('IQR2')} posted_unit ON posted_unit.{quote('DocEntry')} = posting.{quote('DocEntry')}
            AND posted_unit.{quote('LineNum')} = posting.{quote('DocLineNum')}
        JOIN {quote(schema)}.{quote('INC2')} count_unit ON count_unit.{quote('DocEntry')} = posting.{quote('BaseEntry')}
            AND count_unit.{quote('LineNum')} = posting.{quote('BaseLine')}
            AND count_unit.{quote('ChildNum')} = posted_unit.{quote('ChildNum')}
        ORDER BY posted_unit.{quote('ChildNum')}
    """)
    count_rows = [tuple(row) for row in cursor.fetchall()]
    if count_rows != [("BAG", Decimal("30"), Decimal("1.5"), Decimal("2.5"), Decimal("0")),
                      ("T", Decimal("1"), Decimal("1"), Decimal("2.5"), Decimal("0"))]:
        raise CheckError("The inventory count and posting unit breakdown differed from the fixture.")
    cursor.execute(f"""
        SELECT header.{quote('CountDate')}, header.{quote('CountTime')}, posting.{quote('ItemCode')},
               posting.{quote('BaseEntry')}, posting.{quote('BaseLine')}
        FROM {quote(schema)}.{quote('OIQR')} header
        JOIN {quote(schema)}.{quote('IQR1')} posting ON posting.{quote('DocEntry')} = header.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('OINC')} counting ON counting.{quote('DocEntry')} = posting.{quote('BaseEntry')}
            AND counting.{quote('CountDate')} = posting.{quote('CountDate')}
            AND counting.{quote('CountTime')} = posting.{quote('CountTime')}
        ORDER BY posting.{quote('DocLineNum')}
    """)
    if [tuple(row) for row in cursor.fetchall()] != [(None, None, "FIN", 1, 1), (None, None, "I1", 2, 1)]:
        raise CheckError("The inventory posting source lines or count timestamps differed from the fixture.")
    cursor.execute(f"""
        SELECT batch.{quote('DistNumber')}, location.{quote('BinCode')}, positions.{quote('OnHandQty')},
               detail.{quote('Quantity')}, bin_log.{quote('Quantity')}, receipt.{quote('Quantity')}
        FROM {quote(schema)}.{quote('OBTN')} batch
        JOIN {quote(schema)}.{quote('OBBQ')} positions ON positions.{quote('SnBMDAbs')} = batch.{quote('AbsEntry')}
        JOIN {quote(schema)}.{quote('OBIN')} location ON location.{quote('AbsEntry')} = positions.{quote('BinAbs')}
        JOIN {quote(schema)}.{quote('OWHS')} warehouse ON warehouse.{quote('WhsCode')} = location.{quote('WhsCode')}
            AND warehouse.{quote('DftBinAbs')} = location.{quote('AbsEntry')}
            AND warehouse.{quote('DftBinEnfd')} = 'Y'
        JOIN {quote(schema)}.{quote('ITL1')} detail ON detail.{quote('MdAbsEntry')} = batch.{quote('AbsEntry')}
        JOIN {quote(schema)}.{quote('OITL')} log ON log.{quote('LogEntry')} = detail.{quote('LogEntry')}
            AND log.{quote('DocType')} = 59
        JOIN {quote(schema)}.{quote('OBTL')} bin_log ON bin_log.{quote('ITLEntry')} = log.{quote('LogEntry')}
            AND bin_log.{quote('BinAbs')} = location.{quote('AbsEntry')}
        JOIN {quote(schema)}.{quote('IGN1')} receipt ON receipt.{quote('DocEntry')} = log.{quote('DocEntry')}
            AND receipt.{quote('LineNum')} = log.{quote('DocLine')}
    """)
    if [tuple(row) for row in cursor.fetchall()] != [("LOT-01", "W2-A", *(Decimal("2.125"),) * 4)]:
        raise CheckError("The batch, bin, transaction history and goods receipt join differed from the fixture.")
    cursor.execute(f"""
        SELECT movement.{quote('ItemCode')}, movement.{quote('InQty')}, layer.{quote('TransValue')},
               SUM(journal_line.{quote('Debit')}), SUM(journal_line.{quote('Credit')})
        FROM {quote(schema)}.{quote('OIVL')} movement
        JOIN {quote(schema)}.{quote('IVL1')} layer ON layer.{quote('TransSeq')} = movement.{quote('TransSeq')}
        JOIN {quote(schema)}.{quote('OIGN')} receipt ON receipt.{quote('DocEntry')} = movement.{quote('CreatedBy')}
        JOIN {quote(schema)}.{quote('OJDT')} journal ON journal.{quote('TransId')} = receipt.{quote('TransId')}
        JOIN {quote(schema)}.{quote('JDT1')} journal_line ON journal_line.{quote('TransId')} = journal.{quote('TransId')}
        WHERE movement.{quote('TransType')} = 59 AND movement.{quote('ItemCode')} = 'LOT'
        GROUP BY movement.{quote('ItemCode')}, movement.{quote('InQty')}, layer.{quote('TransValue')}
    """)
    if [tuple(row) for row in cursor.fetchall()] != [("LOT", Decimal("2.125"), *(Decimal("15.3"),) * 3)]:
        raise CheckError("The inventory valuation and balanced journal entries differed from the fixture.")
    cursor.execute(f"""
        SELECT movement.{quote('CostMethod')}, layers.{quote('LayerOutQ')}, layers.{quote('TransValue')},
               queue.{quote('OpenQty')}, queue.{quote('OpenValue')}
        FROM {quote(schema)}.{quote('OIVL')} movement
        JOIN {quote(schema)}.{quote('IVL1')} layers ON layers.{quote('TransSeq')} = movement.{quote('TransSeq')}
        LEFT JOIN {quote(schema)}.{quote('OIVQ')} queue ON queue.{quote('LayerID')} = layers.{quote('LayerID')}
        WHERE movement.{quote('TransType')} = 60 AND movement.{quote('ItemCode')} = 'FIFO'
        ORDER BY layers.{quote('LayerID')}
    """)
    if [tuple(row) for row in cursor.fetchall()] != [
        ("F", Decimal("2"), Decimal("-20"), None, None),
        ("F", Decimal("1"), Decimal("-20"), Decimal("2"), Decimal("40")),
    ]:
        raise CheckError("The FIFO issue and open-layer balances differed from the fixture.")
    cursor.execute(f"""
        SELECT item.{quote('EvalSystem')}, item.{quote('AvgPrice')},
               layer.{quote('TransValue')}, line.{quote('Debit')}, line.{quote('Credit')}
        FROM {quote(schema)}.{quote('OITM')} item
        JOIN {quote(schema)}.{quote('OIVL')} movement ON movement.{quote('ItemCode')} = item.{quote('ItemCode')}
        JOIN {quote(schema)}.{quote('IVL1')} layer ON layer.{quote('TransSeq')} = movement.{quote('TransSeq')}
        JOIN {quote(schema)}.{quote('OIGN')} receipt ON receipt.{quote('DocEntry')} = movement.{quote('CreatedBy')}
        JOIN {quote(schema)}.{quote('JDT1')} line ON line.{quote('TransId')} = receipt.{quote('TransId')}
        WHERE item.{quote('ItemCode')} = 'STD' AND movement.{quote('TransType')} = 59 AND line.{quote('Account')} = '510600'
    """)
    if [tuple(row) for row in cursor.fetchall()] != [("S", Decimal("5"), Decimal("10"), Decimal("4"), Decimal("0"))]:
        raise CheckError("The standard cost and purchase price variance differed from the fixture.")
    cursor.execute(f"""
        SELECT batch.{quote('DistNumber')}, batch.{quote('CostTotal')}, batch.{quote('Balance')},
               detail.{quote('DebCred')}, detail.{quote('RToStock')},
               value_log.{quote('TransValue')}, value_log.{quote('PriceDiff')},
               SUM(lines.{quote('Debit')}), SUM(lines.{quote('Credit')})
        FROM {quote(schema)}.{quote('OMRV')} document
        JOIN {quote(schema)}.{quote('MRV3')} detail ON detail.{quote('DocEntry')} = document.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('OBTN')} batch ON batch.{quote('AbsEntry')} = detail.{quote('SnbAbsEnt')}
        JOIN {quote(schema)}.{quote('OBVL')} value_log ON value_log.{quote('DocEntry')} = document.{quote('DocEntry')}
            AND value_log.{quote('DocType')} = 162 AND value_log.{quote('MdAbsEntry')} = batch.{quote('AbsEntry')}
        JOIN {quote(schema)}.{quote('JDT1')} lines ON lines.{quote('TransId')} = document.{quote('TransId')}
        GROUP BY batch.{quote('DistNumber')}, batch.{quote('CostTotal')}, batch.{quote('Balance')},
                 detail.{quote('DebCred')}, detail.{quote('RToStock')}, value_log.{quote('TransValue')}, value_log.{quote('PriceDiff')}
    """)
    expected = ("REVAL-LOT", *(Decimal(value) for value in ("40", "30", "8", "6", "6", "2", "8", "8")))
    if [tuple(row) for row in cursor.fetchall()] != [expected]:
        raise CheckError("The batch revaluation did not reconcile to the stock value and journal.")
    cursor.execute(f"""
        SELECT invoice.{quote('GrossBuyPr')}, invoice.{quote('GPTtlBasPr')}, invoice.{quote('GrssProfit')},
               valuation.{quote('TransValue')}, valuation.{quote('PriceDiff')}, debit.{quote('Debit')},
               credit.{quote('Credit')}
        FROM {quote(schema)}.{quote('INV1')} invoice
        JOIN {quote(schema)}.{quote('OBVL')} valuation
            ON valuation.{quote('ItemCode')} = invoice.{quote('ItemCode')} AND valuation.{quote('DocType')} = 18
        JOIN {quote(schema)}.{quote('OJDT')} posting ON posting.{quote('TransType')} = '30'
        JOIN {quote(schema)}.{quote('JDT1')} debit
            ON debit.{quote('TransId')} = posting.{quote('TransId')} AND debit.{quote('Account')} = '510300'
        JOIN {quote(schema)}.{quote('JDT1')} credit
            ON credit.{quote('TransId')} = posting.{quote('TransId')} AND credit.{quote('Account')} = '510500'
        WHERE invoice.{quote('ItemCode')} = 'PRICE'
    """)
    expected = tuple(Decimal(value) for value in (10, 10, 10, 6, 2, 2, 2))
    if [tuple(row) for row in cursor.fetchall()] != [expected]:
        raise CheckError("The A/P price adjustment, recalculated gross profit, or COGS journal differed from the fixture.")
    cursor.execute(f"""
        SELECT orders.{quote('CloseDate')}, journal.{quote('TransType')}, variance.{quote('Debit')},
               inventory.{quote('Debit')}, wip.{quote('Credit')},
               sales.{quote('GrossBase')}, sales.{quote('GrossBuyPr')}, sales.{quote('GrssProfit')}
        FROM {quote(schema)}.{quote('OWOR')} orders
        JOIN {quote(schema)}.{quote('OJDT')} journal ON orders.{quote('TransId')} = journal.{quote('TransId')}
        JOIN {quote(schema)}.{quote('JDT1')} variance
            ON variance.{quote('TransId')} = journal.{quote('TransId')} AND variance.{quote('Account')} = '510900'
        JOIN {quote(schema)}.{quote('JDT1')} inventory
            ON inventory.{quote('TransId')} = journal.{quote('TransId')} AND inventory.{quote('Account')} = '110000'
        JOIN {quote(schema)}.{quote('JDT1')} wip
            ON wip.{quote('TransId')} = journal.{quote('TransId')} AND wip.{quote('Account')} = '120000'
        JOIN {quote(schema)}.{quote('INV1')} sales ON sales.{quote('ItemCode')} = orders.{quote('ItemCode')}
        WHERE orders.{quote('ItemCode')} = 'CLOSE-F'
    """)
    expected = (date.fromisoformat(DOC_DATE), "202", Decimal(3), Decimal(6), Decimal(9), -2, Decimal(5), Decimal(5))
    if [tuple(row) for row in cursor.fetchall()] != [expected]:
        raise CheckError("The production closure or alternate sales gross-profit base differed from the fixture.")
    cursor.execute(f"""
        SELECT r.{quote('GrossBuyPr')}, r.{quote('GrssProfit')}, c.{quote('NoInvtryMv')}, c.{quote('GrssProfit')},
               inventory.{quote('Debit')}, cogs.{quote('Credit')}, revenue.{quote('Debit')}, ar.{quote('Credit')}
        FROM {quote(schema)}.{quote('RDN1')} r
        JOIN {quote(schema)}.{quote('ORDN')} rh ON rh.{quote('DocEntry')} = r.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('RIN1')} c ON c.{quote('BaseType')} = 16
            AND c.{quote('BaseEntry')} = r.{quote('DocEntry')} AND c.{quote('BaseLine')} = r.{quote('LineNum')}
        JOIN {quote(schema)}.{quote('ORIN')} ch ON ch.{quote('DocEntry')} = c.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('JDT1')} inventory
            ON inventory.{quote('TransId')} = rh.{quote('TransId')} AND inventory.{quote('Account')} = '110000'
        JOIN {quote(schema)}.{quote('JDT1')} cogs
            ON cogs.{quote('TransId')} = rh.{quote('TransId')} AND cogs.{quote('Account')} = '510300'
        JOIN {quote(schema)}.{quote('JDT1')} revenue
            ON revenue.{quote('TransId')} = ch.{quote('TransId')} AND revenue.{quote('Account')} = '410000'
        JOIN {quote(schema)}.{quote('JDT1')} ar
            ON ar.{quote('TransId')} = ch.{quote('TransId')} AND ar.{quote('Account')} = '130000'
        WHERE NOT EXISTS (SELECT 1 FROM {quote(schema)}.{quote('OIVL')} v
                          WHERE v.{quote('TransType')} = 14 AND v.{quote('CreatedBy')} = c.{quote('DocEntry')})
    """)
    expected = (Decimal(9), Decimal(-3), "Y", Decimal(-3), Decimal(9), Decimal(9), Decimal(12), Decimal(12))
    if [tuple(row) for row in cursor.fetchall()] != [expected]:
        raise CheckError("The A/R return and credit did not reconcile to gross profit, stock, and their journals.")
    cursor.execute(f"""
        SELECT req.{quote('DocStatus')}, req.{quote('TransId')}, r.{quote('ReturnRsn')}, r.{quote('ReturnAct')},
               d.{quote('GrossBuyPr')}, original.{quote('CANCELED')}, reversal.{quote('CANCELED')},
               detail.{quote('GrssProfit')}, ar.{quote('Debit')}
        FROM {quote(schema)}.{quote('ORRR')} req
        JOIN {quote(schema)}.{quote('RRR1')} r ON r.{quote('DocEntry')} = req.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('RDN1')} returned ON returned.{quote('BaseType')} = 234000031
            AND returned.{quote('BaseEntry')} = r.{quote('DocEntry')} AND returned.{quote('BaseLine')} = r.{quote('LineNum')}
        JOIN {quote(schema)}.{quote('DLN1')} d ON d.{quote('BaseType')} = 16
            AND d.{quote('BaseEntry')} = returned.{quote('DocEntry')} AND d.{quote('BaseLine')} = returned.{quote('LineNum')}
        JOIN {quote(schema)}.{quote('RIN1')} credit ON credit.{quote('BaseType')} = 16
            AND credit.{quote('BaseEntry')} = returned.{quote('DocEntry')} AND credit.{quote('BaseLine')} = returned.{quote('LineNum')}
        JOIN {quote(schema)}.{quote('ORIN')} original ON original.{quote('DocEntry')} = credit.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('RIN1')} detail ON detail.{quote('BaseType')} = 14
            AND detail.{quote('BaseEntry')} = credit.{quote('DocEntry')} AND detail.{quote('BaseLine')} = credit.{quote('LineNum')}
        JOIN {quote(schema)}.{quote('ORIN')} reversal ON reversal.{quote('DocEntry')} = detail.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('JDT1')} ar ON ar.{quote('TransId')} = reversal.{quote('TransId')}
            AND ar.{quote('Account')} = '130000'
    """)
    if [tuple(row) for row in cursor.fetchall()] != [("C", None, 2, 4, Decimal(9), "Y", "C", Decimal(3), Decimal(12))]:
        raise CheckError("The A/R request, replacement delivery, or cancellation differed from the fixture.")
    cursor.execute(f"""
        SELECT h.{quote('CostSum')}, i.{quote('TtlExpndLC')}, c.{quote('CostSum')}, jl.{quote('Debit')}
        FROM {quote(schema)}.{quote('OIPF')} h
        JOIN {quote(schema)}.{quote('IPF1')} i ON i.{quote('DocEntry')} = h.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('IPF2')} c ON c.{quote('DocEntry')} = h.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('PDN1')} r ON r.{quote('DocEntry')} = i.{quote('BaseEntry')}
            AND i.{quote('BaseType')} = 20 AND r.{quote('LineNum')} = i.{quote('BaseLine')}
        JOIN {quote(schema)}.{quote('JDT1')} jl ON jl.{quote('TransId')} = h.{quote('JdtNum')}
        WHERE r.{quote('ItemCode')} = 'LND-SMOKE' AND jl.{quote('Account')} = '110000'
    """)
    if [tuple(row) for row in cursor.fetchall()] != [(Decimal(20),) * 4]:
        raise CheckError("The landed cost allocation or inventory journal differed from the fixture.")
    cursor.execute(f"""
        SELECT i.{quote('DocType')}, i.{quote('DocTotal')}, i.{quote('VatSum')}, i.{quote('PaidToDate')},
               p.{quote('SumApplied')}, h.{quote('DocTotal')}, jl.{quote('Credit')}
        FROM {quote(schema)}.{quote('OPCH')} i
        JOIN {quote(schema)}.{quote('VPM2')} p ON p.{quote('DocEntry')} = i.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('OVPM')} h ON h.{quote('DocEntry')} = p.{quote('DocNum')}
        JOIN {quote(schema)}.{quote('JDT1')} jl ON jl.{quote('TransId')} = h.{quote('TransId')}
        WHERE jl.{quote('Account')} = '100000'
    """)
    if [tuple(row) for row in cursor.fetchall()] != [("S", *(Decimal(value) for value in (22, 2, 10, 10, 10, 10)))]:
        raise CheckError("The taxed service invoice or vendor payment journal differed from the fixture.")
    cursor.execute(f"""
        SELECT r.{quote('Total')}, r.{quote('Canceled')}, l.{quote('ReconSum')},
               j.{quote('TransType')}, control.{quote('Debit')}, control.{quote('Credit')}
        FROM {quote(schema)}.{quote('OITR')} r
        JOIN {quote(schema)}.{quote('ITR1')} l ON l.{quote('ReconNum')} = r.{quote('ReconNum')}
        JOIN {quote(schema)}.{quote('OJDT')} j ON j.{quote('TransId')} = l.{quote('TransId')}
        JOIN {quote(schema)}.{quote('JDT1')} control ON control.{quote('TransId')} = l.{quote('TransId')}
            AND control.{quote('Line_ID')} = l.{quote('TransRowId')}
        WHERE l.{quote('ShortName')} = 'RECON-SMOKE' AND control.{quote('ShortName')} = l.{quote('ShortName')}
        ORDER BY j.{quote('TransType')}
    """)
    if [tuple(row) for row in cursor.fetchall()] != [
        (Decimal(15), "N", Decimal(15), "18", Decimal(0), Decimal(30)),
        (Decimal(15), "N", Decimal(15), "46", Decimal(15), Decimal(0)),
    ]:
        raise CheckError("Internal reconciliation amounts or linked control lines differed from the fixture.")
    cursor.execute(f"""
        SELECT production.{quote('RjctQty')}, receipt.{quote('TranType')}, stock.{quote('OnHand')}, stock.{quote('OnOrder')}
        FROM {quote(schema)}.{quote('OWOR')} production
        JOIN {quote(schema)}.{quote('IGN1')} receipt ON receipt.{quote('BaseEntry')} = production.{quote('DocEntry')}
        JOIN {quote(schema)}.{quote('OITW')} stock ON stock.{quote('ItemCode')} = production.{quote('ItemCode')}
            AND stock.{quote('WhsCode')} = production.{quote('Warehouse')}
        WHERE production.{quote('ItemCode')} = 'YIELD-F' AND receipt.{quote('BaseType')} = 202
    """)
    if [tuple(row) for row in cursor.fetchall()] != [(Decimal(1), "R", Decimal(1), Decimal(1))]:
        raise CheckError("The production rejection or remaining planned supply differed from the fixture.")


def rejected_write(cursor, driver, codes, denied, table, column):
    # The update is idempotent even if the configured server unexpectedly allows it.
    try:
        cursor.execute(f"UPDATE {table} SET {column} = {column}")
    except driver.Error as error:
        if denied not in codes(error):
            raise
    else:
        raise CheckError("The SELECT-only principal was allowed to update a reporting row.")


def odbc_value(value):
    return "{" + value.replace("}", "}}") + "}"


def check_sqlserver(driver, options, password, database, reader, script, doc_number):
    codes = sqlserver_error_codes
    # Physical disconnects release the newly created database before DROP DATABASE.
    driver.pooling = False
    trust = "yes" if options.trust_server_certificate else "no"
    settings = (f"DRIVER={odbc_value(SQLSERVER_DRIVER)};SERVER=tcp:127.0.0.1,{options.port};"
                f"UID={odbc_value(options.user)};PWD={odbc_value(password)};Encrypt=yes;TrustServerCertificate={trust};")

    def connect(target):
        connection = driver.connect(settings + f"DATABASE={target};", autocommit=True, timeout=10)
        connection.timeout = 30
        return connection

    with driver_operation(driver, codes, "SQL Server administrator connection"), closing(connect("master")) as admin:
        with closing(admin.cursor()) as cursor:
            version = str(cursor.execute("SELECT SERVERPROPERTY('ProductVersion')").fetchone()[0])
            with driver_operation(driver, codes, "Disposable database creation"):
                cursor.execute(f"CREATE DATABASE [{database}]")
            try:
                with driver_operation(driver, codes, "Disposable database connection"), closing(connect(database)) as test:
                    with closing(test.cursor()) as native:
                        if native.execute("SELECT DB_NAME()").fetchone()[0] != database:
                            raise CheckError("The connection did not select the disposable database.")
                        with driver_operation(driver, codes, "T-SQL export load"):
                            execute_file(native, script, "sqlserver")
                        with driver_operation(driver, codes, "SQL Server reader setup"):
                            native.execute(f"CREATE USER [{reader}] WITHOUT LOGIN")
                            native.execute(f"GRANT SELECT ON SCHEMA::[dbo] TO [{reader}]")
                            native.execute(f"EXECUTE AS USER = '{reader}'")
                            if native.execute("SELECT CURRENT_USER").fetchone()[0] != reader:
                                raise CheckError("SQL Server did not switch to the reporting reader.")
                        with driver_operation(driver, codes, "SQL Server reporting join"):
                            joined_report(native, "sqlserver", "dbo", doc_number)
                        with driver_operation(driver, codes, "SQL Server permission check"):
                            rejected_write(native, driver, codes, 229, "[dbo].[OPOR]", "[Comments]")
            finally:
                failure = sys.exc_info()[1]
                try:
                    with driver_operation(driver, codes, f"Cleanup of database {database}"):
                        cursor.execute(f"ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE;\n"
                                       f"DROP DATABASE [{database}];")
                        while cursor.nextset():
                            pass
                except CheckError as cleanup:
                    if isinstance(failure, CheckError):
                        raise CheckError(f"{failure} {cleanup}") from None
                    raise
    return version


def check_hana(driver, options, password, schema, reader, script, doc_number):
    codes = hana_error_codes
    reader_password = "Lab1a" + token_hex(20)

    def connect(user, secret, *, autocommit=True):
        return driver.connect(address="127.0.0.1", port=options.port, user=user, password=secret,
                              autocommit=autocommit, connectTimeout=10000, encrypt=True,
                              sslValidateCertificate=not options.trust_server_certificate)

    with driver_operation(driver, codes, "HANA administrator connection"), closing(connect(options.user, password)) as admin:
        with closing(admin.cursor()) as cursor:
            cursor.execute("SELECT VERSION FROM SYS.M_DATABASE")
            version = str(cursor.fetchone()[0])
            with driver_operation(driver, codes, "Disposable schema creation"):
                cursor.execute(f'CREATE SCHEMA "{schema}"')
            try:
                with driver_operation(driver, codes, "HANA SQL export load"):
                    with closing(connect(options.user, password, autocommit=False)) as load, closing(load.cursor()) as native:
                        native.execute(f'SET SCHEMA "{schema}"')
                        native.execute("SELECT CURRENT_SCHEMA FROM DUMMY")
                        if native.fetchone()[0] != schema:
                            raise CheckError("The connection did not select the disposable schema.")
                        execute_file(native, script, "hana")
                with driver_operation(driver, codes, "HANA reader creation"):
                    cursor.execute(f'CREATE USER "{reader}" PASSWORD "{reader_password}" NO FORCE_FIRST_PASSWORD_CHANGE')
                try:
                    with driver_operation(driver, codes, "HANA reader grant"):
                        cursor.execute(f'GRANT SELECT ON SCHEMA "{schema}" TO "{reader}"')
                    with driver_operation(driver, codes, "HANA reader connection"):
                        with closing(connect(reader, reader_password)) as read, closing(read.cursor()) as native:
                            native.execute("SELECT CURRENT_USER FROM DUMMY")
                            if native.fetchone()[0] != reader:
                                raise CheckError("HANA did not connect as the reporting reader.")
                            with driver_operation(driver, codes, "HANA reporting join"):
                                joined_report(native, "hana", schema, doc_number)
                            with driver_operation(driver, codes, "HANA permission check"):
                                rejected_write(native, driver, codes, 258, f'"{schema}"."OPOR"', '"Comments"')
                finally:
                    with driver_operation(driver, codes, f"Cleanup of reader {reader}"):
                        cursor.execute(f'DROP USER "{reader}" CASCADE')
            finally:
                with driver_operation(driver, codes, f"Cleanup of schema {schema}"):
                    cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
    return version


def load_driver(dialect):
    if dialect == "sqlserver":
        try:
            import pyodbc
        except ImportError:
            raise CheckError("Install pyodbc and Microsoft ODBC Driver 18 for SQL Server.") from None
        if SQLSERVER_DRIVER not in pyodbc.drivers():
            raise CheckError("Microsoft ODBC Driver 18 for SQL Server is not registered with ODBC.")
        return pyodbc, check_sqlserver
    try:
        from hdbcli import dbapi
    except ImportError:
        raise CheckError("Install the SAP HANA Client Python package (hdbcli).") from None
    return dbapi, check_hana


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dialect", choices=("sqlserver", "hana"))
    parser.add_argument("--port", type=int, help="port on 127.0.0.1 (default 1433 for SQL Server)")
    parser.add_argument("--user", required=True, help="setup account on the disposable instance")
    parser.add_argument("--trust-server-certificate", action="store_true", help="allow a self-signed lab certificate")
    options = parser.parse_args(argv)
    if options.port is None and options.dialect == "sqlserver":
        options.port = 1433
    if options.port is None or not 1 <= options.port <= 65535:
        parser.error("supply a valid --port for the loopback database instance")

    marker = uuid4().hex[:20].upper()
    scope = f"B1EMU_SMOKE_{marker}"
    reader = f"B1EMU_READ_{marker}"
    try:
        driver, check = load_driver(options.dialect)
        password = os.environ.get("B1EMU_NATIVE_PASSWORD")
        if password is None:
            if not sys.stdin.isatty():
                raise CheckError("Set B1EMU_NATIVE_PASSWORD or run in a terminal for a hidden prompt.")
            password = getpass.getpass("Native runtime password: ")
        if not password or "\0" in password or "\0" in options.user:
            raise CheckError("Supply a valid account and nonempty password.")
        with TemporaryDirectory(prefix="b1emu-native-") as temporary:
            script, doc_number = export_fixture(Path(temporary), options.dialect)
            print(f"Checking disposable reporting scope {scope} with reader {reader}.", file=sys.stderr, flush=True)
            version = check(driver, options, password, scope, reader, script, doc_number)
    except (CheckError, OSError, subprocess.SubprocessError) as error:
        print(f"Native reporting check failed. {error}", file=sys.stderr)
        return 1
    print(json.dumps({"dialect": options.dialect, "server_version": version, "export_load": "passed",
                      "reader_join": "passed", "reader_write_denied": "passed", "cleanup": "passed"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
