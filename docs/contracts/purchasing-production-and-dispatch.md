# Phase 5 document chains

Phase 5 adds quantity-only purchasing, manual production, and sales dispatch
to the existing profiles. All business state remains company scoped and
empty on initialization. The test suite uses disposable records. This phase
does not represent prices, tax, valuation, journals, balances, or payments.

This subset follows the documented SAP Business One document links and stock
effects. Quantity limits, lifecycle guards, and the choice to use special
manual production orders are profile choices. Shaurya's settings require
authorized reference evidence. [SAP Service Layer API reference](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html)
· [A/P invoice based on GRPO](https://help.sap.com/docs/SAP_BUSINESS_ONE/87e1767ca7584b8f8d60775347637b07/ed643101072341febf439fd102b6bba2.html)
· [A/R invoice based on delivery](https://help.sap.com/docs/SAP_BUSINESS_ONE/87e1767ca7584b8f8d60775347637b07/35a218dd33154c80a2c1185fdaa1d183.html)

## Purchasing and sales

Sales orders, deliveries, A/R invoices, purchase orders, goods receipt POs,
vendor returns, A/P invoices, and A/P credit memos support collection GET/POST, keyed
GET, paging, filters, sorting, and projection. Use numeric `DocEntry` and
`DocNum`, both local sequential values, `CardCode`, `DocDate`,
`DocumentStatus`, `UpdateDate`, `UpdateTime`, and `DocumentLines`.
Writer posts. Reader reads. POST takes `CardCode`, optional `DocDate`,
and a `DocumentLines` collection. Each document accepts multiple lines.

| Set | Accepted line and stock effect |
| --- | --- |
| Orders | ItemCode, WarehouseCode, Quantity. Customer only. No stock movement. |
| DeliveryNotes | Copy an order line with BaseType 17, BaseEntry, and zero-based BaseLine, or provide ItemCode, WarehouseCode, and Quantity. Both reduce stock. Customer only. |
| Invoices | Copy a sales order line with BaseType 17 or a delivery line with BaseType 15, supplying BaseEntry and zero-based BaseLine. Standalone lines supply ItemCode, WarehouseCode, and Quantity. Order-based and standalone lines reduce stock. Delivery-based lines have no additional stock movement. Customer only. |
| PurchaseOrders | ItemCode, WarehouseCode, Quantity. Supplier only. No stock movement. |
| PurchaseDeliveryNotes | Copy a purchase order line with BaseType 22, BaseEntry, and zero-based BaseLine, or enter ItemCode, WarehouseCode, and Quantity directly. Both add stock. Supplier only. |
| PurchaseReturns | Copy a goods receipt PO line with BaseType 20, BaseEntry, and zero-based BaseLine. Reduces stock. Supplier only. |
| PurchaseInvoices | Copy a purchase order line with BaseType 22 or a goods receipt PO line with BaseType 20, supplying BaseEntry and zero-based BaseLine. Standalone lines supply ItemCode, WarehouseCode, and Quantity. Order-based and standalone lines add stock. Receipt-based lines have no additional stock movement. Supplier only. |
| PurchaseCreditNotes | Copy an A/P invoice line with BaseType 18, BaseEntry, and zero-based BaseLine. Omitted WithoutInventoryMovement defaults to tNO and reduces stock in the source warehouse, as does an explicit tNO. Use tYES for a quantity-neutral credit. Supplier only. |

Marketing document headers other than vendor returns expose `Comments`,
`Cancelled`, and `CancelStatus`. Lines have zero-based `LineNum` values in
payload order. Copied lines expose their original base tuple and inherit the
item and warehouse. If omitted, `Quantity` on a copied line uses its
remaining open quantity. A document can copy multiple source documents
for the same business partner. Orders and sales delivery lines expose
`RemainingOpenQuantity` and `LineStatus`. Their headers close when all lines close. Invoice
and credit memo headers use `bost_Open` in this quantity-only slice.
Multiple partial copies are allowed up to the remaining quantity. Reject
wrong partner, missing/foreign base, over-copy, invalid stock, and invalid
credit flags without creating a row. Writes apply every line and all
source updates in one transaction. Direct invoicing consumes the same sales
order line quantity as a delivery and the same purchase order line quantity
as a goods receipt PO. Warehouse reads expose on-hand stock. Sales
reservations and available-to-promise quantities are outside this profile.
[SAP Business One A/R invoice training](https://help.sap.com/doc/download_multimedia_ebooks_businessone90_tb1000_03_05_story_html/9.0/en-US/story_content/external_files/B1_90_TB1000_03_05.pdf#page=16)
· [SAP Business One A/P invoice help](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/44fc2867270541aae10000000a114a6b.html)

A/P credits in this profile require an invoice base. Both credit modes
consume the same remaining invoice-line quantity. Stock-moving credits
require sufficient on-hand stock in each item's source warehouse. Credit
posting leaves the linked receipt and order quantities as posted. Prices,
taxes, inventory valuation, journal entries, balances, and payments are
outside this quantity-only flow.
[SAP SDK WithoutInventoryMovement](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKhelp/SAPbobsCOM~Document_Lines~WithoutInventoryMovement.html)
· [SAP SDK A/P credit memo rows and defaults](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-us/sdkhelp/rpc1.html)

Linked A/P invoicing consumes the same GRPO line budget as goods returns.
A later goods return can use the remaining unreturned and uninvoiced amount.
A receipt with a linked invoice or return cannot be cancelled in this profile.
Receipt headers close when invoices and returns exhaust all their line quantities.
The receipt modification timestamp updates when its lines are copied.
[SAP purchasing process](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/450a572b37ca1f2ce10000000a1553f6.html)
BusinessPartners also accepts `cCustomer`. Existing partners migrate as
suppliers. The existing `BusinessPartners.Created` webhook covers both types.

### Sales and purchasing units of measure

Standalone lines use the item’s sales or purchasing unit according to the
document type. To select another unit in the group, pass `UoMEntry` or
`UoMCode`. `UseBaseUnits: tYES` uses the item’s inventory unit. The line
retains the entered `Quantity` and records the converted `InventoryQuantity`.
Orders and sales delivery lines expose remaining quantities in both units.

Copied lines inherit the source unit and conversion. `Quantity` on a copy
uses the source unit, including when the item's defaults have since changed.
Any supplied unit selectors must match the stored source. The emulator
allocates inventory quantity against the source's remaining document and
inventory balances. With six-place rounding, this keeps splits and receipt
reversals reconcilable to the original stock quantity. Legacy documents
keep their original quantity basis.

Orders with explicit or default alternate units can be copied directly to
invoices or through goods receipts and deliveries. The same quantities flow
through vendor returns and linked A/P credits. Inventory conversion applies
when a line moves stock, including when reversing a receipt.
[SAP Business One sales and purchasing units](https://help.sap.com/doc/download_multimedia_ebooks_businessone90_tb1000_04_03_story_html/9.0/en-US/story_content/external_files/B1_90_TB1000_04_03.pdf#page=10)

## Production

`ProductTrees` stores production bills of materials (`iProductionTree`),
keyed by the parent item's `TreeCode`. `Quantity` defaults to one unit of
output. Components supply `ItemCode` and `Quantity`, with optional `Warehouse`
and `IssueMethod`. An omitted method uses `im_Manual`. Reject direct and
indirect BOM cycles. Keyed PATCH updates the BOM's parent `Quantity`.

`ProductionOrders` uses the numeric key `AbsoluteEntry`. Header POST
requires `ItemNo`, `Warehouse`, `DueDate`, and `PlannedQuantity`.
`PostingDate` defaults to the current UTC date. Optional `StartDate` sets
the scheduled start and must be on or before `DueDate`. The default order type
`bopotStandard` copies the item's direct BOM components and uses the order
warehouse when a component warehouse is absent. It snapshots the input
ratios, so later BOM edits affect future orders. `bopotSpecial` requires an
explicit `ProductionOrderLines` collection. Each line supplies `ItemNo`,
`Warehouse`, `BaseQuantity`, and `ProductionOrderIssueType`. Supported
methods are `im_Manual` and `im_Backflush`.

Production quantities use each item's inventory unit, including when a sales
or purchasing default uses a different package size. The production order
captures the product's `InventoryUOM` and `UoMEntry`. Components capture
`UoMCode` and `UoMEntry`, and BOM components expose `InventoryUOM`. These
units are derived from item master data. Linked issues and receipts use the
captured inventory unit and validate any supplied unit identifiers against it.
Legacy orders retain their original quantity basis.
[SAP production-order unit](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~ProductionOrders~UoMEntry.html)
· [SAP component unit](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~ProductionOrders_Lines~UoMEntry.html)
Read adds `ProductionOrderStatus` (`boposPlanned`, `boposReleased`,
`boposClosed`), `CompletedQuantity`, `RejectedQuantity`, update date/time, and zero-based
`LineNumber`, planned and `IssuedQuantity` on each component. Support
keyed PATCH with only `ProductionOrderStatus` to release a planned order
or close a released order, using the enum name (also `R` for release).
The planned order and the status transitions do not change stock.

The existing `InventoryGenExits` and `InventoryGenEntries` accept lines
based on a released production order (BaseType 202, BaseEntry AbsoluteEntry,
Quantity). Issues require zero-based BaseLine for a component. Output
receipts permit omitted BaseLine or -1, selecting the order's output.
Derive item and warehouse from the base. If provided, ItemCode and
WarehouseCode must match. Both linked movement kinds expose BaseType,
BaseEntry, and BaseLine (null when omitted on output receipts). A single
movement document uses standalone lines or production-linked lines.
Update issued/completed counters and warehouse balances in the movement
transaction. Reject unreleased or closed orders, excess beyond declared
issue/output quantities, or insufficient stock without partial updates.
`AdditionalQuantity` on a BOM component or special-order component adds a
fixed inventory-unit quantity to the planned component total. Standard orders
copy this quantity from the BOM. A manual issue can draw against the resulting
planned total. Backflush consumes the fixed amount on the first successful
output receipt and the proportional amount on each receipt. It creates a
separate linked issue with the receipt key in its comment.
The emulator rounds cumulative demand half up to six decimal places so split
receipts reconcile to the planned component quantity. A stock shortage rolls
back the output receipt and all component issues. Manual components can be
issued separately. Automatic issues from bin warehouses consume from the
default bin first, then other stocked bins in bin-entry order. Automatic
receipts into a bin warehouse use its default bin.
[SAP production stages and manual consumption](https://help.sap.com/docs/SAP_BUSINESS_ONE/3c3b1c0fbaa44074936934be48b06b68/c0161f7f09554d47b356c60bbf24f944.html)
· [SAP SDK component fields](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~ProductionOrders_Lines_members.html)
· [SAP backflush behavior](https://help.sap.com/docs/SAP_BUSINESS_ONE/f19b844f41b74a8c8ca26f4d501e032b/de104430cf4d44fa9b687855a4619475.html)

Set `TransactionType` to `botrntReject` on a parent receipt to report
rejected output. The default is `botrntComplete`. Both receipts increase
stock and trigger proportional backflush. Their quantities share the order's
open planned balance. In the reporting projection, `OWOR.RjctQty` records
rejected parent output and `IGN1.TranType` carries `C` or `R`.
[SAP production order quantities and valuation](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/44f292ebdf7365fbe10000000a1553f7.html?locale=enUS)
· [SAP SDK transaction type](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~Document_Lines~TransactionType.html)

A negative component `Quantity` on a BOM or negative `BaseQuantity` on a
special order defines a by-product. Its fixed additional quantity must be
zero. Receive it with a positive `InventoryGenEntries` quantity and its
component `BaseLine`. Backflush by-products are appended to the parent
receipt automatically. By-product rejection preserves the parent
rejection count. In perpetual mode, a component receipt defaults to the
current inventory unit cost, or zero when the item has no prior cost in
the cost pool. Manual receipts can supply a unit price. Standard valuation
uses the configured standard cost. At closure, the by-product credit to WIP
reduces the balance attributable to the parent item.
[SAP by-products in production and receipts](https://help.sap.com/doc/10311afc90c643b3aaceeaa87a52bf5f/10.0/en-US/How_to_Work_with_Resources_and_Production_in_SAP_Business_One.pdf#page=72)

`bopotDisassembly` copies the item's positive BOM components. Issue the
parent through `InventoryGenExits` using an omitted `BaseLine` or `-1`.
That issue increments `CompletedQuantity` and automatically receives any
backflush components in a linked receipt. Receive manual components
through `InventoryGenEntries` using their component `BaseLine`, up to
the quantity supported by the dismantled parent. Component progress uses
`IssuedQuantity` on the order line. Perpetual closure settles the WIP
balance to the WIP variance account and preserves the component cost.
[SAP disassembly completion](https://help.sap.com/docs/SAP_BUSINESS_ONE_WEB_CLIENT/2554bf7e9aa347729b0547a737e123ac/0def567f6dab4c33890b5d0e681ebd3f.html)
· [SAP disassembly costing](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/ceb355e481f146eeb798bbc90a58b93b.html)

### Availability and materials planning

`Items` warehouse balances expose `Committed` and `Ordered` when nonzero.
Availability is `InStock + Ordered - Committed`. Open sales orders,
purchase orders, stock-moving return requests, and planned or released
production orders contribute their remaining quantities in inventory units.
The reporting projection exposes both totals in `OITW`.
[SAP ItemWarehouseInfo properties](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~ItemWarehouseInfo_members.html)

Use the authenticated local endpoint
`GET /b1s/v2/b1emu.MaterialRequirements?ThroughDate=2027-01-31` for
read-only purchase and production recommendations by warehouse and day.
The run starts from current on-hand balances. It nets dated open supply
and demand through the inclusive horizon, consumes same-day supply before
recommending orders, and explodes only the quantity recommended for
production. Commercial orders use `DocDueDate`, falling back to
`DocDate`. Production components due for issue use `StartDate`, or the
earlier of posting and due dates. Planned parent output and by-product
receipts use `DueDate`. Disassembly reverses demand and supply.

`Items` accepts optional `ProcurementMethod` (`bom_Buy` or `bom_Make`),
`LeadTime` in calendar days, `MinOrderQuantity`, and `OrderMultiple`.
Without an explicit method, items with a BOM use production and other items
use purchasing. A `bom_Make` item without a BOM signals
`MissingBillOfMaterials`. Lead time back-schedules recommended orders and
their component demand. Open disassembly and by-product orders supply
their expected receipts. Recommendations omit potential by-product
output from newly suggested orders. The run uses calendar days and
excludes forecasts, order intervals, and transfer suggestions.
[SAP MRP setup and order recommendations](https://help.sap.com/docs/SAP_BUSINESS_ONE/bca96a27f03e46daa5aade52c0fffbdb)
· [SAP item planning properties](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~Items_members.html)

## Internal boundaries

`trade.py` owns sales and purchasing document headers, lines, copy budgets,
and purchase order and receipt reversals. Existing single-line documents are
migrated to line 0 in the store startup transaction. Migration preserves
document keys, open quantities, timestamps, stock, and historical links.
Partner rows have `card_type` for supplier/customer validation.

`production.py` owns production order state. Expose `SCHEMA`, table
`production_orders`, `create_order(store,db,company,payload)` returning
entry, `represent_order(store,db,company,row)`,
`patch_order(store,db,company,key,payload)`, and
`production_line(store,db,company,entity,line)` returning
`(item, warehouse, quantity_in_micro_units, base_entry, base_line)`.
The movement caller recognizes BaseType, writes the optional base link,
and changes stock under the same transaction.

The black-box gate verifies every chain at its normal HTTPS entry point,
partial and over-copy behavior, the no-double-inventory effects, manual
production state transitions, stock/counters and link preservation, invalid
and unauthorized requests, and restart. Existing Phase 1–4 tests also pass.
