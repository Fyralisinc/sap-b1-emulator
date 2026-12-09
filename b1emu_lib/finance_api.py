"""OData resource and type declarations for the emulator's finance surface."""

PAYMENT_FIELDS = {
    "DocEntry": "integer", "DocNum": "integer", "CardCode": "string", "DocDate": "date", "TaxDate": "date",
    "DocType": "string", "DocCurrency": "string", "DocRate": "number", "DocTotal": "number", "CashAccount": "string",
    "CashSum": "number", "TransferAccount": "string", "TransferSum": "number", "TransferDate": "date",
    "TransferReference": "string", "NoDocSum": "number", "OpenBalance": "number", "PaymentInvoices": "collection",
    "CashSumFC": "number", "TransferSumFC": "number", "DocTotalFC": "number", "NoDocSumFC": "number",
    "Cancelled": "yes_no", "CancellationDate": "date", "CancellationTransNum": "integer", "TransNum": "integer",
    "Remarks": "string",
}
TERM_FIELDS = {
    "DocType": "string", "DocDueDate": "date", "TaxDate": "date", "DocCurrency": "string", "DocRate": "number", "DocTotal": "number",
    "DocTotalFc": "number", "VatSum": "number", "VatSumFc": "number", "PaidToDate": "number", "PaidToDateFC": "number",
    "BalanceDue": "number", "BalanceDueFC": "number",
}
FINANCE_ENTITIES = {
    "IncomingPayments": ("DocEntry", "Payment", PAYMENT_FIELDS),
    "VendorPayments": ("DocEntry", "Payment", PAYMENT_FIELDS),
    "LandedCosts": ("DocEntry", "LandedCost", {
        "DocEntry": "integer", "LandedCostNumber": "integer", "VendorCode": "string", "PostingDate": "date", "DueDate": "date",
        "CustomsAffectsInventory": "yes_no", "ClosedDocument": "yes_no", "Cancelled": "yes_no", "ActualCustoms": "number",
        "TotalFreightCharges": "number", "Total": "number", "Remarks": "string", "JournalRemarks": "string",
        "LandedCost_ItemLines": "collection", "LandedCost_CostLines": "collection", "CancellationOf": "integer",
        "TransactionNumber": "integer",
    }),
    "LandedCostsCodes": ("Code", "LandedCostsCode", {"Code": "string", "Name": "string", "AllocationBy": "string",
                                                    "LandedCostsAllocationAccount": "string"}),
    "Currencies": ("Code", "Currency", {"Code": "string", "Name": "string", "DocumentsCode": "string", "InternationalDescription": "string",
                                        "IsLocalCurrency": "yes_no"}),
    "VatGroups": ("Code", "VatGroup", {"Code": "string", "Name": "string", "Category": "string", "TaxAccount": "string",
                                       "VatGroups_Lines": "collection"}),
    "PostingPeriods": ("Code", "PostingPeriod", {"Code": "string", "Name": "string", "PeriodStatus": "string",
                                                  **{f"{date}Date{side}": "date" for date in ("Posting", "Due", "Tax")
                                                     for side in ("From", "To")}}),
    "InternalReconciliations": ("ReconNum", "InternalReconciliation", {
        "ReconNum": "integer", "ReconDate": "date", "CardOrAccount": "string", "Canceled": "yes_no",
        "CancellationDate": "date", "InternalReconciliationOpenTransRows": "collection", "Total": "number",
    }),
}
COMPLEX_TYPES = {
    "PaymentInvoice": {"LineNum": "integer", "DocEntry": "integer", "InvoiceType": "string", "SumApplied": "number",
                       "AppliedLC": "number", "AppliedFC": "number", "InstallmentId": "integer"},
    "LandedCostItemLine": {"LineNumber": "integer", "BaseEntry": "integer", "BaseLine": "integer", "Number": "string",
                           "BaseDocumentType": "string", "Warehouse": "string", "VendorCode": "string", "Quantity": "number",
                           "Customs": "number", "AllocatedUnitCostsLineTotal": "number", "BaseDocumentPrice": "number",
                           "BaseDocumentValueLineTotal": "number", "WarehousePrice": "number", "LineTotal": "number",
                           "TotalCosts": "number"},
    "LandedCostCostLine": {"LandedCostCode": "string", "AllocationBy": "string", "Amount": "number"},
    "VatGroupLine": {"Effectivefrom": "date", "Rate": "number"},
    "InternalReconciliationOpenTransRow": {"TransId": "integer", "TransRowId": "integer", "ShortName": "string",
                                          "SrcObjTyp": "string", "SrcObjAbs": "integer", "CreditOrDebit": "string",
                                          "Selected": "yes_no", "ReconcileAmount": "number", "CashDiscount": "number"},
    "InternalReconciliationOpenTransParams": {"ReconDate": "date", "CardOrAccount": "string",
                                              "InternalReconciliationBPs": "collection"},
    "InternalReconciliationBP": {"BPCode": "string"},
    "InternalReconciliationParams": {"ReconNum": "integer"},
    "InternalReconciliationOpenTrans": {"ReconDate": "date", "CardOrAccount": "string",
                                        "InternalReconciliationOpenTransRows": "collection"},
}
COLLECTION_TYPES = {"PaymentInvoices": "PaymentInvoice", "LandedCost_ItemLines": "LandedCostItemLine",
                    "LandedCost_CostLines": "LandedCostCostLine", "VatGroups_Lines": "VatGroupLine",
                    "InternalReconciliationOpenTransRows": "InternalReconciliationOpenTransRow",
                    "InternalReconciliationBPs": "InternalReconciliationBP"}
EDM_TYPES = {"integer": "Edm.Int32", "date": "Edm.Date", "number": "Edm.Double", "string": "Edm.String",
             "yes_no": "SAPB1.BoYesNoEnum"}
BOUND_ACTIONS = {"IncomingPayments": {"Cancel", "CancelbyCurrentSystemDate"}, "VendorPayments": {"Cancel", "CancelbyCurrentSystemDate"},
                 "LandedCosts": {"CloseLandedCost", "CancelLandedCost"}}
WRITE_ACTIONS = {"SBOBobService_SetCurrencyRate", "InternalReconciliationsService_Cancel"}
ACTION_PARAMS = {"SBOBobService_SetCurrencyRate": {"Currency": "string", "RateDate": "string", "Rate": "number"},
                 "SBOBobService_GetCurrencyRate": {"Currency": "string", "Date": "string"},
                 "InternalReconciliationsService_GetOpenTransactions": {"InternalReconciliationOpenTransParams": "complex"},
                 "InternalReconciliationsService_Cancel": {"InternalReconciliationParams": "complex"},
                 "b1emu_Aging": {"AsOfDate": "date", "CardType": "string", "CardCode": "string"}}


def _properties(fields, element="Property"):
    for name, kind in fields.items():
        if kind == "collection":
            type_name = f"Collection(SAPB1.{COLLECTION_TYPES[name]})"
        elif kind == "complex":
            type_name = f"SAPB1.{name}"
        else:
            type_name = EDM_TYPES[kind]
        yield f'        <{element} Name="{name}" Type="{type_name}"/>'


def metadata(source):
    types, container = [], []
    for name, fields in COMPLEX_TYPES.items():
        types.extend((f'      <ComplexType Name="{name}">', *_properties(fields), '      </ComplexType>'))
    unbuilt = {kind for _, kind, _ in FINANCE_ENTITIES.values()}
    for entity, (key, kind, fields) in FINANCE_ENTITIES.items():
        if kind in unbuilt:
            types.extend((f'      <EntityType Name="{kind}">', f'        <Key><PropertyRef Name="{key}"/></Key>',
                          *_properties({field: type_name for field, type_name in fields.items() if field != key}),
                          f'        <Property Name="{key}" Type="{EDM_TYPES[fields[key]]}" Nullable="false"/>',
                          '      </EntityType>'))
            for action in sorted(BOUND_ACTIONS.get(entity, ())):
                types.extend((f'      <Action Name="{action}" IsBound="true">',
                              f'        <Parameter Name="bindingParameter" Type="SAPB1.{kind}" Nullable="false"/>',
                              '      </Action>'))
            unbuilt.remove(kind)
        container.append(f'        <EntitySet Name="{entity}" EntityType="SAPB1.{kind}"/>')
    for name, fields in ACTION_PARAMS.items():
        types.extend((f'      <Action Name="{name}">', *_properties(fields, element="Parameter")))
        if name == "SBOBobService_GetCurrencyRate":
            types.append('        <ReturnType Type="Edm.Double"/>')
        if name == "InternalReconciliationsService_GetOpenTransactions":
            types.append('        <ReturnType Type="SAPB1.InternalReconciliationOpenTrans"/>')
        types.append('      </Action>')
        container.append(f'        <ActionImport Name="{name}" Action="SAPB1.{name}"/>')
    source = source.replace(b'      <EntityContainer Name="ServiceLayer">\n',
                            ('\n'.join(types) + '\n      <EntityContainer Name="ServiceLayer">\n'
                             + '\n'.join(container) + '\n').encode(), 1)
    for anchor, fields in (
        (b'      <EntityType Name="Document" OpenType="true">', TERM_FIELDS),
        (b'      <ComplexType Name="DocumentLine" OpenType="true">',
         {"VatGroup": "string", "TaxPercentagePerRow": "number", "TaxTotal": "number", "LineTotal": "number",
          "AccountCode": "string", "ItemDescription": "string"}),
    ):
        tag = b"      </EntityType>" if b"EntityType" in anchor else b"      </ComplexType>"
        position = source.index(tag, source.index(anchor))
        source = source[:position] + ('\n'.join(_properties(fields)) + '\n').encode() + source[position:]
    anchor = b'      </EnumType>'
    position = source.index(anchor, source.index(b'<EnumType Name="TransTypesEnum">'))
    enums = b'''        <Member Name="ttReceipt" Value="24"/>
        <Member Name="ttVendorPayment" Value="46"/>
        <Member Name="ttLandedCosts" Value="69"/>
'''
    return source[:position] + enums + source[position:]
