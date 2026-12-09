"""Company-scoped reporting projections and delivery formats."""

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import zipfile
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .state import _UNITS, _as_number
from . import finance_reporting
from .number_valuation import share
from .valuation import METHODS, OBJECT_TYPES, rounded_ratio


@dataclass(frozen=True)
class Table:
    columns: dict
    key: tuple


_HEADER = {
    "DocEntry": "INT", "DocNum": "INT", "CardCode": "NVARCHAR(15)", "DocDate": "DATE",
    "DocStatus": "NVARCHAR(1)", "CANCELED": "NVARCHAR(1)", "Comments": "NVARCHAR(254)",
    "UpdateDate": "DATE", "UpdateTS": "INT",
}
_LINE = {
    "DocEntry": "INT", "LineNum": "INT", "ItemCode": "NVARCHAR(50)",
    "WhsCode": "NVARCHAR(8)", "Quantity": "DECIMAL(19,6)",
    "BaseType": "INT", "BaseEntry": "INT", "BaseLine": "INT",
}
_DOCUMENTS = {
    "PurchaseOrders": ("OPOR", "POR1"), "PurchaseDeliveryNotes": ("OPDN", "PDN1"),
    "PurchaseReturns": ("ORPD", "RPD1"), "PurchaseInvoices": ("OPCH", "PCH1"),
    "PurchaseCreditNotes": ("ORPC", "RPC1"), "Orders": ("ORDR", "RDR1"),
    "DeliveryNotes": ("ODLN", "DLN1"), "Invoices": ("OINV", "INV1"),
    "InventoryGenEntries": ("OIGN", "IGN1"), "InventoryGenExits": ("OIGE", "IGE1"),
}
TABLES = {
    "OCRD": Table({"CardCode": "NVARCHAR(15)", "CardName": "NVARCHAR(200)", "CardType": "NVARCHAR(1)"}, ("CardCode",)),
    "OWHS": Table({"WhsCode": "NVARCHAR(8)", "WhsName": "NVARCHAR(100)"}, ("WhsCode",)),
    "OITM": Table({"ItemCode": "NVARCHAR(50)", "ItemName": "NVARCHAR(200)"}, ("ItemCode",)),
    "OITW": Table({"ItemCode": "NVARCHAR(50)", "WhsCode": "NVARCHAR(8)", "OnHand": "DECIMAL(19,6)"}, ("ItemCode", "WhsCode")),
}
for header, line in _DOCUMENTS.values():
    TABLES[header] = Table(_HEADER, ("DocEntry",))
    columns = {**_LINE, "OpenQty": "DECIMAL(19,6)"} if line in ("POR1", "RDR1", "DLN1") else _LINE
    TABLES[line] = Table(columns, ("DocEntry", "LineNum"))

_QUANTITY = "DECIMAL(19,6)"
_COUNT_HEADER = {"DocEntry": "INT", "DocNum": "INT", "CountDate": "DATE", "CountTime": "INT"}
_COUNT_LINE = {
    "DocEntry": "INT", "LineNum": "INT", "ItemCode": "NVARCHAR(50)", "WhsCode": "NVARCHAR(8)",
    "InWhsQty": _QUANTITY, "CountQty": _QUANTITY, "Difference": _QUANTITY,
}
TABLES.update({
    "OWTR": Table({**_HEADER, "Filler": "NVARCHAR(8)", "ToWhsCode": "NVARCHAR(8)"}, ("DocEntry",)),
    "WTR1": Table({**_LINE, "FromWhsCod": "NVARCHAR(8)"}, ("DocEntry", "LineNum")),
    "OINC": Table({**_COUNT_HEADER, "Status": "NVARCHAR(1)"}, ("DocEntry",)),
    "INC1": Table({**_COUNT_LINE, "Counted": "NVARCHAR(1)", "LineStatus": "NVARCHAR(1)"}, ("DocEntry", "LineNum")),
    "OIQR": Table({**_COUNT_HEADER, "DocDate": "DATE"}, ("DocEntry",)),
    "IQR1": Table({**_COUNT_LINE, "BaseType": "INT", "BaseEntry": "INT", "BaseLine": "INT"}, ("DocEntry", "LineNum")),
    "OWOR": Table({
        "DocEntry": "INT", "DocNum": "INT", "ItemCode": "NVARCHAR(50)", "Warehouse": "NVARCHAR(8)",
        "DueDate": "DATE", "PostDate": "DATE", "PlannedQty": _QUANTITY, "CmpltQty": _QUANTITY,
        "Type": "NVARCHAR(1)", "Status": "NVARCHAR(1)", "UpdateDate": "DATE", "UpdateTS": "INT",
    }, ("DocEntry",)),
    "WOR1": Table({
        "DocEntry": "INT", "LineNum": "INT", "ItemCode": "NVARCHAR(50)", "wareHouse": "NVARCHAR(8)",
        "BaseQty": _QUANTITY, "PlannedQty": _QUANTITY, "IssuedQty": _QUANTITY, "IssueType": "NVARCHAR(1)",
    }, ("DocEntry", "LineNum")),
})
_V1_SCHEMA = dict(TABLES)
TABLES.update({
    "OITT": Table({"Code": "NVARCHAR(50)", "TreeType": "NVARCHAR(1)", "Qauntity": _QUANTITY}, ("Code",)),
    "ITT1": Table({"Father": "NVARCHAR(50)", "ChildNum": "INT", "Code": "NVARCHAR(50)", "Quantity": _QUANTITY,
                   "Warehouse": "NVARCHAR(8)", "IssueMthd": "NVARCHAR(1)"}, ("Father", "ChildNum")),
})
_V2_SCHEMA = dict(TABLES)
_ITEM_UNITS = {
    "UgpEntry": "UoMGroupEntry", "IUoMEntry": "InventoryUoMEntry",
    "PUoMEntry": "DefaultPurchasingUoMEntry", "SUoMEntry": "DefaultSalesUoMEntry",
}
_MOVEMENT_UNITS = {
    "UomEntry": "INT", "UomCode": "NVARCHAR(20)", "UseBaseUn": "NVARCHAR(1)",
    "NumPerMsr": _QUANTITY, "InvQty": _QUANTITY,
}
for name in ("IGN1", "IGE1", "WTR1"):
    table = TABLES[name]
    TABLES[name] = Table({**table.columns, **_MOVEMENT_UNITS}, table.key)
TABLES["OITM"] = Table({**TABLES["OITM"].columns, **dict.fromkeys(_ITEM_UNITS, "INT")}, ("ItemCode",))
TABLES["RPC1"] = Table({**TABLES["RPC1"].columns, "NoInvtryMv": "NVARCHAR(1)"}, ("DocEntry", "LineNum"))
TABLES.update({
    "OUOM": Table({"UomEntry": "INT", "UomCode": "NVARCHAR(20)", "UomName": "NVARCHAR(100)",
                   "IntSymbol": "NVARCHAR(20)"}, ("UomEntry",)),
    "OUGP": Table({"UgpEntry": "INT", "UgpCode": "NVARCHAR(20)", "UgpName": "NVARCHAR(100)", "BaseUom": "INT"}, ("UgpEntry",)),
    "UGP1": Table({"UgpEntry": "INT", "LineNum": "INT", "UomEntry": "INT", "AltQty": _QUANTITY,
                   "BaseQty": _QUANTITY, "WghtFactor": "INT", "UdfFactor": "INT"}, ("UgpEntry", "LineNum")),
})
_V3_SCHEMA = dict(TABLES)
for _, name in _DOCUMENTS.values():
    if name not in ("IGN1", "IGE1"):
        table = TABLES[name]
        columns = {**table.columns, **_MOVEMENT_UNITS}
        if "OpenQty" in columns:
            columns["OpenInvQty"] = _QUANTITY
        TABLES[name] = Table(columns, table.key)
_V4_SCHEMA = dict(TABLES)
_COUNT_UOM_LINE = Table({"DocEntry": "INT", "LineNum": "INT", "ChildNum": "INT", "UomCode": "NVARCHAR(20)",
                        "UomQty": _QUANTITY, "CountQty": _QUANTITY, "ItmsPerUnt": _QUANTITY},
                        ("DocEntry", "LineNum", "ChildNum"))
TABLES.update({"INC2": _COUNT_UOM_LINE, "IQR2": _COUNT_UOM_LINE})
_COUNT_UNIT_COLUMNS = {"InvUoM": "NVARCHAR(1)", "UomCode": "NVARCHAR(20)", "UomQty": _QUANTITY}
TABLES["INC1"] = Table({**TABLES["INC1"].columns, **_COUNT_UNIT_COLUMNS}, ("DocEntry", "LineNum"))
TABLES["IQR1"] = Table({**TABLES["IQR1"].columns, **_COUNT_UNIT_COLUMNS, "ItmsPerUnt": _QUANTITY,
                        "DocLineNum": "INT", "OnHandBef": _QUANTITY, "Quantity": _QUANTITY}, ("DocEntry", "LineNum"))
_V5_SCHEMA = dict(TABLES)
TABLES["OWOR"] = Table({**TABLES["OWOR"].columns, "UomEntry": "INT", "Uom": "NVARCHAR(100)"}, ("DocEntry",))
TABLES["WOR1"] = Table({**TABLES["WOR1"].columns, "UomEntry": "INT", "UomCode": "NVARCHAR(20)",
                        "AdditQty": _QUANTITY}, ("DocEntry", "LineNum"))
TABLES["ITT1"] = Table({**TABLES["ITT1"].columns, "Uom": "NVARCHAR(100)", "AddQuantit": _QUANTITY}, ("Father", "ChildNum"))
_V6_SCHEMA = dict(TABLES)
TABLES["IQR1"] = Table({**TABLES["IQR1"].columns, "CountDate": "DATE", "CountTime": "INT"}, ("DocEntry", "LineNum"))
_V7_SCHEMA = dict(TABLES)
for name in ("INC1", "IQR1"):
    table = TABLES[name]
    TABLES[name] = Table({**table.columns, "BinEntry": "INT"}, table.key)
TABLES["OWHS"] = Table({**TABLES["OWHS"].columns, "BinActivat": "NVARCHAR(1)", "DftBinAbs": "INT",
                        "DftBinEnfd": "NVARCHAR(1)"}, ("WhsCode",))
TABLES["OITM"] = Table({**TABLES["OITM"].columns, "ManBtchNum": "NVARCHAR(1)", "ManSerNum": "NVARCHAR(1)"}, ("ItemCode",))
_NUMBER = {"ItemCode": "NVARCHAR(50)", "SysNumber": "INT"}
_NUMBER_BALANCE = Table({**_NUMBER, "WhsCode": "NVARCHAR(8)", "MdAbsEntry": "INT", "Quantity": _QUANTITY},
                        ("ItemCode", "SysNumber", "WhsCode"))
_BIN_BALANCE = {"ItemCode": "NVARCHAR(50)", "WhsCode": "NVARCHAR(8)", "BinAbs": "INT", "OnHandQty": _QUANTITY}
_NUMBER_BIN_BALANCE = Table({**_BIN_BALANCE, "SnBMDAbs": "INT"}, ("BinAbs", "SnBMDAbs"))
_NUMBER_MASTER = {"AbsEntry": "INT", **_NUMBER, "MnfDate": "DATE", "ExpDate": "DATE"}
TABLES.update({
    "OBIN": Table({"AbsEntry": "INT", "BinCode": "NVARCHAR(228)", "WhsCode": "NVARCHAR(8)"}, ("AbsEntry",)),
    "OBTN": Table({**_NUMBER_MASTER, "DistNumber": "NVARCHAR(32)"}, ("AbsEntry",)),
    "OSRN": Table({**_NUMBER_MASTER, "DistNumber": "NVARCHAR(36)"}, ("AbsEntry",)),
    "OBTQ": _NUMBER_BALANCE,
    "OSRQ": _NUMBER_BALANCE,
    "OIBQ": Table(_BIN_BALANCE, ("BinAbs", "ItemCode")),
    "OBBQ": _NUMBER_BIN_BALANCE,
    "OSBQ": _NUMBER_BIN_BALANCE,
    "OITL": Table({"LogEntry": "INT", "DocType": "INT", "DocEntry": "INT", "DocLine": "INT", "DocDate": "DATE",
                   "ItemCode": "NVARCHAR(50)", "LocCode": "NVARCHAR(8)", "StockQty": _QUANTITY,
                   "ManagedBy": "INT", "StockEff": "INT"}, ("LogEntry",)),
    "ITL1": Table({"LogEntry": "INT", **_NUMBER, "MdAbsEntry": "INT", "Quantity": _QUANTITY},
                  ("LogEntry", "ItemCode", "SysNumber")),
    "OBTL": Table({"AbsEntry": "INT", "ITLEntry": "INT", "BinAbs": "INT", "SnBMDAbs": "INT",
                   "Quantity": _QUANTITY}, ("AbsEntry",)),
})
_V8_SCHEMA = dict(TABLES)
TABLES["OITW"] = Table({**TABLES["OITW"].columns, "AvgPrice": _QUANTITY}, ("ItemCode", "WhsCode"))
TABLES["OWHS"] = Table({**TABLES["OWHS"].columns, "BalInvntAc": "NVARCHAR(15)"}, ("WhsCode",))
TABLES["IQR1"] = Table({**TABLES["IQR1"].columns, "Price": _QUANTITY}, ("DocEntry", "LineNum"))
for entity, (header, detail) in _DOCUMENTS.items():
    TABLES[detail] = Table({**TABLES[detail].columns, "Price": _QUANTITY, "PriceBefDi": _QUANTITY}, TABLES[detail].key)
    if entity in OBJECT_TYPES:
        TABLES[header] = Table({**TABLES[header].columns, "TransId": "INT"}, TABLES[header].key)
for header in ("OWTR", "OIQR"):
    TABLES[header] = Table({**TABLES[header].columns, "TransId": "INT"}, TABLES[header].key)
TABLES.update({
    "OIVL": Table({"TransSeq": "INT", "TransType": "INT", "CreatedBy": "INT", "BASE_REF": "NVARCHAR(11)",
                   "DocLineNum": "INT", "DocDate": "DATE", "ItemCode": "NVARCHAR(50)", "LocCode": "NVARCHAR(8)",
                   "InQty": _QUANTITY, "OutQty": _QUANTITY, "CostMethod": "NVARCHAR(1)"}, ("TransSeq",)),
    "IVL1": Table({"TransSeq": "INT", "LayerID": "INT", "CalcPrice": _QUANTITY, "TransValue": _QUANTITY,
                   "LayerInQty": _QUANTITY, "LayerOutQ": _QUANTITY}, ("TransSeq", "LayerID")),
    "OJDT": Table({"TransId": "INT", "TransType": "NVARCHAR(20)", "CreatedBy": "INT", "BaseRef": "NVARCHAR(11)",
                   "RefDate": "DATE"}, ("TransId",)),
    "JDT1": Table({"TransId": "INT", "Line_ID": "INT", "Account": "NVARCHAR(15)", "ShortName": "NVARCHAR(15)",
                   "Debit": _QUANTITY, "Credit": _QUANTITY}, ("TransId", "Line_ID")),
})
_V9_SCHEMA = dict(TABLES)
TABLES["OITM"] = Table({**TABLES["OITM"].columns, "EvalSystem": "NVARCHAR(1)", "AvgPrice": _QUANTITY}, ("ItemCode",))
TABLES["OIVQ"] = Table({"AbsEntry": "INT", "TransSeq": "INT", "LayerID": "INT", "ItemCode": "NVARCHAR(50)",
                        "LocCode": "NVARCHAR(8)", "OpenQty": _QUANTITY, "OpenValue": _QUANTITY}, ("AbsEntry",))
_V10_SCHEMA = dict(TABLES)
for name in ("OBTN", "OSRN"):
    table = TABLES[name]
    TABLES[name] = Table({**table.columns, **dict.fromkeys(("CostTotal", "Quantity", "QuantOut", "Balance"), _QUANTITY)}, table.key)
TABLES.update({
    "OMRV": Table({"DocEntry": "INT", "DocNum": "INT", "DocDate": "DATE", "RevalType": "NVARCHAR(1)", "TransId": "INT",
                   "Ref1": "NVARCHAR(11)", "Ref2": "NVARCHAR(11)", "Comments": "NVARCHAR(254)", "JrnlMemo": "NVARCHAR(254)"},
                  ("DocEntry",)),
    "MRV1": Table({"DocEntry": "INT", "LineNum": "INT", "ItemCode": "NVARCHAR(50)", "WhsCode": "NVARCHAR(8)",
                   "EvalSystem": "NVARCHAR(1)", "Quantity": _QUANTITY, "Price": _QUANTITY, "LineTotal": _QUANTITY,
                   "RToStock": _QUANTITY, "RActPrice": _QUANTITY, "ROnHand": _QUANTITY, "RIncmAcct": "NVARCHAR(15)",
                   "RDcrmAcct": "NVARCHAR(15)"}, ("DocEntry", "LineNum")),
    "MRV2": Table({"DocEntry": "INT", "BaseLine": "INT", "LineNum": "INT", "IVLLayerID": "INT", "IVLTransSe": "INT",
                   "Quantity": _QUANTITY, "Price": _QUANTITY, "LineTotal": _QUANTITY, "RToStock": _QUANTITY,
                   "RActPrice": _QUANTITY}, ("DocEntry", "BaseLine", "LineNum")),
    "MRV3": Table({"DocEntry": "INT", "BaseLine": "INT", "LineNum": "INT", "SnbAbsEnt": "INT", "SnbSysNum": "INT",
                   "SNBNum": "NVARCHAR(36)", "CurrCost": _QUANTITY, "NewCost": _QUANTITY, "DebCred": _QUANTITY,
                   "SNBOpenQty": _QUANTITY, "RToStock": _QUANTITY}, ("DocEntry", "BaseLine", "LineNum")),
    "OBVL": Table({"AbsEntry": "INT", "DocEntry": "INT", "DocLineNum": "INT", "DocType": "INT", "ActionType": "INT",
                   "ItemCode": "NVARCHAR(50)", "SysNumber": "INT", "DistNumber": "NVARCHAR(36)", "MdAbsEntry": "INT",
                   "ManagedBy": "INT", "ITLEntry": "INT", "Quantity": _QUANTITY, "CalcPrice": _QUANTITY,
                   "TransValue": _QUANTITY, "PriceDiff": _QUANTITY, "Balance": _QUANTITY}, ("AbsEntry",)),
})
_V11_SCHEMA = dict(TABLES)
for name in ("DLN1", "INV1"):
    table = TABLES[name]
    TABLES[name] = Table({**table.columns, "GrossBuyPr": _QUANTITY, "GPTtlBasPr": _QUANTITY,
                          "GrssProfit": _QUANTITY}, table.key)
_V12_SCHEMA = dict(TABLES)
for name in ("RDR1", "DLN1", "INV1"):
    table = TABLES[name]
    TABLES[name] = Table({**table.columns, "GrossBase": "INT", "GrossBuyPr": _QUANTITY,
                          "GPTtlBasPr": _QUANTITY, "GrssProfit": _QUANTITY}, table.key)
TABLES["OWOR"] = Table({**TABLES["OWOR"].columns, "CloseDate": "DATE", "TransId": "INT"}, ("DocEntry",))
_V13_SCHEMA = dict(TABLES)
_DOCUMENTS.update(Returns=("ORDN", "RDN1"), CreditNotes=("ORIN", "RIN1"))
for header, detail, model in (("ORDN", "RDN1", "DLN1"), ("ORIN", "RIN1", "INV1")):
    TABLES[header] = TABLES["OINV"]
    table = TABLES[model]
    extra = {"RetCost": _QUANTITY}
    if detail == "RIN1":
        extra["NoInvtryMv"] = "NVARCHAR(1)"
    TABLES[detail] = Table({**table.columns, **extra}, table.key)
_V14_SCHEMA = dict(TABLES)
_DOCUMENTS["ReturnRequest"] = ("ORRR", "RRR1")
TABLES["ORRR"] = TABLES["ORDN"]
TABLES["RRR1"] = Table({**TABLES["DLN1"].columns, "NoInvtryMv": "NVARCHAR(1)", "ReturnAct": "INT",
                        "ReturnRsn": "INT"}, ("DocEntry", "LineNum"))
_V15_SCHEMA = dict(TABLES)
TABLES["OWOR"] = Table({**TABLES["OWOR"].columns, "RjctQty": _QUANTITY, "StartDate": "DATE"}, ("DocEntry",))
TABLES["IGN1"] = Table({**TABLES["IGN1"].columns, "TranType": "NVARCHAR(1)"}, ("DocEntry", "LineNum"))
TABLES["OITW"] = Table({**TABLES["OITW"].columns, "IsCommited": _QUANTITY, "OnOrder": _QUANTITY}, ("ItemCode", "WhsCode"))
TABLES["OITM"] = Table({**TABLES["OITM"].columns, "PrcrmntMtd": "NVARCHAR(1)", "LeadTime": "INT",
                       "MinOrdrQty": _QUANTITY, "OrdrMulti": _QUANTITY}, ("ItemCode",))
_V16_SCHEMA = dict(TABLES)
for entity, (header, detail) in _DOCUMENTS.items():
    if entity in ("InventoryGenEntries", "InventoryGenExits"):
        continue
    TABLES[header] = Table({**TABLES[header].columns, **finance_reporting.DOCUMENT_FIELDS}, TABLES[header].key)
    TABLES[detail] = Table({**TABLES[detail].columns, **finance_reporting.LINE_FIELDS}, TABLES[detail].key)
TABLES.update(finance_reporting.extend_schema(Table))
_REPORTING_CONTRACT = "b1emu-reporting-v17"
_CONTRACTS = {"b1emu-reporting-v1": _V1_SCHEMA, "b1emu-reporting-v2": _V2_SCHEMA,
              "b1emu-reporting-v3": _V3_SCHEMA, "b1emu-reporting-v4": _V4_SCHEMA,
              "b1emu-reporting-v5": _V5_SCHEMA, "b1emu-reporting-v6": _V6_SCHEMA,
              "b1emu-reporting-v7": _V7_SCHEMA, "b1emu-reporting-v8": _V8_SCHEMA,
              "b1emu-reporting-v9": _V9_SCHEMA, "b1emu-reporting-v10": _V10_SCHEMA,
              "b1emu-reporting-v11": _V11_SCHEMA, "b1emu-reporting-v12": _V12_SCHEMA,
              "b1emu-reporting-v13": _V13_SCHEMA, "b1emu-reporting-v14": _V14_SCHEMA,
              "b1emu-reporting-v15": _V15_SCHEMA, "b1emu-reporting-v16": _V16_SCHEMA, _REPORTING_CONTRACT: TABLES}
ENTITIES = (
    "BusinessPartners", "Warehouses", "Items", *_DOCUMENTS,
    "StockTransfers", "InventoryCountings", "InventoryPostings", "ProductionOrders", "ProductTrees",
    "UnitOfMeasurements", "UnitOfMeasurementGroups",
    "BatchNumberDetails", "SerialNumberDetails", "BinLocations", "JournalEntries", "MaterialRevaluation",
    *finance_reporting.ENTITIES,
)


def _project_allocations(snapshot, rows):
    rows["OBIN"] = [{"AbsEntry": row["AbsEntry"], "BinCode": row["BinCode"], "WhsCode": row["Warehouse"]}
                    for row in snapshot["BinLocations"]]
    masters = {}
    for table, entity, number_field, warehouse_table, bin_table in (
        ("OBTN", "BatchNumberDetails", "Batch", "OBTQ", "OBBQ"),
        ("OSRN", "SerialNumberDetails", "SerialNumber", "OSRQ", "OSBQ"),
    ):
        rows[table], rows[warehouse_table], rows[bin_table] = [], [], []
        for master in snapshot[entity]:
            entry = master["DocEntry"]
            rows[table].append({"AbsEntry": entry, "ItemCode": master["ItemCode"], "SysNumber": master["SystemNumber"],
                                "DistNumber": master[number_field], "MnfDate": master["ManufacturingDate"],
                                "ExpDate": master["ExpirationDate"],
                                **dict.fromkeys(("CostTotal", "Quantity", "QuantOut", "Balance"))})
            masters[entry] = (master, warehouse_table, bin_table)
    item_bins, number_warehouses = defaultdict(int), defaultdict(int)
    for balance in snapshot["allocated_stock"]:
        item, warehouse, bin_entry, tracking = (balance[field] for field in ("item", "warehouse", "bin", "tracking"))
        quantity = int(balance["quantity"])
        if bin_entry:
            item_bins[item, warehouse, bin_entry] += quantity
        if tracking:
            master, _, bin_table = masters[tracking]
            number_warehouses[tracking, warehouse] += quantity
            if bin_entry:
                rows[bin_table].append({"ItemCode": item, "WhsCode": warehouse, "BinAbs": bin_entry,
                                        "SnBMDAbs": tracking, "OnHandQty": _as_number(quantity)})
    rows["OIBQ"] = [{"ItemCode": item, "WhsCode": warehouse, "BinAbs": bin_entry, "OnHandQty": _as_number(quantity)}
                    for (item, warehouse, bin_entry), quantity in item_bins.items()]
    for (tracking, warehouse), quantity in number_warehouses.items():
        master, warehouse_table, _ = masters[tracking]
        rows[warehouse_table].append({"ItemCode": master["ItemCode"], "WhsCode": warehouse,
                                      "SysNumber": master["SystemNumber"], "MdAbsEntry": tracking,
                                      "Quantity": _as_number(quantity)})

    basis = {row["tracking"]: (int(row["purchased"]), int(row["amount"])) for row in snapshot["number_costs"]}
    number_totals, number_values = defaultdict(int), defaultdict(int)
    for (tracking, _), quantity in number_warehouses.items():
        if tracking in basis:
            purchased, amount = basis[tracking]
            number_totals[tracking] += quantity
            number_values[tracking] += share(amount, quantity, purchased)
    for master in (*rows["OBTN"], *rows["OSRN"]):
        tracking = master["AbsEntry"]
        if tracking in basis:
            purchased, amount = basis[tracking]
            master.update(CostTotal=_amount(amount), Quantity=_amount(purchased),
                          QuantOut=_amount(purchased - number_totals[tracking]), Balance=_amount(number_values[tracking]))

    dates = {(entity, row["DocEntry"]): row.get("DocDate", row.get("PostingDate")) for entity in OBJECT_TYPES
             if entity not in ("InventoryPostings", "ProductionOrders")
             for row in snapshot.get(entity, ())}
    dates.update({("InventoryPostings", row["DocumentEntry"]): row["PostingDate"]
                  for row in snapshot["InventoryPostings"]})
    rows["OITL"], rows["OBTL"] = [], []
    for record in snapshot["allocation_log"]:
        entity, entry = record["entity"], record["document"]
        rows["OITL"].append({"LogEntry": record["entry"], "DocType": OBJECT_TYPES[entity], "DocEntry": entry,
                             "DocLine": record["line_number"], "DocDate": dates[entity, entry], "ItemCode": record["item"],
                             "LocCode": record["warehouse"], "StockQty": _as_number(record["quantity"]), "StockEff": 1,
                             "ManagedBy": {"batch": 10000044, "serial": 10000045, "": 4}[record["kind"]]})
    log_numbers = defaultdict(int)
    for position in snapshot["allocation_log_positions"]:
        tracking, log_entry, quantity = position["tracking"], position["log_entry"], position["quantity"]
        if tracking:
            log_numbers[log_entry, tracking] += quantity
        if position["bin"]:
            rows["OBTL"].append({"AbsEntry": position["entry"], "ITLEntry": log_entry, "BinAbs": position["bin"],
                                 "SnBMDAbs": tracking or -1, "Quantity": _as_number(quantity)})
    rows["ITL1"] = [{"LogEntry": log_entry, "ItemCode": masters[tracking][0]["ItemCode"],
                     "SysNumber": masters[tracking][0]["SystemNumber"], "MdAbsEntry": tracking,
                     "Quantity": _as_number(quantity)} for (log_entry, tracking), quantity in log_numbers.items()]


def _project_valuation(snapshot, rows):
    rows["OIVL"], rows["IVL1"], rows["OJDT"], rows["JDT1"] = [], [], [], []
    layer_movements = defaultdict(list)
    for layer in snapshot["fifo_layer_movements"]:
        layer_movements[layer["sequence"]].append((layer["layer"], layer["quantity"], int(layer["value"])))
    rows["OIVQ"] = [{
        "AbsEntry": layer["entry"], "TransSeq": layer["opened_sequence"], "LayerID": layer["entry"],
        "ItemCode": layer["item"], "LocCode": layer["location"], "OpenQty": _as_number(layer["open_quantity"]),
        "OpenValue": _amount(int(layer["open_value"])),
    } for layer in snapshot["fifo_layers"] if layer["open_quantity"]]
    for record in snapshot["valuation_entries"]:
        sequence, quantity, value = record["entry"], record["quantity"], int(record["value"])
        incoming, outgoing = _as_number(max(quantity, 0)), _as_number(max(-quantity, 0))
        rows["OIVL"].append({"TransSeq": sequence, "TransType": OBJECT_TYPES[record["entity"]],
                             "CreatedBy": record["document"], "BASE_REF": str(record["document"]),
                             "DocLineNum": record["line_number"], "DocDate": record["posting_date"],
                             "ItemCode": record["item"], "LocCode": record["warehouse"],
                             "InQty": incoming, "OutQty": outgoing, "CostMethod": record["method"]})
        fallback = [(record["reval_layer"] or 0, quantity, value)]
        for layer_id, layer_quantity, layer_value in layer_movements.get(sequence, fallback):
            price = (int(record["average_cost"]) if record["method"] in ("S", "B") or not layer_quantity
                     else rounded_ratio(abs(layer_value) * _UNITS, abs(layer_quantity)))
            rows["IVL1"].append({"TransSeq": sequence, "LayerID": layer_id,
                                 "LayerInQty": _as_number(max(layer_quantity, 0)),
                                 "LayerOutQ": _as_number(max(-layer_quantity, 0)),
                                 "CalcPrice": _amount(price), "TransValue": _amount(layer_value)})
    types = {row["entry"]: row["entity"] for row in snapshot["journal_entries"]}
    balances = {(record["entry"], record["account"]): int(record["balance"]) for record in snapshot["journal_lines"]}
    by_document = {}
    for journal in snapshot["JournalEntries"]:
        key, document = journal["JdtNum"], journal["Original"]
        entity = types[key]
        by_document[entity, document] = key
        rows["OJDT"].append({"TransId": key, "TransType": str(OBJECT_TYPES[entity]), "CreatedBy": document,
                             "BaseRef": journal["BaseReference"], "RefDate": journal["ReferenceDate"]})
        for line in journal["JournalEntryLines"]:
            account = line["AccountCode"]
            balance = balances[key, account]
            rows["JDT1"].append({"TransId": key, "Line_ID": line["Line_ID"], "Account": account,
                                 "ShortName": line["ShortName"], "Debit": _amount(max(balance, 0)),
                                 "Credit": _amount(max(-balance, 0))})
    headers = {entity: _DOCUMENTS[entity][0] for entity in _DOCUMENTS if entity in OBJECT_TYPES}
    headers.update(StockTransfers="OWTR", InventoryPostings="OIQR")
    for entity, table in headers.items():
        for record in rows[table]:
            record["TransId"] = by_document.get((entity, record["DocEntry"]))
    _project_revaluations(snapshot, rows)


def _project_revaluations(snapshot, rows):
    rows["OBVL"], rows["OMRV"], rows["MRV1"], rows["MRV2"], rows["MRV3"] = [], [], [], [], []
    masters = {record["AbsEntry"]: (kind, record) for table, kind in (("OBTN", 10000044), ("OSRN", 10000045))
               for record in rows[table]}
    allocation_entries = {(row["entity"], row["document"], row["line_number"], row["warehouse"], row["quantity"] > 0):
                          row["entry"] for row in snapshot["allocation_log"]}
    stocks, offsets = defaultdict(int), defaultdict(int)
    layer_amounts, layer_offsets = defaultdict(int), defaultdict(int)
    number_amounts, number_offsets = defaultdict(int), defaultdict(int)
    for row in snapshot["valuation_entries"]:
        if row["entity"] != "MaterialRevaluation":
            continue
        key = row["document"], row["line_number"]
        value, offset = int(row["value"]), int(row["offset_value"])
        stocks[key] += value
        offsets[key] += offset
        if row["reval_layer"] is not None:
            layer_key = key + (row["reval_layer"],)
            layer_amounts[layer_key] += value
            layer_offsets[layer_key] += offset
        if row["tracking"] is not None:
            number_key = key + (row["tracking"],)
            number_amounts[number_key] += value
            number_offsets[number_key] += offset
    revals = {}
    for document in snapshot["MaterialRevaluation"]:
        entry = document["DocEntry"]
        revals[entry] = document["RevalType"]
        rows["OMRV"].append({**{field: document[field] for field in ("DocEntry", "DocNum", "DocDate", "RevalType")},
                             "TransId": document["TransNum"], "Ref1": document.get("Reference1"),
                             "Ref2": document.get("Reference2"), "Comments": document.get("Comments"),
                             "JrnlMemo": document.get("JournalMemo")})
        for line in document["MaterialRevaluationLines"]:
            number = line["LineNum"]
            key = entry, number
            rows["MRV1"].append({"DocEntry": entry, "LineNum": number, "ItemCode": line["ItemCode"],
                                 "WhsCode": line["WarehouseCode"], "EvalSystem": next(
                                     code for label, code in METHODS.values() if label == line["ValuationMethod"]),
                                 "Quantity": line.get("Quantity"), "Price": line.get("Price"),
                                 "LineTotal": _amount(offsets[key]) if key in offsets else line.get("DebitCredit", 0),
                                 "RToStock": _amount(stocks[key]), "RActPrice": line.get("ActualPrice"),
                                 "ROnHand": line.get("OnHand"), "RIncmAcct": line.get("RevaluationIncrementAccount"),
                                 "RDcrmAcct": line.get("RevaluationDecrementAccount")})
            for index, layer in enumerate(line.get("FIFOLayers", ())):
                layer_key = entry, number, layer["LayerID"]
                rows["MRV2"].append({"DocEntry": entry, "BaseLine": number, "LineNum": index,
                                     "IVLLayerID": layer["LayerID"], "IVLTransSe": layer["TransactionSequenceNum"],
                                     "Quantity": layer["Quantity"], "Price": layer["Price"],
                                     "LineTotal": _amount(layer_offsets[layer_key]),
                                     "RToStock": _amount(layer_amounts[layer_key]), "RActPrice": layer["ActualPrice"]})
            for index, detail in enumerate(line.get("SNBLinesCollection", ())):
                number_key = entry, number, detail["SnbAbsEntry"]
                rows["MRV3"].append({"DocEntry": entry, "BaseLine": number, "LineNum": index,
                                     "SnbAbsEnt": detail["SnbAbsEntry"], "SnbSysNum": detail["SystemNumber"],
                                     "SNBNum": detail["Number"], "CurrCost": detail["CurrentCost"],
                                     "NewCost": detail["NewCost"], "DebCred": _amount(number_offsets[number_key]),
                                     "SNBOpenQty": detail["OpenQuantity"], "RToStock": _amount(number_amounts[number_key])})
    for record in snapshot["valuation_entries"]:
        tracking = record["tracking"]
        if tracking is None:
            continue
        managed_by, master = masters[tracking]
        entity, document = record["entity"], record["document"]
        quantity, value, offset = record["quantity"], int(record["value"]), int(record["offset_value"])
        action = 1 if quantity > 0 else 2 if quantity < 0 else 6
        if entity == "MaterialRevaluation":
            if revals[document] == "P":
                action = 17 if value > 0 else 18
            else:
                action = 7 if (value or offset) > 0 else 8
        itk = (entity, document, record["line_number"], record["warehouse"], quantity > 0)
        rows["OBVL"].append({"AbsEntry": record["entry"], "DocEntry": document, "DocLineNum": record["line_number"],
                             "DocType": OBJECT_TYPES[entity], "ActionType": action, "ManagedBy": managed_by,
                             "ItemCode": record["item"], "SysNumber": master["SysNumber"], "DistNumber": master["DistNumber"],
                             "MdAbsEntry": tracking, "ITLEntry": allocation_entries.get(itk) if quantity else None,
                             "Quantity": _amount(quantity), "CalcPrice": _amount(int(record["average_cost"])),
                             "TransValue": _amount(value), "PriceDiff": _amount(offset - value),
                             "Balance": _amount(int(record["balance"]))})


def _amount(units):
    return Decimal(units).scaleb(-6)


def _header(row):
    cancel = {"csNo": "N", "csYes": "Y", "csCancellation": "C"}
    return {
        "DocEntry": row["DocEntry"], "DocNum": row["DocNum"], "CardCode": row.get("CardCode"),
        "DocDate": row["DocDate"], "DocStatus": "O" if row["DocumentStatus"] == "bost_Open" else "C",
        "CANCELED": cancel[row.get("CancelStatus", "csNo")], "Comments": row.get("Comments"),
        "UpdateDate": row.get("UpdateDate"), "UpdateTS": _clock(row.get("UpdateTime")),
    }


def _line(entry, line, fields):
    result = {
        "DocEntry": entry, "LineNum": line["LineNum"], "ItemCode": line.get("ItemCode"),
        "WhsCode": line.get("WarehouseCode"), "Quantity": line.get("Quantity"),
        "BaseType": line.get("BaseType"), "BaseEntry": line.get("BaseEntry"), "BaseLine": line.get("BaseLine"),
    }
    if "OpenQty" in fields:
        result["OpenQty"] = line.get("RemainingOpenQuantity")
    if "VatGroup" in fields:
        result.update(finance_reporting.line_fields(line))
    if "OpenInvQty" in fields:
        result["OpenInvQty"] = line.get("RemainingOpenInventoryQuantity", line.get("RemainingOpenQuantity"))
    if "TranType" in fields:
        result["TranType"] = {"botrntReject": "R", "botrntComplete": "C"}.get(
            line.get("TransactionType", "botrntComplete") if line.get("BaseType") == 202 else None
        )
    if "InvQty" in fields:
        result.update(UomEntry=line.get("UoMEntry"), UomCode=line.get("UoMCode"),
                      UseBaseUn="N" if line.get("UseBaseUnits") == "tNO" else "Y",
                      NumPerMsr=line.get("UnitsOfMeasurment", 1), InvQty=line.get("InventoryQuantity", line.get("Quantity")))
    if "NoInvtryMv" in fields:
        result["NoInvtryMv"] = "Y" if line["WithoutInventoryMovement"] == "tYES" else "N"
    if "RetCost" in fields:
        result["RetCost"] = line.get("ReturnCost")
    if "ReturnAct" in fields:
        result.update(ReturnAct=line.get("ReturnAction"), ReturnRsn=line.get("ReturnReason"))
    if "PriceBefDi" in fields:
        result["PriceBefDi"] = line.get("UnitPrice")
        result["Price"] = line.get("Price")
    if "GrossBuyPr" in fields:
        result.update(GrossBase=line.get("GrossBase"), GrossBuyPr=line.get("GrossBuyPrice"),
                      GPTtlBasPr=line.get("GrossProfitTotalBasePrice"),
                      GrssProfit=line.get("GrossProfit"))
    return result


def _clock(value):
    return int(value.replace(":", "")) if value else None


def _project_counts(records, rows, *, posting):
    header, detail = ("OIQR", "IQR1") if posting else ("OINC", "INC1")
    collection = "InventoryPostingLines" if posting else "InventoryCountingLines"
    units, unit_collection = ("IQR2", "InventoryPostingLineUoMs") if posting else ("INC2", "InventoryCountingLineUoMs")
    rows[header], rows[detail], rows[units] = [], [], []
    for row in records:
        entry = row["DocumentEntry"]
        document = {
            "DocEntry": entry, "DocNum": row["DocumentNumber"], "CountDate": row["CountDate"],
            "CountTime": _clock(row["CountTime"]),
        }
        if posting:
            document["DocDate"] = row["PostingDate"]
        else:
            document["Status"] = "O" if row["DocumentStatus"] == "cdsOpen" else "C"
        rows[header].append(document)
        for line in row[collection]:
            breakdown = line.get(unit_collection, ())
            result = {
                "DocEntry": entry, "LineNum": line["LineNumber"], "ItemCode": line["ItemCode"],
                "WhsCode": line["WarehouseCode"], "InWhsQty": line["InWarehouseQuantity"],
                "CountQty": line["CountedQuantity"], "Difference": line["Variance"],
                "BinEntry": line.get("BinEntry"),
                "InvUoM": "N" if breakdown else "Y", "UomCode": line.get("UoMCode"), "UomQty": line.get("UoMCountedQuantity"),
            }
            if posting:
                result.update({name: line[name] for name in ("BaseType", "BaseEntry", "BaseLine")})
                result.update(DocLineNum=line["LineNumber"], OnHandBef=line["InWarehouseQuantity"],
                              Quantity=line["Variance"], ItmsPerUnt=line.get("ItemsPerUnit"),
                              CountDate=line.get("CountDate", row["CountDate"]),
                              CountTime=_clock(line.get("CountTime", row["CountTime"])), Price=line.get("Price"))
            else:
                result.update(Counted="Y" if line["Counted"] == "tYES" else "N",
                              LineStatus="O" if line["LineStatus"] == "clsOpen" else "C")
            rows[detail].append(result)
            rows[units].extend({
                "DocEntry": entry, "LineNum": line["LineNumber"], "ChildNum": unit["ChildNumber"],
                "UomCode": unit["UoMCode"], "UomQty": unit["UoMCountedQuantity"],
                "CountQty": unit["CountedQuantity"], "ItmsPerUnt": unit["ItemsPerUnit"],
            } for unit in breakdown)


def _project_production(records, rows):
    status = {"boposPlanned": "P", "boposReleased": "R", "boposClosed": "L"}
    order_types = {"bopotStandard": "S", "bopotSpecial": "P", "bopotDisassembly": "D"}
    rows["OWOR"], rows["WOR1"] = [], []
    for row in records:
        entry = row["AbsoluteEntry"]
        rows["OWOR"].append({
            "DocEntry": entry, "DocNum": row["DocumentNumber"], "ItemCode": row["ItemNo"],
            "Warehouse": row["Warehouse"], "DueDate": row["DueDate"], "PostDate": row["PostingDate"],
            "PlannedQty": row["PlannedQuantity"], "CmpltQty": row["CompletedQuantity"],
            "RjctQty": row["RejectedQuantity"], "Type": order_types[row["ProductionOrderType"]],
            "StartDate": row.get("StartDate"),
            "Status": status[row["ProductionOrderStatus"]],
            "UpdateDate": row["UpdateDate"], "UpdateTS": _clock(row["UpdateTime"]),
            "UomEntry": row.get("UoMEntry"), "Uom": row.get("InventoryUOM"),
            "CloseDate": row.get("ClosingDate"), "TransId": row.get("TransactionNumber"),
        })
        rows["WOR1"].extend({
            "DocEntry": entry, "LineNum": line["LineNumber"], "ItemCode": line["ItemNo"],
            "wareHouse": line["Warehouse"], "BaseQty": line["BaseQuantity"],
            "PlannedQty": line["PlannedQuantity"], "IssuedQty": line["IssuedQuantity"],
            "IssueType": "B" if line["ProductionOrderIssueType"] == "im_Backflush" else "M",
            "UomEntry": line.get("UoMEntry"), "UomCode": line.get("UoMCode"), "AdditQty": line.get("AdditionalQuantity"),
        } for line in row["ProductionOrderLines"])


def project(snapshot):
    costs = {(row["item"], row["location"]): _amount(int(row["last_cost"])) for row in snapshot["inventory_costs"]}
    methods = {name: code for name, code in METHODS.values()}
    rows = {
        "OCRD": [{
            "CardCode": row["CardCode"], "CardName": row["CardName"],
            "CardType": "S" if row["CardType"] == "cSupplier" else "C",
        } for row in snapshot["BusinessPartners"]],
        "OWHS": [{"WhsCode": row["WarehouseCode"], "WhsName": row["WarehouseName"],
                  "BinActivat": "Y" if row["EnableBinLocations"] == "tYES" else "N", "DftBinAbs": row["DefaultBin"],
                  "DftBinEnfd": "Y" if row["DefaultBinEnforced"] == "tYES" else "N",
                  "BalInvntAc": row.get("StockAccount")} for row in snapshot["Warehouses"]],
        "OITM": [{"ItemCode": row["ItemCode"], "ItemName": row["ItemName"],
                  "ManBtchNum": "Y" if row["ManageBatchNumbers"] == "tYES" else "N",
                  "ManSerNum": "Y" if row["ManageSerialNumbers"] == "tYES" else "N",
                  "EvalSystem": methods.get(row.get("CostAccountingMethod")),
                  "AvgPrice": costs.get((row["ItemCode"], ""), row.get("AvgStdPrice")),
                  "PrcrmntMtd": {"bom_Buy": "B", "bom_Make": "M"}.get(row.get("ProcurementMethod")),
                  "LeadTime": row.get("LeadTime"), "MinOrdrQty": row.get("MinOrderQuantity"),
                  "OrdrMulti": row.get("OrderMultiple"),
                  **{column: row.get(field) for column, field in _ITEM_UNITS.items()}} for row in snapshot["Items"]],
        "OITW": [{
            "ItemCode": row["ItemCode"], "WhsCode": balance["WarehouseCode"], "OnHand": balance["InStock"],
            "IsCommited": balance.get("Committed", 0), "OnOrder": balance.get("Ordered", 0),
            "AvgPrice": costs.get((row["ItemCode"], balance["WarehouseCode"]),
                                  costs.get((row["ItemCode"], ""), balance.get("StandardAveragePrice"))),
        } for row in snapshot["Items"] for balance in row["ItemWarehouseInfoCollection"]],
    }
    for entity, (header, detail) in _DOCUMENTS.items():
        records = snapshot[entity]
        rows[header] = [_header(row) for row in records]
        if "DocDueDate" in TABLES[header].columns:
            for native, document in zip(rows[header], records):
                native.update(finance_reporting.header_fields(document))
        rows[detail] = [
            _line(row["DocEntry"], line, TABLES[detail].columns)
            for row in records for line in row["DocumentLines"]
        ]
    transfers = snapshot["StockTransfers"]
    rows["OWTR"] = [{**_header(row), "Filler": row["FromWarehouse"], "ToWhsCode": row["ToWarehouse"]}
                    for row in transfers]
    rows["WTR1"] = [
        {**_line(row["DocEntry"], line, TABLES["WTR1"].columns), "FromWhsCod": line["FromWarehouseCode"]}
        for row in transfers for line in row["StockTransferLines"]
    ]
    _project_counts(snapshot["InventoryCountings"], rows, posting=False)
    _project_counts(snapshot["InventoryPostings"], rows, posting=True)
    _project_production(snapshot["ProductionOrders"], rows)
    trees = snapshot["ProductTrees"]
    rows["OITT"] = [{"Code": tree["TreeCode"], "TreeType": "P", "Qauntity": tree["Quantity"]} for tree in trees]
    rows["ITT1"] = [
        {"Father": tree["TreeCode"], "ChildNum": number, "Code": line["ItemCode"], "Quantity": line["Quantity"],
         "Warehouse": line["Warehouse"], "IssueMthd": "B" if line["IssueMethod"] == "im_Backflush" else "M",
         "Uom": line.get("InventoryUOM"), "AddQuantit": line.get("AdditionalQuantity")}
        for tree in trees for number, line in enumerate(tree["ProductTreeLines"])
    ]
    rows["OUOM"] = [{"UomEntry": unit["AbsEntry"], "UomCode": unit["Code"], "UomName": unit["Name"],
                     "IntSymbol": unit.get("InternationalSymbol")} for unit in snapshot["UnitOfMeasurements"]]
    groups = snapshot["UnitOfMeasurementGroups"]
    rows["OUGP"] = [{"UgpEntry": group["AbsEntry"], "UgpCode": group["Code"], "UgpName": group["Name"],
                     "BaseUom": group["BaseUoM"]} for group in groups]
    rows["UGP1"] = [
        {"UgpEntry": group["AbsEntry"], "LineNum": number, "UomEntry": line["AlternateUoM"],
         "AltQty": line["AlternateQuantity"], "BaseQty": line["BaseQuantity"],
         "WghtFactor": line["WeightFactor"], "UdfFactor": line["UdfFactor"]}
        for group in groups for number, line in enumerate(group["UoMGroupDefinitionCollection"])
    ]
    _project_allocations(snapshot, rows)
    _project_valuation(snapshot, rows)
    finance_reporting.project(snapshot, rows)
    return rows


@contextmanager
def publish(output):
    """Publish a complete file without replacing an existing delivery."""
    with NamedTemporaryFile(prefix=".b1emu-", dir=output.parent) as temporary:
        yield Path(temporary.name)
        os.link(temporary.name, output)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _encode(format, columns, rows):
    if format == "jsonl":
        def json_value(value):
            return f"{value:f}" if isinstance(value, Decimal) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        return "".join("{" + ",".join(f"{json_value(key)}:{json_value(value)}" for key, value in row.items()) + "}\n"
                       for row in rows).encode()
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, columns)
    writer.writeheader()
    for row in rows:
        # Reserve \N for null and escape leading backslashes to keep empty text distinct.
        writer.writerow({
            key: r"\N" if value is None else ("\\" + value if isinstance(value, str) and value.startswith("\\") else value)
            for key, value in row.items()
        })
    return stream.getvalue().encode()


def _typed_csv(columns, data):
    reader = csv.DictReader(io.StringIO(data.decode(), newline=""))
    if reader.fieldnames != list(columns):
        raise ValueError("Baseline CSV columns differ from the reporting schema.")
    for row in reader:
        if set(row) != columns.keys() or any(value is None for value in row.values()):
            raise ValueError("Baseline CSV row has an incorrect field count.")
        converted = {}
        for column, value in row.items():
            kind = columns[column]
            if value == r"\N":
                item = None
            elif kind == "INT":
                if not re.fullmatch(r"-?[0-9]+", value):
                    raise ValueError("Baseline contains an invalid integer.")
                item = int(value)
            elif kind.startswith("DECIMAL"):
                try:
                    item = Decimal(value)
                except InvalidOperation:
                    raise ValueError("Baseline contains an invalid decimal.") from None
                if not item.is_finite():
                    raise ValueError("Baseline contains an invalid decimal.")
            else:
                item = value[1:] if value.startswith("\\\\") else value
            converted[column] = item
        yield converted


def _index(table, rows, schema=TABLES):
    expected = schema[table]
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != expected.columns.keys():
            raise ValueError(f"Invalid {table} baseline row.")
        row = {name: Decimal(str(value)) if isinstance(value, float) and expected.columns[name].startswith("DECIMAL")
               else value for name, value in row.items()}
        key = tuple(row[field] for field in expected.key)
        if key in result or None in key:
            raise ValueError(f"Invalid {table} baseline key.")
        result[key] = row
    return result


def _load_baseline(path, company, source):
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            format = manifest["format"]
            contract = manifest["contract"]
            if ((manifest["mode"], manifest["company"], manifest["source"]) != ("snapshot", company, source)
                    or contract not in _CONTRACTS or format not in ("csv", "jsonl")):
                raise ValueError("Use a full snapshot from the same emulator installation and company.")
            snapshot_id = manifest["id"]
            if not isinstance(snapshot_id, str) or not snapshot_id:
                raise ValueError("Baseline is missing its snapshot identifier.")
            schema = _CONTRACTS[contract]
            if set(manifest["tables"]) != set(schema):
                raise ValueError("Baseline table list does not match its reporting contract.")
            tables = {name: {} for name in TABLES}
            for name, table in schema.items():
                member = f"{name}.{format}"
                data = archive.read(member)
                info = manifest["tables"][name]
                if _digest(data) != info["sha256"]:
                    raise ValueError(f"Baseline checksum did not match for {name}.")
                rows = (
                    (json.loads(line, parse_float=Decimal) for line in data.splitlines()) if format == "jsonl"
                    else _typed_csv(table.columns, data)
                )
                tables[name] = _index(name, rows, schema)
                if len(tables[name]) != info["rows"]:
                    raise ValueError(f"Baseline row count did not match for {name}.")
    except (zipfile.BadZipFile, KeyError, TypeError) as error:
        raise ValueError("Invalid full export bundle.") from error
    return snapshot_id, tables


def _changes(table, current, previous):
    indexed = _index(table, current)
    updates = [{"Operation": "upsert", **value} for key, value in indexed.items() if previous.get(key) != value]
    deletes = [
        {"Operation": "delete", **dict.fromkeys(TABLES[table].columns), **dict(zip(TABLES[table].key, key))}
        for key in previous if key not in indexed
    ]
    return updates + deletes


def export_bundle(output, company, source, rows, format, baseline=None):
    base_id, previous = (None, None) if baseline is None else _load_baseline(baseline, company, source)
    manifest = {
        "contract": _REPORTING_CONTRACT, "id": str(uuid4()), "base_id": base_id,
        "company": company, "source": source,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "mode": "snapshot" if previous is None else "changes", "format": format, "tables": {},
    }
    with publish(output) as pending, zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, table in TABLES.items():
            current = rows[name]
            columns = table.columns
            if previous is not None:
                current = _changes(name, current, previous[name])
                columns = ("Operation", *columns)
            member = f"{name}.{format}"
            content = _encode(format, columns, current)
            archive.writestr(member, content)
            manifest["tables"][name] = {
                "file": member, "key": table.key, "rows": len(current), "sha256": _digest(content),
            }
        archive.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")


def _sql_literal(value, dialect, kind):
    if value is None:
        return "NULL"
    unicode_column = kind.startswith("NVARCHAR")
    if unicode_column:
        length = int(kind.removeprefix("NVARCHAR(").removesuffix(")"))
        # Both UTF-16 (SQL Server) and CESU-8 (HANA) count supplementary characters as two units.
        text_length = len(value.encode("utf-16-le")) // 2
        if text_length > length:
            raise ValueError(f"A value exceeds the reporting column width {kind}.")
    if isinstance(value, str):
        # Avoid SQL client batch handling on lines embedded in a data value.
        prefix = "N" if dialect == "sqlserver" or unicode_column else ""
        if dialect == "hana" and kind == "DATE":
            prefix = "DATE"
        concat = " + " if dialect == "sqlserver" else " || "
        char_function = "NCHAR" if dialect == "sqlserver" else "CHAR"
        controls = ("\n", "\r", "$") if dialect == "sqlserver" else ("\n", "\r")
        parts = re.split(r"([\r\n$])" if dialect == "sqlserver" else r"([\r\n])", value)
        return concat.join(
            f"{char_function}({ord(part)})" if part in controls
            else prefix + "'" + part.replace("'", "''") + "'"
            for part in parts if part
        ) if value else prefix + "''"
    return format(Decimal(str(value)), "f")


def write_database_snapshot(output, rows, dialect):
    quote = (lambda value: f"[{value}]") if dialect == "sqlserver" else (lambda value: f'"{value}"')
    with publish(output) as pending, pending.open("w", encoding="utf-8", newline="\n") as script:
        script.write("-- Load into a fresh disposable company database or schema.\n")
        if dialect == "sqlserver":
            script.write("SET XACT_ABORT ON;\nBEGIN TRANSACTION;\n")
        for name, table in TABLES.items():
            target = "dbo." + quote(name) if dialect == "sqlserver" else quote(name)
            kind = "TABLE" if dialect == "sqlserver" else "COLUMN TABLE"
            key = ", ".join(map(quote, table.key))
            fields = ", ".join(
                f"{quote(column)} {datatype} {'NOT NULL' if column in table.key else 'NULL'}"
                for column, datatype in table.columns.items()
            )
            script.write(f"CREATE {kind} {target} ({fields}, PRIMARY KEY ({key}));\n")
            names = ", ".join(map(quote, table.columns))
            for row in rows[name]:
                values = ", ".join(_sql_literal(row[column], dialect, datatype) for column, datatype in table.columns.items())
                script.write(f"INSERT INTO {target} ({names}) VALUES ({values});\n")
        script.write("COMMIT;\n")


def write_sqlite_snapshot(output, rows):
    with publish(output) as pending:
        with closing(sqlite3.connect(pending)) as connection, connection:
            for name, table in TABLES.items():
                key = ", ".join(f'"{column}"' for column in table.key)
                columns = ", ".join(
                    f'"{column}" {datatype} {"NOT NULL" if column in table.key else "NULL"}'
                    for column, datatype in table.columns.items()
                )
                connection.execute(f'CREATE TABLE "{name}" ({columns}, PRIMARY KEY ({key}))')
                placeholders = ", ".join("?" for column in table.columns)
                connection.executemany(
                    f'INSERT INTO "{name}" VALUES ({placeholders})',
                    (tuple(float(value) if isinstance(value, Decimal) else value
                           for value in (row[column] for column in table.columns)) for row in rows[name]),
                )
