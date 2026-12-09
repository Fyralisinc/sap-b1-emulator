# Phase 3 stores contract

Extend the empty-by-default `sl-v4-2405-poll` profile. The six new entity
sets support authenticated collection GET/POST and keyed GET with the
Phase 2 query subset. New business writes require a writer. All quantities
are in the item's inventory unit. Use existing quantity precision and
UTC defaults. Changes persist in the same company-scoped database.

The SAP Business One 10.0 references establish the entity names, document
links, and inventory effects. Shaurya's stores vacancy identifies the relevant
activities. The restrictions below set the local profile for unresolved plant
settings. [Service Layer API reference](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html)
· [Shaurya stores vacancy](https://www.kumarijob.com/administrator/66421-store-manager)

## Movements

- `InventoryGenEntries` and `InventoryGenExits`: POST optional `DocDate`
  with a nonempty `DocumentLines` array of `ItemCode`, `WarehouseCode`,
  positive `Quantity`. Entries add stock (including an internal return to
  stores). Exits subtract stock (including standalone consumption).
  Lines are numbered from zero. Header response fields are `DocEntry`,
  `DocNum`, `DocDate`, `DocumentStatus` (`bost_Open`), `UpdateDate`,
  `UpdateTime`, and `DocumentLines`. No production-order links.
- `StockTransfers`: POST `FromWarehouse`, `ToWarehouse`, optional
  `DocDate`, and nonempty `StockTransferLines`. Each line has `ItemCode`
  and positive `Quantity`. Optional `FromWarehouseCode` and
  `WarehouseCode` on a line must match the header. Response includes
  the header warehouses, generated zero-based `LineNum`, item, quantity,
  and both warehouse codes on each line. Header reads use `DocEntry`,
  `DocNum`, `DocDate`, `DocumentStatus` (`bost_Close`),
  `UpdateDate`, and `UpdateTime`. Same-warehouse transfers are rejected.
  A transfer moves both sides in a single transaction. All outbound
  movements reject insufficient stock and roll back the entire posting.
- `PurchaseReturns`: POST `CardCode`, optional `DocDate`, and one or more
  `DocumentLines` entries containing `BaseType` 20, `BaseEntry` (GRPO),
  and zero-based `BaseLine`. Optional `Quantity` defaults to the remaining
  returnable and uninvoiced quantity. Derive item and warehouse from
  the original receipt. Reject mismatched supplier, invalid/cancelled
  base, quantity exceeding the unreturned receipt quantity, and insufficient
  stock. Return a persistent document with the movement header fields,
  supplier, base link, item, warehouse and quantity. Returning goods decreases
  stock. This profile leaves the original PO's remaining quantity unchanged
  on vendor return (reopen on return is a separate SAP configuration).

## Inventory units of measure

Create and read units through `UnitOfMeasurements`. A unit has `Code`, `Name`,
and an optional `InternationalSymbol`. `UnitOfMeasurementGroups` groups those
units by `BaseUoM`. Each `UoMGroupDefinitionCollection` row names its
`AlternateUoM` and defines how many `BaseQuantity` units correspond to
`AlternateQuantity` alternate units. An omitted base row defaults to 1:1.

Assign a group through `Items.UoMGroupEntry`. `InventoryUoMEntry`,
`DefaultPurchasingUoMEntry`, and `DefaultSalesUoMEntry` default to the group's
base unit. An item's inventory unit can differ from its group base. Warehouse
balances use the item inventory unit. The emulator blocks changing or removing
the inventory unit or group after a stock or quantity record exists for the item.

Standalone inventory receipts and issues and stock transfer lines can select
an alternate unit through `UoMEntry` or `UoMCode`. `UseBaseUnits: tYES` uses the
item inventory unit. The API retains the input `Quantity` and reports the
resulting `InventoryQuantity` and `UnitsOfMeasurment` conversion factor. Stock
changes use the converted inventory quantity, rounded half up to six decimal
places. A transfer uses the same converted quantity at both warehouses.

Unit and group masters support create and read. The conversion rules use fixed
ratios. Sales and purchasing documents use the corresponding item defaults and
allow [explicit or inherited units](purchasing-production-and-dispatch.md#sales-and-purchasing-units-of-measure).
Physical counts also support fixed units. [Production orders](purchasing-production-and-dispatch.md#production)
use the inventory units defined on the items. Dynamic weight and user-defined
conversion factors require separate support.
[SAP Business One UoM group definitions](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/29c55e53f72b6757e10000000a44538d.html)
· [SAP Business One item master defaults](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/45221d4673c80108e10000000a114a6b.html)

## Physical counts and posting

- `InventoryCountings`: key `DocumentEntry`; also returns `DocumentNumber`,
  `CountDate`, `CountTime`, `DocumentStatus`, and `InventoryCountingLines`.
  POST one or more lines, each with a distinct `ItemCode` and `WarehouseCode`
  combination. Optional `Counted` defaults to `tNO`. With `Counted: tYES` give nonnegative `CountedQuantity`
  (zero is valid). Uncounted lines omit `CountedQuantity` in POST and return
  null. The server assigns `CountDate` and `CountTime` at capture. Client
  input for those fields is outside the profile. Read line fields add
  one-based `LineNumber`, `InWarehouseQuantity`, `Variance` (counted minus book or
  null), and `LineStatus`. Header status uses `cdsOpen` / `cdsClosed` and
  line status uses `clsOpen` / `clsClosed`. Saving a count changes no book
  stock.
- `InventoryPostings`: POST one or more `InventoryPostingLines` entries
  with `BaseType` 1470000065, `BaseEntry` (count), and one-based `BaseLine`.
  Select any combination of lines from one or more counts, with each item
  and warehouse combination appearing once in the posting.
  Optional `ItemCode`, `WarehouseCode`, and `CountedQuantity` must match
  the saved count if present. A counted and open base is required. Read
  header `DocumentEntry`, `DocumentNumber`, and `PostingDate`. Postings
  from one count use its date as `PostingDate` and report `CountDate` and
  `CountTime` on the header. Postings from multiple counts default their
  `PostingDate` to the current UTC date and report the capture date and
  time per line. Each line also includes its one-based `LineNumber`, source
  link, item, warehouse, counted and book quantities, and `Variance`.
  Posting applies all selected variances and closes their source lines in one
  transaction. A count stays open while any line remains open. Closing the
  count directly closes its remaining lines without changing stock. A zero
  variance is allowed and a previously posted line is rejected.
- Cutoff policy: an intervening movement on that item and warehouse
  invalidates the count for posting, even if the balance returns to its
  original quantity. Track a persistent stock change revision, including
  Phase 1 receipts and Phase 3 movements. Unrelated warehouse or item changes
  do not invalidate it. Close the stale count and take a new one. This is
  the emulator's explicit cutoff rule. SAP historical cutoff/freeze settings
  are outside the profile.

A count's capture timestamp stays fixed when it closes. Readers can
reconcile an earlier count's status by its document key.

### Counts in alternate units

For a counted line, supply `UoMCode` and `UoMCountedQuantity` for a single
unit, or `InventoryCountingLineUoMs` with those fields for each unit counted.
For example, one count can contain pallets and loose bags for the same item
and warehouse. The service converts each quantity into the item’s inventory
unit, rounds it to six decimal places, and sums the converted quantities.
`CountedQuantity` and `Variance` use the inventory unit. If supplied with
the unit inputs, `CountedQuantity` must match the converted total.

The inventory posting copies each selected line's stored total and unit
breakdown from its base count. Barcode and counter breakdowns are outside
this profile.
[SAP Business One counting by units of measure](https://help.sap.com/docs/SAP_BUSINESS_ONE_WEB_CLIENT/2554bf7e9aa347729b0547a737e123ac/dd7944720322453794fef3a5d9f24c43.html?version=10.0_SP_2605)

[SAP inventory counting guidance](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/062b155358d8ff07e10000000a423f68.html)
· [SAP inventory posting copy rules](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/8ede3253a4faf663e10000000a4450e5.html)

### Batch, serial, and bin stock

- Set `ManageBatchNumbers` or `ManageSerialNumbers` to `tYES` when creating an item.
  Set `EnableBinLocations` to `tYES` when creating a warehouse. Add locations
  through `BinLocations` with `Warehouse` and `BinCode`. Use `AbsEntry` in
  movement and count lines. Each company has its own stock, bins and numbers.
- Goods receipts and issues, stock-moving purchasing and sales documents, and
  manual production movements accept `BatchNumbers` or `SerialNumbers`.
  Allocation quantities use inventory units after UoM conversion. A serial
  allocates exactly one unit and can be in stock in only one place at a time.
  Use `BatchNumber`, `InternalSerialNumber`, or an existing serial's
  `SystemSerialNumber`. `BatchNumberDetails` and `SerialNumberDetails` expose
  the recorded number masters and manufacturing and expiry dates.
- Supply `DocumentLinesBinAllocations` for bin-enabled warehouse movements
  with `BinAbsEntry`, `Quantity`, and `SerialAndBatchNumbersBaseLine` set to
  the zero-based position of the matching batch or serial. For an unmanaged
  item omit that reference or use `-1`. Transfers use
  `StockTransferLinesBinAllocations` and identify each bin side with
  `batFromWarehouse` or `batToWarehouse`. Transfers can move stock between
  warehouses, between bins of the same warehouse, or between bin-enabled and
  ordinary warehouses. Cancellation of a purchase receipt reverses the
  original allocations and requires that the original stock is still there.
  A configured warehouse `DefaultBin` supplies the receipt allocation when
  none is given. `DefaultBinEnforced` rejects receipts into other bins.
- Count a bin-enabled warehouse by `BinEntry`. For a managed item, include
  `InventoryCountingBatchNumbers` or `InventoryCountingSerialNumbers` to
  record the observed numbers, or provide the signed differences when posting
  in `InventoryPostingBatchNumbers` or `InventoryPostingSerialNumbers`.
  Issuing an old serial and receiving its replacement can post in a
  single zero-variance count. A stock movement in the same item and warehouse
  invalidates the saved count under the emulator's warehouse-level cutoff.
- This profile uses explicit daily movement allocations and all-transaction
  number tracking. SAP requires manual production issue for batch- and
  serial-managed components. Release-only tracking, order reservations,
  other automatic bin strategies, and bin restrictions remain open.

[SAP incoming batch, serial, and bin allocation](https://help.sap.com/docs/SAP_BUSINESS_ONE_WEB_CLIENT/2554bf7e9aa347729b0547a737e123ac/c6e17cda1d7243fd82bea1096ad52a6e.html)
· [SAP serial number counting](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/7905cf7ec6754067b6efb741beea01a4.html)
· [SAP production issue methods](https://help.sap.com/docs/SAP_BUSINESS_ONE/f19b844f41b74a8c8ca26f4d501e032b/092ba7288d584f9291baed5f4486c72f.html)

## Close and reversal

`POST PurchaseOrders(key)/Close` closes an open PO without moving stock.
`POST PurchaseOrders(key)/Cancel` cancels only open, entirely unreceived POs
without a stock move. Both preserve the PO and its lines. Closing or cancelling
sets `RemainingOpenQuantity` to zero. PO reads add `Cancelled` (`tNO` or
`tYES`). `POST InventoryCountings(key)/Close` closes an open count without
posting. Each bound action accepts a missing body or empty JSON object and
returns 204. Repeated actions are rejected.

`POST PurchaseDeliveryNotes(key)/Cancel` supports a receipt with no linked
returns or invoices whose goods are still available in stock. Persist a
cancellation receipt and the original. In one commit, subtract all receipt line
quantities, mark the original closed with `Cancelled: tYES`, and reopen each
affected PO line for its reversed quantity unless the PO was manually closed. The
cancellation receipt is closed with `Cancelled: tYES` and links to the
original receipt via `BaseType` 20, `BaseEntry`, and the original `BaseLine`. Its
`DocumentLines` quantity is positive, with the cancellation record representing
the offset. Normal receipt reads add `Cancelled: tNO`. Repeated cancellation,
cancellation of a cancellation receipt, and receipts with vendor returns are
rejected. PO and GRPO readers can use `CancelStatus` to distinguish an
ordinary document (`csNo`), a cancelled original (`csYes`), and a
cancellation document (`csCancellation`). SAP accounting, cancellation
series, posting windows and installer settings require a separate contract.
[SAP cancellation behavior](https://help.sap.com/docs/SAP_BUSINESS_ONE/55b49079e1f24a68b77828e703f99fb2/ca080f4f7ad8498b9a39eae01f95764c.html)
· [SAP cancellation status enum](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~Enumerations~CancelStatusEnum_EN.html)

## Implementation boundaries and acceptance

State keeps the existing `Store` API and adds
`Store.action(company, entity, key, action)` returning None. HTTP owns entity
routing, actions, metadata, and authorization. Query schema follows the
readable top-level fields above. All stock-affecting writes must share the
existing SQLite transaction and fixed-point balance mechanics. Existing
Phase 2 data remains usable. No writes are seeded by migrations.

Black-box tests verify initial emptiness; stock and readable documents for
standalone receipt, issue, vendor return and transfer; atomic rejection;
stock-neutral counting vs applied discrepancy; zero vs uncounted; stale
cutoff and repeated posting; close and cancellation/reversal; preservation
across restart; queries and read-only permissions on the new surface.
Production, financial effects, alternate interfaces and data population
are outside Phase 3.
