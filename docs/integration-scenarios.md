# Integration scenarios

Use one emulator company to test how the same business records reach a client
over HTTPS, in files, or in a reporting database. A client can change its input
route without recreating the business transactions. A fresh emulator starts
empty. Tests create disposable records.

## Access and delivery options

| Situation to rehearse | Emulator option | Evidence and limits |
| --- | --- | --- |
| Service Layer v4 or legacy v3 | Existing `serve --profile` options | Cookie login, reader and writer roles, company isolation, paging, and the published business subset. |
| Polling, approved `SQLQueries`, or notifications | Existing v4 polling, SQLQueries, and events profiles | Two SQLQueries templates. Native webhook behavior is represented for `BusinessPartners.Created` with a local receiver. |
| Direct HTTPS or a private gateway with a path prefix | `serve --listen`, `--path-prefix`, `--tls-cert`, and `--tls-key` | Tested with a separate loopback IP and certificate. Cookies, resource paths, and continuations retain the prefix. The operators' VPN, reverse proxy, and identity provider need independent configuration. |
| Custom file delivery | `export --format csv` or `jsonl`, with or without `--base`, and `export-custom` | Versioned ZIP bundles with full or changed reporting rows, plus custom full CSV, JSON Lines, and XLSX document exports. Partner file transport and sample layouts require site evidence. |
| Local relational ingestion | `export --format sqlite` | A SQLite reporting database. Verified using a standard read-only SQLite client and header/line/stock joins. |
| Direct SQL Server reporting | `export --format sqlserver` | Emits a T-SQL load script for a disposable SQL Server database. The [native reporting check](#native-client-checks) passed on SQL Server 2022 Developer with Microsoft ODBC Driver 18. |
| Direct HANA reporting | `export --format hana` | Emits a HANA SQL load script for a disposable schema. The generated script passed local loader checks. [Native execution](#native-client-checks) requires a HANA instance and SAP's Python driver. |
| DI API integration | [Local Windows Automation bridge](#local-windows-automation-bridge) and [Windows reference probe](#windows-di-api-reference-probe) | The local bridge exposes read-only company, document, and recordset calls. The reference probe checks the installed SAP COM runtime when available. |
| Custom report, weighbridge, or plant add-on | `configure-document-extensions` and `export-custom` | Company-scoped document fields, weighbridge validation, and configurable report columns. Site payloads and timing still require representative samples. |

[SAP export documentation](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/4505bc1f24a70489e10000000a155369.html)
· [SAP DI API documentation](https://help.sap.com/docs/SAP_BUSINESS_ONE/a2c93a1c88a24f1faeee3d3f62fbde7a/1c66e99da4864964ac11bb74e49786b8.html)
· [Service Layer profiles and limits](releases/phase-6.md)

## Export from a local company

Use `--state-dir` on every command if using a separate instance. The default
company is the one created by `init`. Use `--company NAME` for another
configured company. Export takes one SQLite read snapshot of the business
state and publishes a complete output at a fresh path. Place new deliveries
in an existing output directory.

```sh
./b1emu export --format csv --output /tmp/company-full.zip
./b1emu export --format jsonl --base /tmp/company-full.zip --output /tmp/company-changes.zip
./b1emu export --format sqlite --output /tmp/company-report.sqlite3
./b1emu export --format sqlserver --output /tmp/company-sqlserver.sql
./b1emu export --format hana --output /tmp/company-hana.sql
```

### File bundle contract

- Every bundle contains `manifest.json` and one UTF-8 file per reporting
  table. The manifest identifies the company, emulator installation, capture
  time, and delivery ID. It lists each table's filename, key, row count,
  and SHA-256 checksum. An empty CSV still contains column headers.
- JSON Lines stores strings, numbers, and nulls as JSON. CSV uses an empty
  field for empty text and `\N` for null. Text beginning with a backslash
  has one additional leading backslash in CSV. Quote and delimiter rules
  follow Python's CSV defaults (comma, double quote, CRLF).
- A change bundle names the exact base snapshot. `upsert` rows replace
  the record with the same key. `delete` rows supply its key. A receiver
  can use the delivery ID for deduplication and request a fresh snapshot
  when the named base is unavailable. Change bundles compare full record
  contents, so same-second edits can be detected. Intermediate revisions
  between the two captures are outside this contract.
- `--base` accepts a full bundle for the same company and installation.
  CSV and JSON Lines can be mixed between baseline and output. Keeping
  the original full bundle alongside a delta provides the input for replay
  and late-arrival tests.
- Reporting contract `b1emu-reporting-v17` adds document finance, landed costs,
  payments, internal reconciliations, VAT, currencies, rates, and posting
  periods. v16 adds production rejection and item availability and planning
  fields. v15 adds A/R return requests in
  `ORRR` and `RRR1`. v14 adds A/R returns and credit notes, including their
  stock, journal, and gross-profit references. v13 adds production closing dates and
  transaction links, gross-profit origins, and gross profit on sales orders.
  v12 adds gross profit and item-cost base prices to sales invoice and
  delivery rows. v11 adds serial and batch
  cost history and material revaluation. v10 adds item valuation methods,
  FIFO movement layers and open balances. v9 adds stock valuation and inventory
  journals. v8 adds batch, serial, and bin
  balances and transaction history. v7 adds count dates and times to
  posting lines in `IQR1`. v6 adds production inventory units and fixed
  component quantities to `OWOR`, `WOR1`, and `ITT1`. v5 adds count
  and posting unit details in `INC2` and `IQR2`, and v4 adds trade conversion
  fields such as `OpenInvQty`. Full v1–v16 bundles remain valid baselines. The
  first delta includes rows from new tables and refreshes rows whose columns changed.

### Weighbridge and custom document files

Configure document UDFs per company and entity before creating or testing
documents with them. The JSON schema declares `header` and `line` fields
as text, quantity, or date. An optional weighbridge definition groups one
ticket with gross, tare, and net weights at header or line level. Use the
requested weight unit consistently. The emulator validates gross less tare
and derives net when the client omits it. Document inventory quantities
continue to follow the item's configured units of measure.

```json
{
  "header": {"U_Ticket": "text", "U_GrossKg": "quantity", "U_TareKg": "quantity", "U_NetKg": "quantity"},
  "line": {"U_DispatchRef": "text"},
  "weighbridge": {
    "scope": "header", "ticket": "U_Ticket", "gross": "U_GrossKg",
    "tare": "U_TareKg", "net": "U_NetKg", "unit": "kg"
  }
}
```

```sh
./b1emu configure-document-extensions --state-dir ./local-test --entity DeliveryNotes --schema extension.json
./b1emu export-custom --state-dir ./local-test --profile dispatch.json --output dispatch.csv
```

The following export profile creates one row per document line. Header
scope emits one row per document. Columns retain the declared order. Use
`format` values `csv`, `jsonl`, or `xlsx`. CSV accepts an optional
`delimiter` and a string `null` value. JSON Lines uses JSON null, and XLSX
uses blank cells. The exporter publishes a complete file at a new path.
Header UDFs can be selected and filtered through Service Layer queries.

```json
{
  "entity": "DeliveryNotes",
  "scope": "line",
  "format": "csv",
  "delimiter": ";",
  "columns": {
    "Delivery": "header.DocEntry", "Ticket": "header.U_Ticket",
    "Item": "line.ItemCode", "Net kg": "header.U_NetKg"
  }
}
```

[SAP Service Layer user-defined fields](https://help.sap.com/docs/SAP_BUSINESS_ONE/e83fb6dd8db7421486e0a2bb4e326720/6e830a9dc8c945febf528f344d5a8cf7.html)

### Reporting tables

Reports project SAP-style columns from emulator records. The table and column
subset covers the existing business flows. Use one output database or schema
per company to exercise company isolation. The current export includes master
data (`OCRD`, `OWHS`, `OITM`, `OITW`), order, receipt, invoice, credit and
delivery headers/lines, inventory entries and exits, transfers, counts and
postings, production orders and components, and inventory unit conversions.
Batch and serial masters and their warehouse balances use `OBTN`, `OSRN`,
`OBTQ`, and `OSRQ`. Bin balances use `OBIN`, `OIBQ`, `OBBQ`, and `OSBQ`.
Join `OITL` to `ITL1` on `LogEntry` or to `OBTL` on `ITLEntry` for
explicit allocation history. Use the manifest for supported columns and
keys. Balance projections use their composite business keys.
[SAP Business One table reference](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/index.html)
· [Goods receipt line schema](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/pdn1.html)
· [Production header schema](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-us/sdkhelp/OWOR.html)

For SQLite, the client can connect with URI mode `ro`. For SQL Server, load
the emitted script into a fresh disposable database with an installation account,
then grant a separate integration login SELECT on the required reporting tables.
For HANA, point the SQL client at a fresh disposable schema, load the HANA
script there, and use a separate SELECT-only login. To test the engine or driver,
run a document-chain join and a rejected write using that engine's real client.
SQL Server Developer edition and SAP HANA express edition are potential lab
runtimes subject to their respective setup and terms. Neither requires the full
Business One application for the reporting projection.
[Microsoft SQL Server container guide](https://learn.microsoft.com/sql/linux/quickstart-install-connect-docker)
· [SAP HANA express installation guide](https://help.sap.com/doc/65901092153947cdad5e9d271241f513/2.0.080/en-US/Getting_Started_HANAexpress_Binary_Installer.pdf)

## Inventory valuation and journals

Enable costing for a company before its first stock movement. An unconfigured
company keeps its quantity-only behavior. Choose `--cost-scope warehouse` for
separate warehouse cost pools or `--cost-scope company` for a shared item pool.
`--method` selects the company default of `moving-average`, `fifo`,
`standard`, or `serial-batch`. Moving average is the default when the
flag is omitted. The serial/batch default applies to managed items and
leaves other items on moving average unless they have an explicit method.

```sh
./b1emu configure-valuation --state-dir ./lab --mode perpetual --cost-scope warehouse --method fifo
```

Perpetual mode posts balanced local-currency inventory journals as part of
the same transaction as the source document and stock balance. Nonperpetual
mode provides moving-average and FIFO valuation history for reporting and
omits automatic inventory journals. Warehouse `StockAccount` on creation overrides the default
inventory account. The repeated `--account ROLE=CODE` option overrides the
local account mappings. Roles include `inventory`, `receipt`, `issue`,
`purchasing`, `ap-clearing`, `cost-of-sales`, `count`, `wip`, and
`price-difference`, `variance`, `revaluation-increase`, and
`revaluation-decrease`.

An item can override the company default using `CostAccountingMethod`
with `bis_MovingAverage`, `bis_FIFO`, `bis_Standard`, or `bis_SNB`.
Standard and serial/batch valuation are perpetual options. Set a
standard-cost item's `AvgStdPrice` before its first movement.
For warehouse costing, provide `WarehouseCode` and `StandardAveragePrice`
in `ItemWarehouseInfoCollection` to override the item's fallback for a
warehouse. A standard-cost movement requires a configured cost.

- `UnitPrice` and `Price` represent the undiscounted price per transaction
  unit. A linked purchase receipt inherits
  its order line's price unless supplied explicitly. With no supplied or
  inherited price the emulator uses the current or last recorded inventory
  cost. The first moving-average or FIFO receipt needs a price. A positive
  initial count adjustment takes `Price` per inventory unit.
- Moving-average issues use the current average. FIFO issues use the oldest
  open layers, and a return linked to a purchase receipt uses the originating
  layer first if it has stock. A FIFO transfer carries the constituent costs
  and their original receipt order to the destination.
- Standard cost uses the configured price for receipts and issues and
  posts purchase-price variances separately. A transfer between warehouses
  with different standard costs recognizes each warehouse's value and
  posts the difference to the variance account. For the other methods,
  transfers carry source value and post when inventory accounts differ.
- Cancelling a purchase receipt
  reverses the original accrual and posts any difference between original
  and current carrying value to the price-difference or standard variance
  account.
- Production issues, including backflush, debit work in progress at the
  component carrying cost. Output receipts credit work in progress at
  the supplied output price or existing output cost. Standard-cost output
  credits WIP at the configured standard cost.
- Read `JournalEntries` through the Service Layer or join `OJDT`
  and `JDT1` on `TransId` in the exports. Stock-moving document headers
  expose that same `TransId` in reporting. Join `OIVL` and `IVL1` on
  `TransSeq` for signed movement value. For FIFO, `IVL1` records every
  layer used by a movement and `OIVQ` shows open quantities and values.
  An empty `OIVQ.LocCode` identifies a company-wide cost pool.
  `OITM.EvalSystem` reports the item method and `OITW.AvgPrice` reports
  the current average or configured standard cost. CSV, JSON Lines,
  SQL Server, and HANA preserve six decimal places for financial amounts.
  SQLite uses its numeric affinity.
- Serial/batch valuation requires explicit number allocations. A serial uses
  its own receipt cost. A batch uses cumulative purchase quantity and value
  across the company. Receipts split line value across assigned numbers
  using their inventory quantities. Repricing a partly issued batch updates
  every warehouse holding it and posts the issued portion to price
  differences. Transfers carry the cost without adding to purchase history.

The emulator costs movements in commit order and preserves their supplied
posting dates. The configured posting periods also constrain those dates.
In-service costing-method changes and full A/P and A/R subledgers remain open.

### Landed costs, posting controls, and payments

- `LandedCostsCodes` sets the allocation account and method. Post
  `LandedCosts` against whole valued goods receipt or A/P invoice lines,
  with costs allocated by quantity, equal share, or value before or after
  customs. The document leaves quantities intact and adjusts inventory,
  variance, and clearing as appropriate to the valuation method. The
  resulting documents, charges, and links appear in `OIPF`, `IPF1`,
  `IPF2`, and `OALC`.
- Company-specific `Currencies` and dated exchange rates let documents
  carry both their document currency and local value.
  `SBOBobService_SetCurrencyRate` takes `Currency`, `RateDate`, and
  `Rate`. `VatGroups` supplies effective-dated input and output VAT
  rates. `PostingPeriods` controls which posting, due, and tax dates
  are permitted. The invoice profile supports item and service rows.
- `IncomingPayments` and `VendorPayments` support cash and bank transfer,
  partial payments, and amounts on account. `CashSum`, `TransferSum`, and
  `SumApplied` are local amounts. `AppliedFC` records an application in the
  invoice currency for foreign-currency payments. The document links and
  posted journals support reconciliation to the invoice. For historical aging,
  post to `b1emu_Aging` with `AsOfDate` and `CardType` and optionally
  `CardCode`. Aging returns open local amounts and buckets for that date.
- `InternalReconciliations` applies local-currency open invoices, credit notes,
  and on-account payments for one business partner. Use
  `InternalReconciliationsService_GetOpenTransactions` to find journal lines
  and `InternalReconciliationsService_Cancel` to undo the application.
  Historical aging uses the reconciliation's effective dates. `OITR` and
  `ITR1` link the application to the original `OJDT` and `JDT1` rows.

The finance subset covers the configured VAT groups, exchange rates,
clearing accounts, and dated postings. Localized taxes and withholding,
bank reconciliation, and payment instruments beyond cash and bank
transfer require separate workflows.

[SAP landed cost calculation](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/44f8c616445241aae10000a114a6b.html)

### A/P price adjustments

- Copy a goods receipt PO into `PurchaseInvoices` using `BaseType: 20`
  and a different `UnitPrice`. Post an inventory-neutral credit via
  `PurchaseCreditNotes` using `BaseType: 18` and
  `WithoutInventoryMovement: "tYES"` on the line. Both keep stock quantities
  unchanged. Perpetual invoices clear the receipt accrual to the configured
  A/P clearing account. Quantity and price still follow the base line's UoM.
- Moving average recognizes the adjustment against the stock in the cost pool;
  FIFO follows the originating receipt layer and any open transferred fragments.
  The emulator apportions partial FIFO price changes by the receipt's open share.
  Standard cost sends the price difference to variance and preserves its
  configured cost. Serial/batch valuation updates the originating numbers'
  cumulative cost. Inventory still on hand absorbs its share and the rest goes
  to price difference. On partial copies, provide `BatchNumbers` or
  `SerialNumbers` to select numbers explicitly. With those fields omitted,
  the emulator uses base-line allocation order. Bin allocations apply to
  physical movements.

### A/R returns and credit notes

| Scenario | Service Layer document | Stock and COGS effect |
| --- | --- | --- |
| Return from a delivery | `Returns` with `BaseType: 15` | Receives the goods and credits COGS. Returns and invoices share the delivery's remaining quantity. |
| Credit after receiving a return | `CreditNotes` with `BaseType: 16` | Uses the return's cost for gross profit. The return owns the stock and COGS posting. |
| Credit an invoiced sale and receive goods | `CreditNotes` with `BaseType: 13` | Receives the goods and credits COGS. A delivery-based invoice traces back to its part of the delivery. |
| Credit a price or a refund without receiving goods | Standalone `CreditNotes` or `BaseType: 13`, with `WithoutInventoryMovement: "tYES"` | Credits A/R and reverses the sales subtotal. Inventory and COGS are unchanged. The item-cost gross-profit base is zero. |
| Receive an unlinked customer return | Standalone `Returns` or stock-moving `CreditNotes` | Receives goods at the applicable item or number cost. `ReturnCost` can set a standalone return cost per inventory unit for moving average, FIFO, and serial/batch valuation. |
| Request an A/R return | `ReturnRequest`, standalone or based on a delivery (`15`) or an invoice (`13`) | Records expected returns and reserves linked document quantity. On-hand inventory, COGS, and the journal stay unchanged. |
| Fulfill an A/R return request | `Returns` or `CreditNotes` with `BaseType: 234000031` | Posts only the fulfilled quantity. The target inherits the request's stock-movement flag and uses the original sale when calculating the cost of goods returned. |
| Ship goods back to the customer | `DeliveryNotes` with `BaseType: 16` | Uses the same remaining return quantity as credits. Posts a stock issue and debits COGS. |

Linked quantities and allocations are validated within the company and
customer. Stock-moving documents can specify a different receiving
warehouse. Batch, serial, and bin allocations apply in the receiving
warehouse. FIFO based returns restore the value and age of the original
issued layer fragments. Standalone FIFO uses the first open layer, with
zero cost when there is no open layer. Standard uses the destination's
standard cost, and serial/batch normally uses the number's current cost.

The document export keeps quantities and gross-profit base amounts positive.
Gross profit on reversals uses the signed contribution, so a return of an
originally profitable sale reports negative gross profit. Delivery and return
rows show the operational view. Invoice and credit rows show the billing
view. Reconcile posted COGS through the journals. When company valuation is
configured, priced invoices and credits post the undiscounted subtotal to
the local `ar-clearing` and `sales-revenue` accounts. The stock part of
the journal requires perpetual inventory.

Read `ORDN`/`RDN1` and `ORIN`/`RIN1` in the reporting extracts, and
join `TransId` to `OJDT` and `JDT1`. Use `OIVL` and `IVL1` to
reconcile stock quantities and values. Tax, currency, and customer open-item
settlement remain outside this profile.

[SAP perpetual inventory examples](https://help.sap.com/doc/b23e727e45434829a926e6ab06d4b69e/10.0/en-US/How_to_Set_Up_and_Manage_a_Perpetual_Inventory_System.pdf#page=23)
· [SAP serial/batch return costing](https://help.sap.com/doc/b1665b97c2514be6bae63e5762c18c74/10.0/en-US/How_to_Set_Up_and_Use_Serial_Batch_Valuation_Method.pdf#page=40)

#### Return request lifecycle

Delivery-based stock requests copy to returns. Invoice-based requests copy
to credit notes. Standalone stock requests can feed either, and requests
with `WithoutInventoryMovement: "tYES"` feed credit notes. Set
`ReturnReason` and `ReturnAction` on the request lines when testing
site-specific setup identifiers. Request quantities can be copied in parts.
`ReturnRequest(<id>)/Close` releases the unused base quantity.
`/Reopen` restores the reservation if it still fits. `/Cancel` releases
the request when no active fulfillment remains. This local profile exposes
the pending quantities on the request itself and skips SAP's approval and
availability-planning processes.

#### Replacement delivery and cancellation

Replacement deliveries inherit the return's item and quantity conversion.
Moving average uses the return cost within the remaining pool value. FIFO
prefers the attributed return layers, then uses the available layers.
Standard cost uses the configured rate, and serial/batch uses the shipped
numbers. These stock issues can be invoiced through the usual delivery flow.

Use `POST Returns(<id>)/Cancel` or `POST CreditNotes(<id>)/Cancel`.
The original becomes cancelled and a linked cancellation document posts the
reversal. The new document carries the opposite gross profit. A financial
credit reverses its accounting entries. A stock-moving return or credit
removes the goods from the original warehouse and allocations, reverses
booked COGS, and accounts for subsequent serial/batch gross-profit
recalculations. If carrying value has since changed, the journal uses the
configured variance or price-difference account for the difference.

Cancellation releases the corresponding quantity to the base document.
Cancel dependent credits before cancelling a return. An active replacement
delivery blocks cancellation of its return. If the inventory needed to
reverse the receipt is unavailable, the cancellation fails without changing
stock, accounting, or document status. FIFO cancellation requires the
original received layer in the applicable cost pool.

[SAP ReturnRequest Service Layer API](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html)
· [SAP cancellation behavior](https://help.sap.com/docs/SAP_BUSINESS_ONE/55b49079e1f24a68b77828e703f99fb2/ca080f4f7ad8498b9a39eae01f95764c.html)

### Resource capacity and production routes

The local capacity planner schedules outstanding production quantities
against company resource calendars. A route lists sequential stages per
finished item. Each stage has fixed setup hours and hours per inventory
unit. Weekly capacity is listed Monday through Sunday and can be overridden
by date for shutdowns or extra shifts. New production orders retain their
route, and calendar changes apply to subsequent planning runs.

```json
{
  "resources": {
    "KILN": {"weekdays": [24, 24, 24, 24, 24, 16, 16], "overrides": {"2025-06-03": 0}},
    "PACK": {"weekdays": [16, 16, 16, 16, 16, 8, 0]}
  },
  "routes": {
    "CEMENT": [
      {"resource": "KILN", "setupHours": 1, "hoursPerUnit": 0.2},
      {"resource": "PACK", "setupHours": 0.5, "hoursPerUnit": 0.1}
    ]
  }
}
```

```sh
./b1emu configure-resource-capacity --state-dir ./local-test --profile capacity.json
./b1emu capacity-plan --state-dir ./local-test --from 2025-06-01 --through 2025-06-30 --direction backward
```

The planner allocates day-level capacity forward from the order's planned
start or backward from its due date, within the requested window. Stages occupy
successive days and planned orders compete in due-date and document order.
The output includes assigned hours by order, stage, resource, and date, plus
shortfalls. A Service Layer reader can call the local
`b1emu.ResourceCapacity?FromDate=2025-06-01&ThroughDate=2025-06-30&Direction=backward`
endpoint for the same report. An order with a shortfall leaves its tentative capacity available
for later orders. This CLI models routing and scheduling inputs. SAP resource
master data, intraday shifts, and resource accounting require additional
configuration or workflows.

[SAP Business One resource capacity and routing](https://help.sap.com/doc/10311afc90c643b3aaceeaa87a52bf5f/10.0/en-US/How_to_Work_with_Resources_and_Production_in_SAP_Business_One.pdf#page=66)

### Production variance settlement

Close a released order with `PATCH ProductionOrders(<AbsoluteEntry>)`
and `{"ProductionOrderStatus":"boposClosed"}`. An optional `ClosingDate`
sets the journal date. It defaults to the current UTC date. Closure and
settlement post in one transaction. For perpetual inventory, the closing
journal clears the net posted WIP for that order using the linked component
issues, including backflush, and output receipts.

- Moving average allocates the variance to the on-hand share in the configured
  cost pool, capped at the quantity produced. FIFO uses the open fragments of
  that order's output layers, including transfers. The balance goes to the
  configured `wip-variance` account (default `510900`).
- Serial/batch output adjusts the cost basis of its produced numbers and
  allocates the issued share to the price-difference account. Standard-cost
  output retains its standard price and settles the full balance to WIP
  variance. Orders closed before receiving any output also settle to WIP
  variance.
- Nonperpetual companies record the closure date without a settlement journal.
  Zero-balance perpetual orders also close without a journal. The Service
  Layer exposes `ClosingDate` and `TransactionNumber`. The reporting
  extract links `OWOR.TransId` to `OJDT` and `JDT1`.

Settlement applies at closure. Previously closed emulator orders keep their
historical postings. The local profile uses company WIP and variance account
roles. The capacity planner schedules resource hours separately from order
costing. Interim WIP account mappings and co-product costing remain open.

[SAP Business One production costing](https://help.sap.com/docs/PRODUCT_ID/68a2e87fb29941b5bf959a184d9c6727/689975f9caea438ba98206fce1573bcb.html)
· [SAP production order fields](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/OWOR.html)

### Gross-profit bases

The company defaults to item cost (`-5`). Sales lines can override it using
`GrossBase`. Item cost estimates the base on an order and uses posted
inventory cost on its delivery or invoice. Last purchase price (`-1`) uses the
latest eligible priced receipt or A/P invoice as of the sales posting date.
Last evaluated price (`-2`) and price lists (positive codes) use reference
prices per inventory unit. Load those prices explicitly. A missing reference
is valued at zero. Manual (`-10`) accepts `GrossBuyPrice` per sales unit or
`GrossProfitTotalBasePrice` for the line. Manual pricing is selected per line.

```bash
./b1emu set-gross-profit-price --state-dir ./local-test --base 11 --item CEMENT --price 14.50
./b1emu configure-gross-profit --state-dir ./local-test --base 11
```

The alternate base price is saved with the document and carried to linked
sales documents unless the target line supplies an override. Changing reference
prices affects future standalone lines. Reporting exposes `GrossBase`,
`GrossBuyPr`, `GPTtlBasPr`, and `GrssProfit` in `RDR1`, `DLN1`, and `INV1`.
The last evaluated price is supplied as a reference value from a valuation
report. The emulator's CLI stores the value without running SAP's report.

[SAP gross-profit settings](https://help.sap.com/docs/r/68a2e87fb29941b5bf959a184d9c6727/10.0/en-US/450711d3b1e32460e10000000a1553f7.html)
· [SAP SDK GrossBase values](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~Document_Lines~GrossBase.html)

### Production cost and gross-profit recalculation

```bash
./b1emu recalculate-costs --state-dir ./local-test --mode production
./b1emu recalculate-costs --state-dir ./local-test --mode gross-profit --posting-date 2025-02-01 --apply
```

The default is a preview. Use `--apply` to commit it. The posting date is
optional and defaults to the current UTC date. The production run uses closed
orders with an existing production bill of materials, serial/batch-valued
output, and at least one serial/batch-valued component issue. It propagates
component cost changes in production dependency order and posts inventory
debit/credit revaluations for the outputs. A gross-profit run first recalculates
production, then updates COGS and gross profit for serial/batch-valued sales
rows using item cost. A/R invoices copied from deliveries reuse the delivery's
cost attribution. Physical returns and credits reverse their COGS share.
A credit copied from a return uses the return's cost without another COGS
adjustment. Repeating a run with the same costs creates no adjustments.

Read `GrossBuyPrice`, `GrossProfitTotalBasePrice`, and `GrossProfit`
on priced sales lines or `GrossBuyPr`, `GPTtlBasPr`, and `GrssProfit`
in `DLN1` and `INV1`. The local CLI runs the selected company as a whole,
using undiscounted local-currency prices and perpetual inventory. The
recalculation excludes sales lines using alternate gross-profit bases. SAP's
desktop wizard UI remains outside the local profile.

[SAP Business One perpetual inventory guide](https://help.sap.com/doc/b23e727e45434829a926e6ab06d4b69e/10.0/en-US/How_to_Set_Up_and_Manage_a_Perpetual_Inventory_System.pdf)
· [SAP Business One nonperpetual inventory guide](https://help.sap.com/doc/11389d0a77b740f4a53a12df9286ee73/10.0/en-US/How_to_Set_Up_and_Manage_a_Nonperpetual_Inventory_System_10.0.pdf)
· [SAP FIFO layers report](https://help.sap.com/docs/SAP_BUSINESS_ONE/87e1767ca7584b8f8d60775347637b07/c9ca893edb3440ec976f4dbf0958a275.html)
· [SAP serial/batch cost and gross-profit recalculation](https://help.sap.com/doc/b1665b97c2514be6bae63e5762c18c74/10.0/en-US/How_to_Set_Up_and_Use_Serial_Batch_Valuation_Method.pdf#page=26)

### Material revaluation

Post to `MaterialRevaluation` with `RevalType` set to `P` for Price Change
or `M` for Inventory Debit/Credit. Revaluation preserves physical quantities.
When warehouse costs are enabled, specify `WarehouseCode` for general and
FIFO revaluation in companies with several warehouses. Serial/batch
revaluation always uses a company-wide number cost.

| Cost method | Price Change fields | Inventory Debit/Credit fields |
| --- | --- | --- |
| Moving average or standard | `Price` per inventory unit | Signed `DebitCredit` and optional reference `Quantity` |
| FIFO | `FIFOLayers` rows with `LayerID`, `TransactionSequenceNum`, and `Price` | Same layer identifiers with signed `LineTotal` and optional reference `Quantity` |
| Serial/batch | `SNBLinesCollection` rows with `SnbAbsEntry` and `NewCost` | Same number key with signed `DebitCredit` |

Use `OIVQ` for FIFO layer keys and `BatchNumberDetails` or
`SerialNumberDetails` for the number key. Perpetual journals split the
change between on-hand value and price differences where applicable.
Price changes on fully issued numbers create no journal. Nonperpetual
revaluation takes debit/credit and affects moving-average valuation reports
without issuing a journal. FIFO report balances are unaffected in this mode.

Join `OMRV.TransId` to `OJDT.TransId` and use `MRV1`, `MRV2`, and
`MRV3` to inspect the posted item, FIFO, and serial/batch adjustments.
`OBVL` shows serial/batch value changes, and `OBTN` and `OSRN` expose
cumulative and on-hand values for valued numbers.

[SAP Service Layer reference](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html)
· [SAP serial/batch revaluation rules](https://help.sap.com/docs/SAP_BUSINESS_ONE/21a663bcb9b2414e8ef39e9c39c22694/600d7df89f5e4fd3a41c374ca36d6b0e.html)
· [SAP serial/batch valuation log fields](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/OBVL.html)

## Native client checks

SQL Server and HANA checks use the generated reporting scripts and disposable
fixtures. A native pass covers the DB engine, driver, and local reporting
projection. SQL Server Developer and HANA express can provide these runtimes
without an SAP Business One application or company database.

Run against a disposable database instance listening on `127.0.0.1`. Set up
`pyodbc` and Microsoft ODBC Driver 18 for SQL Server, or SAP's `hdbcli` for
HANA. Use a setup account that can create and drop a database and a database
user on SQL Server, or a schema and a user on HANA. The checker creates its
own randomly named objects and removes them when it finishes. Local fixtures
live in a temporary state directory.

```sh
python3 scripts/check_native_reporting.py sqlserver --port 1433 --user sa
python3 scripts/check_native_reporting.py hana --port 30015 --user SYSTEM
```

Use your instance's actual port. Enter the password at the prompt or set
`B1EMU_NATIVE_PASSWORD` for unattended runs. Add `--trust-server-certificate`
for a disposable server using a self-signed certificate. The checker verifies
the exported purchase order, receipt, stock and supplier join, including
decimal, date, null and Unicode values. It also checks BOM links, converted
inventory quantities against warehouse balances, A/P credit flags, count
and posting unit details, source lines and timestamps for multi-count
postings, production inventory units and fixed quantities, and the batch,
bin, warehouse default and receipt transaction join. It reconciles the
value of a priced receipt with the debit and credit on its inventory journal.
It also reconciles FIFO issue and open layers, verifies the standard-cost
variance on a priced receipt, and checks the batch revaluation split between
stock and price differences against the journal.
It checks that the reader can query
the data and receives a permission error for an update. SQL Server uses a
scoped database user via `EXECUTE AS`. HANA uses a separate login. The report
records the database version and the results of the load, read, permission,
and cleanup checks.
[Microsoft ODBC Driver 18](https://learn.microsoft.com/en-us/sql/connect/odbc/linux/installing-the-microsoft-odbc-driver-for-sql-server-on-linux)
· [SAP HANA Python client](https://help.sap.com/docs/PRODUCT_ID/f1b440ded6144a54ada97ff95dac7adf/d12c86af7cb442d1b9f8520e2aba7758.html)

The SQL Server check passed on SQL Server 2022 Developer build `16.0.4335.5`
with Microsoft ODBC Driver `18.7` for all 81 v17 reporting tables, including
the production order, BOM, multi-count posting, and batch-to-receipt joins,
FIFO layers, standard receipt valuation, batch revaluation, the A/P price
adjustment, recalculated COGS, production closure, alternate gross profit,
the return request, replacement delivery, and credit cancellation joins,
plus landed costs, VAT, vendor payments, internal reconciliation, and
production rejection.
SQLite also passed the production recalculation, stock balance, and
allocation-history checks.
The HANA loader parsed the generated script for all 81 tables locally.
A HANA server and client are still needed for native execution.

### Local Windows Automation bridge

Run `scripts/b1emu_di_com.py` with Windows Python and pywin32 to register
`B1Emu.Company`. Use the same interpreter with `--unregister` to remove
the registration. Point the bridge at a loopback HTTPS Service Layer
endpoint and supply the emulator certificate and local company credentials.
The bridge supports late-bound Automation calls. SAP's compiled interfaces,
type library, and production COM registration use their own runtime.

```powershell
python .\scripts\b1emu_di_com.py
$company = New-Object -ComObject B1Emu.Company
$company.ServiceLayerUrl = 'https://127.0.0.1:50000/b1s/v2/'
$company.CertificateFile = 'C:\b1emu\cert.pem'
$company.CompanyDB = 'LOCAL'
$company.UserName = 'reader'
$company.Password = $env:B1EMU_READER_PASSWORD
if ($company.Connect() -ne 0) { throw $company.GetLastErrorDescription() }
try {
    $document = $company.GetBusinessObject(22)
    if ($document.GetByKey(1)) { $document.Lines.Count }
} finally {
    $company.Disconnect()
}
```

For `GetBusinessObject(300)`, configure an operator-owned JSON file at
`%LOCALAPPDATA%\B1Emu\di-bridge.json` with `company` and `report` keys. The
`report` value is an absolute path to that company's SQLite reporting
snapshot. `DoQuery` reads the configured snapshot with a read-only
connection and supports SQLite SELECT syntax. Ship refreshes only by
explicitly exporting another snapshot. The portable bridge is covered by
local HTTPS and database tests. Use `scripts/check_di_bridge.ps1` on
Windows with an existing disposable document key to check registration,
login, and a real Automation lookup. Pass `-CheckRecordset` when the
reporting snapshot is configured. Windows COM activation is still pending.

[SAP DI API Company object](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-us/sdkhelp/SAPbobsCOM~Company.html)

### Windows DI API reference probe

Run on Windows with the SAP DI API installed. Use Windows PowerShell of the
same bitness as the installed SDK. This first command checks whether the DI
API COM object can be activated without connecting to a company.

```powershell
powershell.exe -NoProfile -STA -File .\scripts\check_di_api.ps1 -ProbeRegistration
```

For a connected check, use a Business One test company and an account with
read access to the fixture documents. Set `B1_DI_SERVER`, `B1_DI_SLD_SERVER`,
`B1_DI_DB_SERVER_TYPE` (the SAP SDK numeric enum), `B1_DI_COMPANY`, and
`B1_DI_USER`. Enter the password at the prompt or supply it via
`B1_DI_PASSWORD` for unattended checks. Use actual document keys from the
test company.

```powershell
powershell.exe -NoProfile -STA -File .\scripts\check_di_api.ps1 `
  -PurchaseOrderDocEntry 42 -PurchaseReceiptDocEntry 77 -PurchaseInvoiceDocEntry 108
```

The connected probe is read-only. SAP implements the DI API as a Windows COM
DLL. Activation, company connection, and supplied fixtures provide evidence
for comparing the emulated read calls with a real SAP runtime.
[SAP Business One DI API SDK](https://help.sap.com/docs/SAP_BUSINESS_ONE/a2c93a1c88a24f1faeee3d3f62fbde7a/1c66e99da4864964ac11bb74e49786b8.html)

## Cases to add as distinct plant variants

| Dimension | Cases to exercise | Current coverage |
| --- | --- | --- |
| Deployment, identity, and roles | Private and hosted HTTPS, direct and prefixed routes, private or public CA, separate service accounts, company and role isolation, session expiry, callbacks through an approved network path | Configurable binding, prefix and TLS identity, local accounts, company separation, and loopback callbacks. Network access policy and nonlocal callbacks need integration tests. |
| Ingestion lifecycle | Initial full load, changes, restart, retries, duplicate and out-of-order file delivery, missing or corrupt chunks, limited permissions, reconciliation after downtime | Service Layer paging and reconciliation, checked snapshot/change bundles, and SQLite joins are locally tested. An ingestion client's checkpoint and retry behavior is verified when the product is connected. |
| Product types and quantity rules | Multi-line trade, fixed unit conversions, batches, serials, bins, stock policies, multiple stores and companies | Multi-warehouse stock, explicit allocations, stock transfers and counts, and per-company reporting. Release-only management, automatic allocations, and negative-stock policies remain open. |
| Purchasing and dispatch | Partial orders, receipts and invoices, weighbridge quantities, approvals and external identifiers | Trade chains, A/P and A/R credits and returns, receipt reversals, and configurable document UDFs and weighbridge exports. Site approvals and device protocols require representative examples. |
| Production and planning | BOMs, backflush, production variants, resource capacity, and material requirements | Standard and special orders, rejection, disassembly, by-products, WIP variance, open warehouse availability, dated multilevel MRP and day-level resource capacity. [Production workflows](contracts/purchasing-production-and-dispatch.md) |
| Finance and reporting | Inventory values, landed costs, taxes, currencies, periods, payments and aging | Four valuation methods, revaluation, landed costs, basic VAT and exchange rates, posting controls, local financial journals, cash and bank transfer applications, local-currency internal reconciliation, and historical aging. |

Native HANA and Windows COM verification need their respective runtimes.
Match the synthetic exports, weighbridge mappings, and enabled integrations
to Shaurya's actual contracts once representative samples are available.

Coverage should be recorded per input route and plant behavior. This lets one
scenario change a single setting while keeping its business records comparable.
The local suite checks the emulator. Shaurya-specific compatibility depends
on the interface, configuration, and fields they expose when access arrives.
