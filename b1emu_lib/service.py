"""HTTP interface for the local Service Layer profile."""

import json
import re
import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import AF_INET6
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, quote, unquote
from uuid import uuid4

from .profiles import EVENTS, LEGACY, POLL, SQL
from .finance_api import (
    ACTION_PARAMS as FINANCE_ACTIONS, BOUND_ACTIONS as FINANCE_BOUND_ACTIONS, FINANCE_ENTITIES,
    WRITE_ACTIONS as FINANCE_WRITE_ACTIONS, metadata as finance_metadata,
)
from .query import QueryError, _FIELDS, apply_query
from .state import StateError


MAX_BODY_BYTES = 1024 * 1024
ENTITY_KEYS = {
    "BusinessPartners": "CardCode",
    "Warehouses": "WarehouseCode",
    "Items": "ItemCode",
    "BinLocations": "AbsEntry",
    "BatchNumberDetails": "DocEntry",
    "SerialNumberDetails": "DocEntry",
    "JournalEntries": "JdtNum",
    "MaterialRevaluation": "DocEntry",
    "UnitOfMeasurements": "AbsEntry",
    "UnitOfMeasurementGroups": "AbsEntry",
    "PurchaseOrders": "DocEntry",
    "PurchaseDeliveryNotes": "DocEntry",
    "InventoryGenEntries": "DocEntry",
    "InventoryGenExits": "DocEntry",
    "StockTransfers": "DocEntry",
    "PurchaseReturns": "DocEntry",
    "InventoryCountings": "DocumentEntry",
    "InventoryPostings": "DocumentEntry",
    "Orders": "DocEntry",
    "DeliveryNotes": "DocEntry",
    "Invoices": "DocEntry",
    "Returns": "DocEntry",
    "ReturnRequest": "DocEntry",
    "CreditNotes": "DocEntry",
    "PurchaseInvoices": "DocEntry",
    "PurchaseCreditNotes": "DocEntry",
    "ProductionOrders": "AbsoluteEntry",
    "ProductTrees": "TreeCode",
    **{name: fields[0] for name, fields in FINANCE_ENTITIES.items()},
}
PATCHABLE_ENTITIES = {"PurchaseOrders", "PurchaseDeliveryNotes", "ProductionOrders", "ProductTrees", "Items", "Warehouses"}
PATCHABLE_ENTITIES.update(("Currencies", "VatGroups", "PostingPeriods", "LandedCostsCodes"))
BOUND_ACTIONS = {
    "ReturnRequest": {"Close", "Cancel", "Reopen"},
    "Returns": {"Cancel"},
    "CreditNotes": {"Cancel"},
    "PurchaseOrders": {"Close", "Cancel"},
    "PurchaseDeliveryNotes": {"Cancel"},
    "InventoryCountings": {"Close"},
    **FINANCE_BOUND_ACTIONS,
}

METADATA = b"""<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
  <edmx:DataServices>
    <Schema Namespace="SAPB1" xmlns="http://docs.oasis-open.org/odata/ns/edm">
      <EnumType Name="BoCardTypes">
        <Member Name="cCustomer" Value="0"/>
        <Member Name="cSupplier" Value="1"/>
      </EnumType>
      <EnumType Name="BoStatus">
        <Member Name="bost_Open" Value="0"/>
        <Member Name="bost_Close" Value="1"/>
      </EnumType>
      <EnumType Name="BoYesNoEnum">
        <Member Name="tNO" Value="0"/>
        <Member Name="tYES" Value="1"/>
      </EnumType>
      <EnumType Name="TransTypesEnum">
        <Member Name="ttARInvoice" Value="13"/>
        <Member Name="ttDelivery" Value="15"/>
        <Member Name="ttAPInvoice" Value="18"/>
        <Member Name="ttAPCreditNote" Value="19"/>
        <Member Name="ttPurchaseDeliveryNote" Value="20"/>
        <Member Name="ttPurchaseReturn" Value="21"/>
        <Member Name="ttGeneralReceiptToStock" Value="59"/>
        <Member Name="ttGeneralReleaseFromStock" Value="60"/>
        <Member Name="ttTransferBetweenWarehouses" Value="67"/>
        <Member Name="ttInventoryPosting" Value="10000071"/>
        <Member Name="ttInventoryValuation" Value="162"/>
      </EnumType>
      <EnumType Name="BoInventorySystem">
        <Member Name="bis_MovingAverage" Value="0"/>
        <Member Name="bis_Standard" Value="1"/>
        <Member Name="bis_FIFO" Value="2"/>
        <Member Name="bis_SNB" Value="3"/>
      </EnumType>
      <EnumType Name="BinActionTypeEnum">
        <Member Name="batToWarehouse" Value="1"/>
        <Member Name="batFromWarehouse" Value="2"/>
      </EnumType>
      <EnumType Name="CancelStatusEnum">
        <Member Name="csYes" Value="0"/>
        <Member Name="csNo" Value="1"/>
        <Member Name="csCancellation" Value="2"/>
      </EnumType>
      <EnumType Name="CountingDocumentStatusEnum">
        <Member Name="cdsOpen" Value="0"/>
        <Member Name="cdsClosed" Value="1"/>
      </EnumType>
      <EnumType Name="CountingLineStatusEnum">
        <Member Name="clsOpen" Value="0"/>
        <Member Name="clsClosed" Value="1"/>
      </EnumType>
      <EnumType Name="BoProductionOrderTypeEnum">
        <Member Name="bopotStandard" Value="0"/>
        <Member Name="bopotSpecial" Value="1"/>
        <Member Name="bopotDisassembly" Value="2"/>
      </EnumType>
      <EnumType Name="BoTransactionTypeEnum">
        <Member Name="botrntComplete" Value="0"/>
        <Member Name="botrntReject" Value="1"/>
      </EnumType>
      <EnumType Name="BoProcurementMethod">
        <Member Name="bom_Buy" Value="0"/>
        <Member Name="bom_Make" Value="1"/>
      </EnumType>
      <EnumType Name="BoItemTreeTypes">
        <Member Name="iProductionTree" Value="3"/>
      </EnumType>
      <EnumType Name="BoProductionOrderStatusEnum">
        <Member Name="boposPlanned" Value="0"/>
        <Member Name="boposReleased" Value="1"/>
        <Member Name="boposClosed" Value="2"/>
      </EnumType>
      <EnumType Name="BoIssueMethod">
        <Member Name="im_Backflush" Value="0"/>
        <Member Name="im_Manual" Value="1"/>
      </EnumType>
      <ComplexType Name="ProductTreeLine">
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="Warehouse" Type="Edm.String"/>
        <Property Name="IssueMethod" Type="SAPB1.BoIssueMethod" Nullable="false"/>
        <Property Name="InventoryUOM" Type="Edm.String"/>
        <Property Name="AdditionalQuantity" Type="Edm.Double"/>
      </ComplexType>
      <EntityType Name="ProductTree">
        <Key><PropertyRef Name="TreeCode"/></Key>
        <Property Name="TreeCode" Type="Edm.String" Nullable="false"/>
        <Property Name="TreeType" Type="SAPB1.BoItemTreeTypes" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="ProductTreeLines" Type="Collection(SAPB1.ProductTreeLine)" Nullable="false"/>
      </EntityType>
      <EntityType Name="BusinessPartner">
        <Key><PropertyRef Name="CardCode"/></Key>
        <Property Name="CardCode" Type="Edm.String" Nullable="false"/>
        <Property Name="CardName" Type="Edm.String" Nullable="false"/>
        <Property Name="CardType" Type="SAPB1.BoCardTypes" Nullable="false"/>
      </EntityType>
      <EntityType Name="Warehouse">
        <Key><PropertyRef Name="WarehouseCode"/></Key>
        <Property Name="WarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="WarehouseName" Type="Edm.String" Nullable="false"/>
        <Property Name="EnableBinLocations" Type="SAPB1.BoYesNoEnum" Nullable="false"/>
        <Property Name="DefaultBin" Type="Edm.Int32"/>
        <Property Name="DefaultBinEnforced" Type="SAPB1.BoYesNoEnum" Nullable="false"/>
        <Property Name="StockAccount" Type="Edm.String"/>
      </EntityType>
      <EntityType Name="BinLocation">
        <Key><PropertyRef Name="AbsEntry"/></Key>
        <Property Name="AbsEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BinCode" Type="Edm.String" Nullable="false"/>
        <Property Name="Warehouse" Type="Edm.String" Nullable="false"/>
      </EntityType>
      <EntityType Name="StockNumberDetail" Abstract="true">
        <Key><PropertyRef Name="DocEntry"/></Key>
        <Property Name="DocEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="ItemDescription" Type="Edm.String" Nullable="false"/>
        <Property Name="SystemNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ManufacturingDate" Type="Edm.Date"/>
        <Property Name="ExpirationDate" Type="Edm.Date"/>
      </EntityType>
      <EntityType Name="BatchNumberDetail" BaseType="SAPB1.StockNumberDetail">
        <Property Name="Batch" Type="Edm.String" Nullable="false"/>
      </EntityType>
      <EntityType Name="SerialNumberDetail" BaseType="SAPB1.StockNumberDetail">
        <Property Name="SerialNumber" Type="Edm.String" Nullable="false"/>
      </EntityType>
      <ComplexType Name="ItemWarehouseInfo">
        <Property Name="WarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="InStock" Type="Edm.Double" Nullable="false"/>
        <Property Name="Committed" Type="Edm.Double"/>
        <Property Name="Ordered" Type="Edm.Double"/>
        <Property Name="StandardAveragePrice" Type="Edm.Double"/>
      </ComplexType>
      <EntityType Name="UnitOfMeasurement">
        <Key><PropertyRef Name="AbsEntry"/></Key>
        <Property Name="AbsEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Code" Type="Edm.String" Nullable="false"/>
        <Property Name="Name" Type="Edm.String" Nullable="false"/>
        <Property Name="InternationalSymbol" Type="Edm.String"/>
      </EntityType>
      <ComplexType Name="UoMGroupDefinition">
        <Property Name="AlternateUoM" Type="Edm.Int32" Nullable="false"/>
        <Property Name="AlternateQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="BaseQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="UdfFactor" Type="Edm.Int32" Nullable="false"/>
        <Property Name="WeightFactor" Type="Edm.Int32" Nullable="false"/>
      </ComplexType>
      <EntityType Name="UnitOfMeasurementGroup">
        <Key><PropertyRef Name="AbsEntry"/></Key>
        <Property Name="AbsEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Code" Type="Edm.String" Nullable="false"/>
        <Property Name="Name" Type="Edm.String" Nullable="false"/>
        <Property Name="BaseUoM" Type="Edm.Int32" Nullable="false"/>
        <Property Name="UoMGroupDefinitionCollection" Type="Collection(SAPB1.UoMGroupDefinition)" Nullable="false"/>
      </EntityType>
      <EntityType Name="Item">
        <Key><PropertyRef Name="ItemCode"/></Key>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="ItemName" Type="Edm.String" Nullable="false"/>
        <Property Name="ProcurementMethod" Type="SAPB1.BoProcurementMethod"/>
        <Property Name="LeadTime" Type="Edm.Int32"/>
        <Property Name="MinOrderQuantity" Type="Edm.Double"/>
        <Property Name="OrderMultiple" Type="Edm.Double"/>
        <Property Name="CostAccountingMethod" Type="SAPB1.BoInventorySystem"/>
        <Property Name="AvgStdPrice" Type="Edm.Double"/>
        <Property Name="ManageBatchNumbers" Type="SAPB1.BoYesNoEnum" Nullable="false"/>
        <Property Name="ManageSerialNumbers" Type="SAPB1.BoYesNoEnum" Nullable="false"/>
        <Property Name="UoMGroupEntry" Type="Edm.Int32"/>
        <Property Name="InventoryUoMEntry" Type="Edm.Int32"/>
        <Property Name="DefaultPurchasingUoMEntry" Type="Edm.Int32"/>
        <Property Name="DefaultSalesUoMEntry" Type="Edm.Int32"/>
        <Property Name="ItemWarehouseInfoCollection" Type="Collection(SAPB1.ItemWarehouseInfo)" Nullable="false"/>
      </EntityType>
      <ComplexType Name="BatchNumber">
        <Property Name="BatchNumber" Type="Edm.String" Nullable="false"/>
        <Property Name="SystemSerialNumber" Type="Edm.Int32"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="BaseLineNumber" Type="Edm.Int32"/>
        <Property Name="ManufacturingDate" Type="Edm.Date"/>
        <Property Name="ExpiryDate" Type="Edm.Date"/>
      </ComplexType>
      <ComplexType Name="SerialNumber">
        <Property Name="InternalSerialNumber" Type="Edm.String"/>
        <Property Name="SystemSerialNumber" Type="Edm.Int32"/>
        <Property Name="Quantity" Type="Edm.Double"/>
        <Property Name="BaseLineNumber" Type="Edm.Int32"/>
        <Property Name="ManufacturingDate" Type="Edm.Date"/>
        <Property Name="ExpiryDate" Type="Edm.Date"/>
      </ComplexType>
      <ComplexType Name="DocumentLinesBinAllocation">
        <Property Name="BinAbsEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="AllowNegativeQuantity" Type="SAPB1.BoYesNoEnum"/>
        <Property Name="BaseLineNumber" Type="Edm.Int32"/>
        <Property Name="SerialAndBatchNumbersBaseLine" Type="Edm.Int32"/>
      </ComplexType>
      <ComplexType Name="StockTransferLinesBinAllocation" BaseType="SAPB1.DocumentLinesBinAllocation">
        <Property Name="BinActionType" Type="SAPB1.BinActionTypeEnum" Nullable="false"/>
      </ComplexType>
      <ComplexType Name="DocumentLine" OpenType="true">
        <Property Name="BatchNumbers" Type="Collection(SAPB1.BatchNumber)"/>
        <Property Name="SerialNumbers" Type="Collection(SAPB1.SerialNumber)"/>
        <Property Name="DocumentLinesBinAllocations" Type="Collection(SAPB1.DocumentLinesBinAllocation)"/>
        <Property Name="LineNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BaseType" Type="Edm.Int32"/>
        <Property Name="BaseEntry" Type="Edm.Int32"/>
        <Property Name="BaseLine" Type="Edm.Int32"/>
        <Property Name="TransactionType" Type="SAPB1.BoTransactionTypeEnum"/>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="WarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="UnitPrice" Type="Edm.Double"/>
        <Property Name="Price" Type="Edm.Double"/>
        <Property Name="GrossBase" Type="Edm.Int32"/>
        <Property Name="GrossBuyPrice" Type="Edm.Double"/>
        <Property Name="GrossProfitTotalBasePrice" Type="Edm.Double"/>
        <Property Name="GrossProfit" Type="Edm.Double"/>
        <Property Name="RemainingOpenQuantity" Type="Edm.Double"/>
        <Property Name="RemainingOpenInventoryQuantity" Type="Edm.Double"/>
        <Property Name="LineStatus" Type="SAPB1.BoStatus"/>
        <Property Name="WithoutInventoryMovement" Type="SAPB1.BoYesNoEnum"/>
        <Property Name="ReturnCost" Type="Edm.Double"/>
        <Property Name="ReturnAction" Type="Edm.Int32"/>
        <Property Name="ReturnReason" Type="Edm.Int32"/>
        <Property Name="UoMEntry" Type="Edm.Int32"/>
        <Property Name="UoMCode" Type="Edm.String"/>
        <Property Name="UseBaseUnits" Type="SAPB1.BoYesNoEnum"/>
        <Property Name="UnitsOfMeasurment" Type="Edm.Double"/>
        <Property Name="InventoryQuantity" Type="Edm.Double"/>
      </ComplexType>
      <EntityType Name="Document" OpenType="true">
        <Key><PropertyRef Name="DocEntry"/></Key>
        <Property Name="DocEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="CardCode" Type="Edm.String" Nullable="false"/>
        <Property Name="DocDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="Comments" Type="Edm.String"/>
        <Property Name="UpdateDate" Type="Edm.Date"/>
        <Property Name="UpdateTime" Type="Edm.TimeOfDay"/>
        <Property Name="DocumentStatus" Type="SAPB1.BoStatus" Nullable="false"/>
        <Property Name="DocumentLines" Type="Collection(SAPB1.DocumentLine)" Nullable="false"/>
        <Property Name="Cancelled" Type="SAPB1.BoYesNoEnum" Nullable="false"/>
        <Property Name="CancelStatus" Type="SAPB1.CancelStatusEnum" Nullable="false"/>
      </EntityType>
      <EntityType Name="PurchaseOrder" BaseType="SAPB1.Document"/>
      <EntityType Name="PurchaseDeliveryNote" BaseType="SAPB1.Document"/>
      <EntityType Name="StockDocument" Abstract="true">
        <Key><PropertyRef Name="DocEntry"/></Key>
        <Property Name="DocEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="DocumentStatus" Type="SAPB1.BoStatus" Nullable="false"/>
        <Property Name="UpdateDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="UpdateTime" Type="Edm.TimeOfDay" Nullable="false"/>
      </EntityType>
      <EntityType Name="InventoryMovement" BaseType="SAPB1.StockDocument">
        <Property Name="Comments" Type="Edm.String"/>
        <Property Name="DocumentLines" Type="Collection(SAPB1.DocumentLine)" Nullable="false"/>
      </EntityType>
      <EntityType Name="PurchaseReturn" BaseType="SAPB1.InventoryMovement">
        <Property Name="CardCode" Type="Edm.String" Nullable="false"/>
      </EntityType>
      <ComplexType Name="StockTransferLine">
        <Property Name="BatchNumbers" Type="Collection(SAPB1.BatchNumber)"/>
        <Property Name="SerialNumbers" Type="Collection(SAPB1.SerialNumber)"/>
        <Property Name="StockTransferLinesBinAllocations" Type="Collection(SAPB1.StockTransferLinesBinAllocation)"/>
        <Property Name="LineNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="FromWarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="WarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="UoMEntry" Type="Edm.Int32"/>
        <Property Name="UoMCode" Type="Edm.String"/>
        <Property Name="UseBaseUnits" Type="SAPB1.BoYesNoEnum"/>
        <Property Name="UnitsOfMeasurment" Type="Edm.Double"/>
        <Property Name="InventoryQuantity" Type="Edm.Double"/>
      </ComplexType>
      <EntityType Name="StockTransfer" BaseType="SAPB1.StockDocument">
        <Property Name="FromWarehouse" Type="Edm.String" Nullable="false"/>
        <Property Name="ToWarehouse" Type="Edm.String" Nullable="false"/>
        <Property Name="StockTransferLines" Type="Collection(SAPB1.StockTransferLine)" Nullable="false"/>
      </EntityType>
      <ComplexType Name="InventoryCountingLineUoM">
        <Property Name="ChildNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="UoMCode" Type="Edm.String" Nullable="false"/>
        <Property Name="UoMCountedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="CountedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="ItemsPerUnit" Type="Edm.Double" Nullable="false"/>
      </ComplexType>
      <ComplexType Name="InventoryPostingLineUoM">
        <Property Name="ChildNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="UoMCode" Type="Edm.String" Nullable="false"/>
        <Property Name="UoMCountedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="CountedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="ItemsPerUnit" Type="Edm.Double" Nullable="false"/>
      </ComplexType>
      <ComplexType Name="InventoryBatchNumber">
        <Property Name="BatchNumber" Type="Edm.String" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="ManufactureDate" Type="Edm.Date"/>
        <Property Name="ExpiryDate" Type="Edm.Date"/>
      </ComplexType>
      <ComplexType Name="InventorySerialNumber">
        <Property Name="InternalSerialNumber" Type="Edm.String"/>
        <Property Name="SystemSerialNumber" Type="Edm.Int32"/>
        <Property Name="Quantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="ManufactureDate" Type="Edm.Date"/>
        <Property Name="ExpiryDate" Type="Edm.Date"/>
      </ComplexType>
      <ComplexType Name="InventoryCountingLine">
        <Property Name="LineNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="WarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="BinEntry" Type="Edm.Int32"/>
        <Property Name="InventoryCountingBatchNumbers" Type="Collection(SAPB1.InventoryBatchNumber)"/>
        <Property Name="InventoryCountingSerialNumbers" Type="Collection(SAPB1.InventorySerialNumber)"/>
        <Property Name="Counted" Type="SAPB1.BoYesNoEnum" Nullable="false"/>
        <Property Name="CountedQuantity" Type="Edm.Double"/>
        <Property Name="InWarehouseQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="Variance" Type="Edm.Double"/>
        <Property Name="LineStatus" Type="SAPB1.CountingLineStatusEnum" Nullable="false"/>
        <Property Name="UoMCode" Type="Edm.String"/>
        <Property Name="UoMCountedQuantity" Type="Edm.Double"/>
        <Property Name="ItemsPerUnit" Type="Edm.Double"/>
        <Property Name="InventoryCountingLineUoMs" Type="Collection(SAPB1.InventoryCountingLineUoM)"/>
      </ComplexType>
      <EntityType Name="InventoryCounting">
        <Key><PropertyRef Name="DocumentEntry"/></Key>
        <Property Name="DocumentEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocumentNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="CountDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="CountTime" Type="Edm.TimeOfDay" Nullable="false"/>
        <Property Name="DocumentStatus" Type="SAPB1.CountingDocumentStatusEnum" Nullable="false"/>
        <Property Name="InventoryCountingLines" Type="Collection(SAPB1.InventoryCountingLine)" Nullable="false"/>
      </EntityType>
      <ComplexType Name="InventoryPostingLine">
        <Property Name="CountDate" Type="Edm.Date"/>
        <Property Name="CountTime" Type="Edm.TimeOfDay"/>
        <Property Name="LineNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BaseType" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BaseEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BaseLine" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="WarehouseCode" Type="Edm.String" Nullable="false"/>
        <Property Name="BinEntry" Type="Edm.Int32"/>
        <Property Name="InventoryPostingBatchNumbers" Type="Collection(SAPB1.InventoryBatchNumber)"/>
        <Property Name="InventoryPostingSerialNumbers" Type="Collection(SAPB1.InventorySerialNumber)"/>
        <Property Name="CountedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="InWarehouseQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="Variance" Type="Edm.Double" Nullable="false"/>
        <Property Name="Price" Type="Edm.Double"/>
        <Property Name="UoMCode" Type="Edm.String"/>
        <Property Name="UoMCountedQuantity" Type="Edm.Double"/>
        <Property Name="ItemsPerUnit" Type="Edm.Double"/>
        <Property Name="InventoryPostingLineUoMs" Type="Collection(SAPB1.InventoryPostingLineUoM)"/>
      </ComplexType>
      <EntityType Name="InventoryPosting">
        <Key><PropertyRef Name="DocumentEntry"/></Key>
        <Property Name="DocumentEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocumentNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="CountDate" Type="Edm.Date"/>
        <Property Name="CountTime" Type="Edm.TimeOfDay"/>
        <Property Name="PostingDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="InventoryPostingLines" Type="Collection(SAPB1.InventoryPostingLine)" Nullable="false"/>
      </EntityType>
      <ComplexType Name="JournalEntryLine">
        <Property Name="Line_ID" Type="Edm.Int32" Nullable="false"/>
        <Property Name="AccountCode" Type="Edm.String" Nullable="false"/>
        <Property Name="ShortName" Type="Edm.String" Nullable="false"/>
        <Property Name="Debit" Type="Edm.Double" Nullable="false"/>
        <Property Name="Credit" Type="Edm.Double" Nullable="false"/>
      </ComplexType>
      <ComplexType Name="RevaluationFIFOLayer">
        <Property Name="LayerID" Type="Edm.Int32" Nullable="false"/>
        <Property Name="TransactionSequenceNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Price" Type="Edm.Double"/>
        <Property Name="Quantity" Type="Edm.Double"/>
        <Property Name="LineTotal" Type="Edm.Double"/>
        <Property Name="ActualPrice" Type="Edm.Double"/>
        <Property Name="RevalAmountToStock" Type="Edm.Double"/>
      </ComplexType>
      <ComplexType Name="RevaluationSNBLine">
        <Property Name="SnbAbsEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="SystemNumber" Type="Edm.Int32"/>
        <Property Name="Number" Type="Edm.String"/>
        <Property Name="CurrentCost" Type="Edm.Double"/>
        <Property Name="NewCost" Type="Edm.Double"/>
        <Property Name="OpenQuantity" Type="Edm.Double"/>
        <Property Name="DebitCredit" Type="Edm.Double"/>
        <Property Name="RevalAmountToStock" Type="Edm.Double"/>
      </ComplexType>
      <ComplexType Name="MaterialRevaluationLine">
        <Property Name="LineNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemCode" Type="Edm.String" Nullable="false"/>
        <Property Name="WarehouseCode" Type="Edm.String"/>
        <Property Name="ValuationMethod" Type="SAPB1.BoInventorySystem"/>
        <Property Name="Price" Type="Edm.Double"/>
        <Property Name="Quantity" Type="Edm.Double"/>
        <Property Name="DebitCredit" Type="Edm.Double"/>
        <Property Name="ActualPrice" Type="Edm.Double"/>
        <Property Name="OnHand" Type="Edm.Double"/>
        <Property Name="RevalAmountToStock" Type="Edm.Double"/>
        <Property Name="RevaluationIncrementAccount" Type="Edm.String"/>
        <Property Name="RevaluationDecrementAccount" Type="Edm.String"/>
        <Property Name="FIFOLayers" Type="Collection(SAPB1.RevaluationFIFOLayer)"/>
        <Property Name="SNBLinesCollection" Type="Collection(SAPB1.RevaluationSNBLine)"/>
      </ComplexType>
      <EntityType Name="MaterialRevaluation">
        <Key><PropertyRef Name="DocEntry"/></Key>
        <Property Name="DocEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="RevalType" Type="Edm.String" Nullable="false"/>
        <Property Name="Comments" Type="Edm.String"/>
        <Property Name="JournalMemo" Type="Edm.String"/>
        <Property Name="Reference1" Type="Edm.String"/>
        <Property Name="Reference2" Type="Edm.String"/>
        <Property Name="TransNum" Type="Edm.Int32"/>
        <Property Name="MaterialRevaluationLines" Type="Collection(SAPB1.MaterialRevaluationLine)" Nullable="false"/>
      </EntityType>
      <EntityType Name="JournalEntry">
        <Key><PropertyRef Name="JdtNum"/></Key>
        <Property Name="JdtNum" Type="Edm.Int32" Nullable="false"/>
        <Property Name="OriginalJournal" Type="SAPB1.TransTypesEnum" Nullable="false"/>
        <Property Name="Original" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BaseReference" Type="Edm.String" Nullable="false"/>
        <Property Name="ReferenceDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="JournalEntryLines" Type="Collection(SAPB1.JournalEntryLine)" Nullable="false"/>
      </EntityType>
      <ComplexType Name="ProductionOrderLine">
        <Property Name="LineNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemNo" Type="Edm.String" Nullable="false"/>
        <Property Name="Warehouse" Type="Edm.String" Nullable="false"/>
        <Property Name="BaseQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="PlannedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="IssuedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="ProductionOrderIssueType" Type="SAPB1.BoIssueMethod" Nullable="false"/>
        <Property Name="UoMEntry" Type="Edm.Int32"/>
        <Property Name="UoMCode" Type="Edm.String"/>
        <Property Name="AdditionalQuantity" Type="Edm.Double"/>
      </ComplexType>
      <EntityType Name="ProductionOrder">
        <Key><PropertyRef Name="AbsoluteEntry"/></Key>
        <Property Name="AbsoluteEntry" Type="Edm.Int32" Nullable="false"/>
        <Property Name="DocumentNumber" Type="Edm.Int32" Nullable="false"/>
        <Property Name="ItemNo" Type="Edm.String" Nullable="false"/>
        <Property Name="Warehouse" Type="Edm.String" Nullable="false"/>
        <Property Name="PostingDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="StartDate" Type="Edm.Date"/>
        <Property Name="DueDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="ProductionOrderType" Type="SAPB1.BoProductionOrderTypeEnum" Nullable="false"/>
        <Property Name="ProductionOrderStatus" Type="SAPB1.BoProductionOrderStatusEnum" Nullable="false"/>
        <Property Name="ClosingDate" Type="Edm.Date"/>
        <Property Name="TransactionNumber" Type="Edm.Int32"/>
        <Property Name="PlannedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="CompletedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="RejectedQuantity" Type="Edm.Double" Nullable="false"/>
        <Property Name="UoMEntry" Type="Edm.Int32"/>
        <Property Name="InventoryUOM" Type="Edm.String"/>
        <Property Name="UpdateDate" Type="Edm.Date" Nullable="false"/>
        <Property Name="UpdateTime" Type="Edm.TimeOfDay" Nullable="false"/>
        <Property Name="ProductionOrderLines" Type="Collection(SAPB1.ProductionOrderLine)" Nullable="false"/>
      </EntityType>
      <ComplexType Name="LoginResult">
        <Property Name="SessionId" Type="Edm.String" Nullable="false"/>
        <Property Name="Version" Type="Edm.String" Nullable="false"/>
        <Property Name="SessionTimeout" Type="Edm.Int32" Nullable="false"/>
      </ComplexType>
      <Action Name="Login">
        <Parameter Name="CompanyDB" Type="Edm.String" Nullable="false"/>
        <Parameter Name="UserName" Type="Edm.String" Nullable="false"/>
        <Parameter Name="Password" Type="Edm.String" Nullable="false"/>
        <ReturnType Type="SAPB1.LoginResult" Nullable="false"/>
      </Action>
      <Action Name="Logout"/>
      <Action Name="Close" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.PurchaseOrder" Nullable="false"/>
      </Action>
      <Action Name="Close" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.InventoryCounting" Nullable="false"/>
      </Action>
      <Action Name="Cancel" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.PurchaseOrder" Nullable="false"/>
      </Action>
      <Action Name="Cancel" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.PurchaseDeliveryNote" Nullable="false"/>
      </Action>
      <Action Name="Cancel" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.Document" Nullable="false"/>
      </Action>
      <Action Name="Close" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.Document" Nullable="false"/>
      </Action>
      <Action Name="Reopen" IsBound="true">
        <Parameter Name="bindingParameter" Type="SAPB1.Document" Nullable="false"/>
      </Action>
      <EntityContainer Name="ServiceLayer">
        <EntitySet Name="BusinessPartners" EntityType="SAPB1.BusinessPartner"/>
        <EntitySet Name="Warehouses" EntityType="SAPB1.Warehouse"/>
        <EntitySet Name="Items" EntityType="SAPB1.Item"/>
        <EntitySet Name="BinLocations" EntityType="SAPB1.BinLocation"/>
        <EntitySet Name="BatchNumberDetails" EntityType="SAPB1.BatchNumberDetail"/>
        <EntitySet Name="SerialNumberDetails" EntityType="SAPB1.SerialNumberDetail"/>
        <EntitySet Name="JournalEntries" EntityType="SAPB1.JournalEntry"/>
        <EntitySet Name="MaterialRevaluation" EntityType="SAPB1.MaterialRevaluation"/>
        <EntitySet Name="UnitOfMeasurements" EntityType="SAPB1.UnitOfMeasurement"/>
        <EntitySet Name="UnitOfMeasurementGroups" EntityType="SAPB1.UnitOfMeasurementGroup"/>
        <EntitySet Name="PurchaseOrders" EntityType="SAPB1.PurchaseOrder"/>
        <EntitySet Name="PurchaseDeliveryNotes" EntityType="SAPB1.PurchaseDeliveryNote"/>
        <EntitySet Name="InventoryGenEntries" EntityType="SAPB1.InventoryMovement"/>
        <EntitySet Name="InventoryGenExits" EntityType="SAPB1.InventoryMovement"/>
        <EntitySet Name="StockTransfers" EntityType="SAPB1.StockTransfer"/>
        <EntitySet Name="PurchaseReturns" EntityType="SAPB1.PurchaseReturn"/>
        <EntitySet Name="InventoryCountings" EntityType="SAPB1.InventoryCounting"/>
        <EntitySet Name="InventoryPostings" EntityType="SAPB1.InventoryPosting"/>
        <EntitySet Name="Orders" EntityType="SAPB1.Document"/>
        <EntitySet Name="DeliveryNotes" EntityType="SAPB1.Document"/>
        <EntitySet Name="Invoices" EntityType="SAPB1.Document"/>
        <EntitySet Name="Returns" EntityType="SAPB1.Document"/>
        <EntitySet Name="ReturnRequest" EntityType="SAPB1.Document"/>
        <EntitySet Name="CreditNotes" EntityType="SAPB1.Document"/>
        <EntitySet Name="PurchaseInvoices" EntityType="SAPB1.Document"/>
        <EntitySet Name="PurchaseCreditNotes" EntityType="SAPB1.Document"/>
        <EntitySet Name="ProductionOrders" EntityType="SAPB1.ProductionOrder"/>
        <EntitySet Name="ProductTrees" EntityType="SAPB1.ProductTree"/>
        <ActionImport Name="Login" Action="SAPB1.Login"/>
        <ActionImport Name="Logout" Action="SAPB1.Logout"/>
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""
METADATA = finance_metadata(METADATA)


class RequestError(Exception):
    def __init__(self, status, message, *, code=None, headers=()):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = str(status) if code is None else code
        self.headers = headers


def _read_object(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("Duplicate JSON field")
        obj[name] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"Invalid JSON number {value}")


def _parse_key(entity, text):
    if ENTITY_KEYS[entity] in {"DocEntry", "DocumentEntry", "AbsoluteEntry", "AbsEntry", "JdtNum", "ReconNum"}:
        if re.fullmatch(r"[+-]?[0-9]+", text):
            digits = text.lstrip("+-").lstrip("0") or "0"
            if len(digits) <= 10:
                key = int(digits)
                if text.startswith("-"):
                    key = -key
                if -(2**31) <= key < 2**31:
                    return key
        raise RequestError(400, "Document keys must be OData Int32 values")

    if not re.fullmatch(r"'(?:[^']|'')*'", text):
        raise RequestError(400, "String keys must use OData single-quote syntax")
    return text[1:-1].replace("''", "'")


def _entity_location(root, entity, row):
    key = row[ENTITY_KEYS[entity]]
    if isinstance(key, str):
        escaped = quote(key.replace("'", "''"), safe="'")
        key = f"'{escaped}'"
    return f"{root}{entity}({key})"


def _metadata_with_extension(extension):
    return METADATA.replace(
        b"      <EntityContainer",
        extension.METADATA_TYPES.encode("utf-8") + b"      <EntityContainer", 1,
    ).replace(
        b"      </EntityContainer>",
        extension.METADATA_CONTAINER.encode("utf-8") + b"      </EntityContainer>", 1,
    )


@dataclass
class Session:
    company: str
    role: str
    sql_execute: bool
    deadline: float


class ServiceServer(ThreadingHTTPServer):
    def __init__(self, address, store, company, username, password, *,
                 users=None, page_size=20, session_timeout_seconds=1800,
                 profile=POLL, event_options=None, path_prefix=""):
        if type(page_size) is not int or page_size < 0:
            raise ValueError("Page size must be a nonnegative integer")
        if type(session_timeout_seconds) is not int or session_timeout_seconds <= 0:
            raise ValueError("Session timeout must be a positive integer number of seconds")
        if path_prefix and (not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)+", path_prefix)
                            or any(part in (".", "..") for part in path_prefix.split("/"))):
            raise ValueError("Use an absolute path prefix such as /gateway/site without a trailing slash.")
        self.store = store
        self.legacy = profile == LEGACY
        self.product_version = "1000320" if profile == EVENTS else "1000250"
        self.root = path_prefix + ("/b1s/v1/" if self.legacy else "/b1s/v2/")
        self.metadata = METADATA
        self.query = None
        self.extension = None
        self.extra_sets = ()
        self.messenger = None
        if self.legacy:
            from . import legacy

            self.metadata = legacy.metadata(METADATA)
            self.query = legacy.apply_query
        elif profile == SQL:
            from . import sql_queries

            self.extension = sql_queries
            self.extra_sets = ("SQLQueries",)
        elif profile == EVENTS:
            from . import webhooks

            self.extension = webhooks
            self.extra_sets = ("EventSubscriptions", "EventNotifications")
            self.messenger = webhooks.Messenger(store, **(event_options or {}))
        if self.extension is not None:
            self.metadata = _metadata_with_extension(self.extension)

        self.page_size = page_size
        self.session_timeout_seconds = session_timeout_seconds
        self.users = {(company, username): (password.encode("utf-8"), "writer", True)}
        for user in users or ():
            identity = (user["company"], user["username"])
            if identity in self.users:
                raise ValueError("Duplicate company and username combination")
            role = user["role"]
            if role not in ("reader", "writer"):
                raise ValueError("Role must be reader or writer")
            self.users[identity] = (
                user["password"].encode("utf-8"), role,
                role == "writer" or user.get("sql_execute") is True,
            )
        self.sessions = {}
        self.session_lock = Lock()
        if ":" in address[0]:
            self.address_family = AF_INET6
        super().__init__(address, ServiceHandler)

    def serve_forever(self, poll_interval=0.5):
        if self.messenger is None:
            return super().serve_forever(poll_interval)
        self.messenger.start()
        try:
            return super().serve_forever(poll_interval)
        finally:
            self.messenger.close()

    def start_session(self, company, username, password):
        account = self.users.get((company, username))
        try:
            password_matches = account is not None and secrets.compare_digest(
                password.encode("utf-8"), account[0],
            )
        except UnicodeEncodeError:
            password_matches = False
        if not password_matches:
            raise RequestError(401, "Invalid company, user, or password", code="401")

        token = str(uuid4())
        with self.session_lock:
            now = monotonic()
            self.sessions = {
                key: session for key, session in self.sessions.items() if session.deadline > now
            }
            self.sessions[token] = Session(company, account[1], account[2], now + self.session_timeout_seconds)
        return token

    def check_session(self, token, *, logout=False):
        with self.session_lock:
            now = monotonic()
            session = self.sessions.get(token)
            if session is None or now >= session.deadline:
                self.sessions.pop(token, None)
                raise RequestError(401, "Invalid session or session already timeout.", code="301")
            if logout:
                del self.sessions[token]
            else:
                session.deadline = now + self.session_timeout_seconds
            return session


class ServiceHandler(BaseHTTPRequestHandler):
    server_version = "b1emu"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    @property
    def root(self):
        return self.server.root

    @property
    def metadata_url(self):
        return self.root + "$metadata"

    def _context(self, fragment=""):
        name = "odata.metadata" if self.server.legacy else "@odata.context"
        return {name: self.metadata_url + fragment}

    def _send(self, status, body=b"", *, content_type=None, headers=()):
        self.send_response(status)
        if self.server.legacy:
            self.send_header("DataServiceVersion", "3.0")
        else:
            self.send_header("OData-Version", "4.0")
        self.send_header("Cache-Control", "no-store")
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status, obj, *, headers=()):
        body = json.dumps(obj, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, content_type="application/json; charset=utf-8", headers=headers)

    def send_error(self, code, message=None, explain=None):
        # The base handler uses 501 for methods without a do_* implementation.
        if code == 501:
            self._handle()
            return
        self._send_error(code, code, message or HTTPStatus(code).phrase)

    def _send_error(self, status, code, message, *, headers=()):
        if self.server.legacy:
            code = int(code) if str(code).lstrip("-").isdecimal() else int(status)
            message = {"lang": "en-us", "value": message}
        else:
            code = str(code)
        self._send_json(status, {"error": {"code": code, "message": message}}, headers=headers)

    def _json_body(self, *, optional=False):
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "Transfer-Encoding is unsupported")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths and optional:
            return {}
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise RequestError(400, "A valid Content-Length is required")
        length = int(lengths[0])
        if length > MAX_BODY_BYTES:
            raise RequestError(413, "Request body is too large")
        if optional and length == 0:
            return {}
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body")
            obj = json.loads(
                body.decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant,
                object_pairs_hook=_read_object,
            )
        except (ValueError, InvalidOperation, RecursionError):
            raise RequestError(400, "Expected a valid JSON object") from None
        if not isinstance(obj, dict):
            raise RequestError(400, "Expected a JSON object")
        return obj

    def _login(self):
        obj = self._json_body()
        if obj.keys() != {"CompanyDB", "UserName", "Password"} or not all(
            isinstance(value, str) for value in obj.values()
        ):
            raise RequestError(400, "Login requires CompanyDB, UserName, and Password strings")
        token = self.server.start_session(obj["CompanyDB"], obj["UserName"], obj["Password"])
        self._send_json(200, {
            **self._context("#B1Sessions/@Element" if self.server.legacy else "#SAPB1.LoginResult"),
            "SessionId": token,
            "Version": self.server.product_version,
            "SessionTimeout": (self.server.session_timeout_seconds + 59) // 60,
        }, headers=(("Set-Cookie", f"B1SESSION={token}; Path={self.root}; Secure; HttpOnly"),))

    def _session_token(self):
        cookies = SimpleCookie()
        try:
            cookies.load("; ".join(self.headers.get_all("Cookie", [])))
        except CookieError:
            return None
        session = cookies.get("B1SESSION")
        return None if session is None else session.value

    def _require_method(self, *allowed):
        if self.command not in allowed:
            raise RequestError(405, "Method not allowed", headers=(("Allow", ", ".join(allowed)),))

    def _preferred_page_size(self):
        preference = self.headers.get("Prefer", "").strip()
        match = re.fullmatch(r"odata\.maxpagesize\s*=\s*([0-9]+)", preference, re.IGNORECASE)
        if match is not None:
            try:
                return int(match[1])
            except ValueError:
                pass
        return None

    def _dispatch(self):
        path, _, query = self.path.partition("?")
        if not path.startswith(self.root):
            raise RequestError(404, "Unknown Service Layer resource")
        resource = path[len(self.root):]
        segment, action_start, action = resource.partition("/")
        if action_start and (not action or "/" in action):
            raise RequestError(404, "Unknown Service Layer resource")
        try:
            if "#" in path or re.search(r"%(?![0-9a-fA-F]{2})", resource):
                raise ValueError("Invalid URI escaping")
            segment = unquote(segment, errors="strict")
            action = unquote(action, errors="strict").removeprefix("SAPB1.")
        except ValueError:
            raise RequestError(400, "Invalid resource URL") from None

        if action_start and "(" not in segment:
            raise RequestError(404, "Unknown Service Layer resource")
        if segment == "Login":
            self._require_method("POST")
            if query:
                raise RequestError(400, "Query options are unsupported")
            self._login()
            return

        token = self._session_token()
        session = self.server.check_session(token)
        if segment == "b1emu.MaterialRequirements":
            self._require_method("GET")
            options = parse_qs(query, keep_blank_values=True)
            if set(options) != {"ThroughDate"} or len(options["ThroughDate"]) != 1:
                raise RequestError(400, "Supply one ThroughDate in YYYY-MM-DD format.")
            self._send_json(200, self.server.store.material_requirements(session.company, options["ThroughDate"][0]))
            return
        if segment == "b1emu.ResourceCapacity":
            self._require_method("GET")
            options = parse_qs(query, keep_blank_values=True)
            dates = {"FromDate", "ThroughDate"}
            if not dates <= options.keys() or options.keys() - dates - {"Direction"} or any(
                len(values) != 1 for values in options.values()
            ):
                raise RequestError(400, "Supply FromDate and ThroughDate and an optional Direction.")
            direction = options.get("Direction", ["backward"])[0]
            result = self.server.store.resource_capacity_plan(
                session.company, options["FromDate"][0], options["ThroughDate"][0], direction,
            )
            self._send_json(200, result)
            return
        if query and segment in ("Logout", "", "$metadata"):
            raise RequestError(400, "Query options are unsupported")
        if segment == "Logout":
            self._require_method("POST")
            if self._json_body(optional=True):
                raise RequestError(400, "Logout does not accept fields")
            self.server.check_session(token, logout=True)
            self._send(204, headers=(
                ("Set-Cookie", f"B1SESSION=; Path={self.root}; Max-Age=0; Secure; HttpOnly"),
            ))
            return
        if segment == "":
            self._require_method("GET")
            self._send_json(200, {
                **self._context(),
                "value": [
                    {"name": name, "kind": "EntitySet", "url": name}
                    for name in (*ENTITY_KEYS, *self.server.extra_sets)
                ],
            })
            return
        if segment == "$metadata":
            self._require_method("GET")
            self._send(200, self.server.metadata, content_type="application/xml; charset=utf-8")
            return

        if segment in FINANCE_ACTIONS and not action_start:
            self._require_method("POST")
            if query:
                raise RequestError(400, "Query options are unsupported")
            if segment in FINANCE_WRITE_ACTIONS and session.role != "writer":
                raise RequestError(403, "This session cannot write business resources", code="FORBIDDEN")
            result = self.server.store.finance_action(session.company, segment, self._json_body())
            if result is None:
                self._send(204)
            else:
                self._send_json(200, result)
            return

        if self.server.extension is not None:
            extension_path = f"{segment}/{action}" if action_start else segment
            if self.server.extension.dispatch(self, session, extension_path, query):
                return

        entity, key_start, key_text = segment.partition("(")
        if entity not in ENTITY_KEYS:
            raise RequestError(404, "Unknown entity set")

        if self.command in ("POST", "PATCH"):
            if session.role != "writer":
                raise RequestError(403, "This session cannot write business resources", code="FORBIDDEN")
            if query:
                raise RequestError(400, "Query options are unsupported")

        company = session.company
        store = self.server.store
        fragment = f"#{entity}"
        entity_context = fragment + ("/@Element" if self.server.legacy else "/$entity")
        if not key_start:
            self._require_method("GET", "POST")
            if self.command == "GET":
                preferred_size = self._preferred_page_size()
                page_size = self.server.page_size
                headers = ()
                if preferred_size is not None:
                    page_size = preferred_size
                    headers = (("Preference-Applied", f"odata.maxpagesize={preferred_size}"),)
                rows, next_query, count = self._query(company, entity, query, store.list(company, entity), page_size=page_size)
                response = {**self._context(fragment), "value": rows}
                if count is not None:
                    response["odata.count"] = str(count)
                if next_query is not None:
                    name = "odata.nextLink" if self.server.legacy else "@odata.nextLink"
                    response[name] = f"{self.root}{entity}?{next_query}"
                self._send_json(200, response, headers=headers)
                return
            row = store.create(company, entity, self._json_body())
            self._send_json(201, {**self._context(entity_context), **row}, headers=(
                ("Location", _entity_location(self.root, entity, row)),
            ))
            return

        if action_start:
            if action not in BOUND_ACTIONS.get(entity, ()):
                raise RequestError(404, "Unknown bound action")
            self._require_method("POST")
        else:
            allowed = ("GET", "PATCH") if entity in PATCHABLE_ENTITIES else ("GET",)
            self._require_method(*allowed)
        if not key_text.endswith(")"):
            raise RequestError(400, "Invalid entity key syntax")
        key = _parse_key(entity, key_text[:-1])
        if action_start:
            if self._json_body(optional=True):
                raise RequestError(400, f"{action} does not accept fields")
            store.action(company, entity, key, action)
            self._send(204)
            return
        if self.command == "PATCH":
            store.patch(company, entity, key, self._json_body())
            self._send(204)
            return
        row = store.get(company, entity, key)
        row, _, _ = self._query(company, entity, query, row, keyed=True)
        self._send_json(200, {**self._context(entity_context), **row})

    def _query(self, company, entity, query, rows, **options):
        fields = self.server.store.document_extensions(company, entity).get("header", {})
        if fields:
            types = {"quantity": "number", "text": "string", "date": "date"}
            options["fields"] = {**_FIELDS[entity], **{name: types[kind] for name, kind in fields.items()}}
        if self.server.query is not None:
            return self.server.query(entity, query, rows, **options)
        result, next_query = apply_query(entity, query, rows, **options)
        return result, next_query, None

    def _handle(self):
        try:
            self._dispatch()
        except RequestError as exc:
            self._send_error(exc.status, exc.code, exc.message, headers=exc.headers)
        except StateError as exc:
            self._send_error(exc.status, exc.code, exc.message)
        except QueryError as exc:
            self._send_error(400, 400, str(exc))

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_DELETE = _handle


def make_server(host, port, store, *, company, username, password, users=None,
                page_size=20, session_timeout_seconds=1800, profile=POLL, event_options=None,
                path_prefix=""):
    """Create a threaded server whose listening socket can be wrapped for TLS."""
    return ServiceServer(
        (host, port), store, company, username, password,
        users=users, page_size=page_size, session_timeout_seconds=session_timeout_seconds,
        profile=profile, event_options=event_options, path_prefix=path_prefix,
    )
