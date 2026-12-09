"""Native reporting projections for finance event and setup records."""

from .finance import FINANCIAL_DOCUMENTS
from .finance_setup import PERIOD_STATUSES
from .state import _as_number
from .valuation import OBJECT_TYPES

MONEY = "DECIMAL(19,6)"
ALLOCATION_CODES = {"asCashValueBeforeCustoms": "F", "asCashValueAfterCustoms": "C", "asQuantity": "Q", "asEqual": "A"}
LANDING_BASE_TYPES = {"asGoodsReceiptPO": 20, "asPurchaseInvoice": 18}
DOCUMENT_FIELDS = {"DocType": "NVARCHAR(1)", "DocDueDate": "DATE", "TaxDate": "DATE", "DocCur": "NVARCHAR(3)", "DocRate": MONEY,
                   **dict.fromkeys(("DocTotal", "DocTotalFC", "VatSum", "VatSumFC", "PaidToDate", "PaidFC"), MONEY)}
LINE_FIELDS = {"VatGroup": "NVARCHAR(8)", "VatPrcnt": MONEY, "VatSum": MONEY, "LineTotal": MONEY, "AcctCode": "NVARCHAR(15)"}
ENTITIES = ("IncomingPayments", "VendorPayments", "LandedCosts", "LandedCostsCodes", "Currencies", "VatGroups", "PostingPeriods",
            "InternalReconciliations")
PAYMENT_TABLES = {"IncomingPayments": ("ORCT", "RCT2"), "VendorPayments": ("OVPM", "VPM2")}


def extend_schema(table):
    payment = table({"DocEntry": "INT", "DocNum": "INT", "CardCode": "NVARCHAR(15)", "DocDate": "DATE",
                     "TaxDate": "DATE", "DocType": "NVARCHAR(1)", "Canceled": "NVARCHAR(1)", "DocCurr": "NVARCHAR(3)",
                     "CashAcct": "NVARCHAR(15)", "TrsfrAcct": "NVARCHAR(15)", "TrsfrDate": "DATE", "TransId": "INT",
                     **dict.fromkeys(("DocRate", "DocTotal", "DocTotalFC", "CashSum", "CashSumFC", "TrsfrSum", "TrsfrSumFC",
                                      "NoDocSum", "NoDocSumFC"), MONEY)}, ("DocEntry",))
    applied = table({"DocNum": "INT", "InvoiceId": "INT", "DocEntry": "INT", "InvType": "NVARCHAR(20)",
                     "SumApplied": MONEY, "AppliedFC": MONEY}, ("DocNum", "InvoiceId"))
    return {
        "ORCT": payment, "OVPM": payment, "RCT2": applied, "VPM2": applied,
        "OITR": table({"ReconNum": "INT", "ReconDate": "DATE", "ReconType": "NVARCHAR(2)", "IsCard": "NVARCHAR(1)",
                       "Canceled": "NVARCHAR(1)", "Total": MONEY}, ("ReconNum",)),
        "ITR1": table({"ReconNum": "INT", "LineSeq": "INT", "ShortName": "NVARCHAR(15)", "TransId": "INT",
                       "TransRowId": "INT", "SrcObjTyp": "NVARCHAR(20)", "SrcObjAbs": "INT", "ReconSum": MONEY,
                       "IsCredit": "NVARCHAR(1)"}, ("ReconNum", "LineSeq")),
        "OIPF": table({"DocEntry": "INT", "DocNum": "INT", "CardCode": "NVARCHAR(15)", "DocDate": "DATE",
                       "DocDueDate": "DATE", "DocStatus": "NVARCHAR(1)", "Canceled": "NVARCHAR(1)", "JdtNum": "INT",
                       "Descr": "NVARCHAR(250)", "ActCustom": MONEY, "CostSum": MONEY, "DocTotal": MONEY}, ("DocEntry",)),
        "IPF1": table({"DocEntry": "INT", "LineNum": "INT", "BaseType": "INT", "BaseEntry": "INT", "BaseLine": "INT", "OrigLine": "INT",
                       "ItemCode": "NVARCHAR(50)", "WhsCode": "NVARCHAR(8)", "CardCode": "NVARCHAR(15)",
                       **dict.fromkeys(("Quantity", "PriceFOB", "FobValue", "UserCustom", "TtlExpndLC", "PriceAtWH", "LineTotal"), MONEY)},
                      ("DocEntry", "LineNum")),
        "IPF2": table({"DocEntry": "INT", "LineNum": "INT", "AlcCode": "NVARCHAR(2)", "OhType": "NVARCHAR(1)", "CostSum": MONEY},
                      ("DocEntry", "LineNum")),
        "OALC": table({"AlcCode": "NVARCHAR(2)", "AlcName": "NVARCHAR(30)", "OhType": "NVARCHAR(1)",
                       "LaCAllcAcc": "NVARCHAR(15)"}, ("AlcCode",)),
        "OCRN": table({"CurrCode": "NVARCHAR(3)", "CurrName": "NVARCHAR(20)", "DocCurrCod": "NVARCHAR(3)",
                       "ISOCurrCod": "NVARCHAR(3)"}, ("CurrCode",)),
        "ORTT": table({"RateDate": "DATE", "Currency": "NVARCHAR(3)", "Rate": MONEY}, ("RateDate", "Currency")),
        "OVTG": table({"Code": "NVARCHAR(8)", "Name": "NVARCHAR(40)", "Category": "NVARCHAR(1)", "Account": "NVARCHAR(15)"},
                      ("Code",)),
        "VTG1": table({"Code": "NVARCHAR(8)", "EffecDate": "DATE", "Rate": MONEY}, ("Code", "EffecDate")),
        "OFPR": table({"Code": "NVARCHAR(20)", "Name": "NVARCHAR(20)", "PeriodStat": "NVARCHAR(1)",
                       **{f"{side}_{kind}Date": "DATE" for side in ("F", "T") for kind in ("Ref", "Due", "Tax")}}, ("Code",)),
    }


def header_fields(row):
    return {"DocDueDate": row.get("DocDueDate", row["DocDate"]), "TaxDate": row.get("TaxDate", row["DocDate"]),
            "DocType": "S" if row.get("DocType") == "dDocument_Service" else "I",
            "DocCur": row.get("DocCurrency"), "DocRate": row.get("DocRate", 1), "DocTotal": row.get("DocTotal", 0),
            "DocTotalFC": row.get("DocTotalFc", 0), "VatSum": row.get("VatSum", 0), "VatSumFC": row.get("VatSumFc", 0),
            "PaidToDate": row.get("PaidToDate", 0), "PaidFC": row.get("PaidToDateFC", 0) if "DocTotalFc" in row else 0}


def line_fields(line):
    return {"VatGroup": line.get("VatGroup"), "VatPrcnt": line.get("TaxPercentagePerRow"), "VatSum": line.get("TaxTotal"),
            "LineTotal": line.get("LineTotal"), "AcctCode": line.get("AccountCode")}


def project(snapshot, rows):
    payment_types = {label: (OBJECT_TYPES[entity], sign) for entity, (_, sign, label) in FINANCIAL_DOCUMENTS.items()}
    for entity, (header, detail) in PAYMENT_TABLES.items():
        rows[header], rows[detail] = [], []
        for payment in snapshot[entity]:
            rows[header].append({**{field: payment[field] for field in ("DocEntry", "DocNum", "CardCode", "DocDate",
                                                                       "TaxDate", "DocTotal", "NoDocSum", "DocRate")},
                                 "DocType": "C" if entity == "IncomingPayments" else "S", "DocCurr": payment.get("DocCurrency"),
                                 "Canceled": "Y" if payment["Cancelled"] == "tYES" else "N", "TransId": payment["TransNum"],
                                 "CashAcct": payment.get("CashAccount"), "CashSum": payment.get("CashSum", 0),
                                 "TrsfrAcct": payment.get("TransferAccount"), "TrsfrSum": payment.get("TransferSum", 0),
                                 "CashSumFC": payment.get("CashSumFC", 0), "TrsfrSumFC": payment.get("TransferSumFC", 0),
                                 "DocTotalFC": payment.get("DocTotalFC", 0), "NoDocSumFC": payment.get("NoDocSumFC", 0),
                                 "TrsfrDate": payment.get("TransferDate")})
            for application in payment["PaymentInvoices"]:
                code, sign = payment_types[application["InvoiceType"]]
                rows[detail].append({"DocNum": payment["DocEntry"], "InvoiceId": application["LineNum"],
                                     "DocEntry": application["DocEntry"], "InvType": str(code),
                                     "SumApplied": sign * application["AppliedLC"],
                                     "AppliedFC": sign * application.get("AppliedFC", 0)})
    rows["OIPF"], rows["IPF1"], rows["IPF2"] = [], [], []
    for document in snapshot["LandedCosts"]:
        entry = document["DocEntry"]
        rows["OIPF"].append({"DocEntry": entry, "DocNum": document["LandedCostNumber"], "CardCode": document["VendorCode"],
                             "DocDate": document["PostingDate"], "DocDueDate": document["DueDate"], "Descr": document.get("Remarks"),
                             "DocStatus": "C" if document["ClosedDocument"] == "tYES" else "O", "JdtNum": document["TransactionNumber"],
                             "Canceled": "Y" if document["Cancelled"] == "tYES" else "N", "ActCustom": document["ActualCustoms"],
                             "CostSum": document["TotalFreightCharges"], "DocTotal": document["Total"]})
        for line in document["LandedCost_ItemLines"]:
            rows["IPF1"].append({"DocEntry": entry, "LineNum": line["LineNumber"], "BaseType": LANDING_BASE_TYPES[line["BaseDocumentType"]],
                                 "BaseEntry": line["BaseEntry"], "BaseLine": line["BaseLine"], "OrigLine": line["BaseLine"], "ItemCode": line["Number"],
                                 "WhsCode": line["Warehouse"], "CardCode": line["VendorCode"], "Quantity": line["Quantity"],
                                 "PriceFOB": line["BaseDocumentPrice"], "FobValue": line["BaseDocumentValueLineTotal"],
                                 "UserCustom": line["Customs"], "TtlExpndLC": line["AllocatedUnitCostsLineTotal"],
                                 "PriceAtWH": line["WarehousePrice"], "LineTotal": line["LineTotal"]})
        for number, line in enumerate(document["LandedCost_CostLines"]):
            rows["IPF2"].append({"DocEntry": entry, "LineNum": number, "AlcCode": line["LandedCostCode"],
                                 "OhType": ALLOCATION_CODES[line["AllocationBy"]], "CostSum": line["Amount"]})
    rows["OALC"] = [{"AlcCode": row["Code"], "AlcName": row["Name"], "OhType": ALLOCATION_CODES[row["AllocationBy"]],
                     "LaCAllcAcc": row["LandedCostsAllocationAccount"]} for row in snapshot["LandedCostsCodes"]]
    rows["OCRN"] = [{"CurrCode": row["Code"], "CurrName": row["Name"], "DocCurrCod": row.get("DocumentsCode"),
                     "ISOCurrCod": row["Code"]} for row in snapshot["Currencies"]]
    rows["ORTT"] = [{"RateDate": row["rate_date"], "Currency": row["currency"], "Rate": _as_number(row["rate"])}
                    for row in snapshot["finance_rates"]]
    rows["OVTG"] = [{"Code": row["Code"], "Name": row["Name"], "Account": row["TaxAccount"],
                     "Category": {"bovcInputTax": "I", "bovcOutputTax": "O"}.get(row.get("Category"))}
                    for row in snapshot["VatGroups"]]
    rows["VTG1"] = [{"Code": row["Code"], "EffecDate": rate["Effectivefrom"], "Rate": rate["Rate"]}
                    for row in snapshot["VatGroups"] for rate in row["VatGroups_Lines"]]
    rows["OFPR"] = [{"Code": row["Code"], "Name": row["Name"], "PeriodStat": PERIOD_STATUSES[row["PeriodStatus"]],
                     **{f"{side}_{kind}Date": row.get(f"{field}Date{limits}")
                        for side, limits in (("F", "From"), ("T", "To"))
                        for kind, field in (("Ref", "Posting"), ("Due", "Due"), ("Tax", "Tax"))}}
                    for row in snapshot["PostingPeriods"]]
    rows["OITR"], rows["ITR1"] = [], []
    for reconciliation in snapshot["InternalReconciliations"]:
        number = reconciliation["ReconNum"]
        lines = reconciliation["InternalReconciliationOpenTransRows"]
        rows["OITR"].append({"ReconNum": number, "ReconDate": reconciliation["ReconDate"], "ReconType": "0", "IsCard": "C",
                             "Canceled": "Y" if reconciliation["Canceled"] == "tYES" else "N",
                             "Total": reconciliation["Total"]})
        for index, line in enumerate(lines):
            rows["ITR1"].append({"ReconNum": number, "LineSeq": index, "ReconSum": line["ReconcileAmount"],
                                 "IsCredit": "C" if line["CreditOrDebit"] == "codCredit" else "D",
                                 **{field: line[field] for field in ("ShortName", "TransId", "TransRowId", "SrcObjTyp", "SrcObjAbs")}})
