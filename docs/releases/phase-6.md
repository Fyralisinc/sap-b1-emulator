# Phase 6 release capability manifest

This page records the original Phase 6 acceptance run. The current workflows,
reporting contract, and interface checks are described in
[Integration scenarios](../integration-scenarios.md).

This release verifies the four local SAP Business One Service Layer profiles
listed below. SAP's published interfaces informed the entity names, wire
conventions, base-document links, and workflows. The validation suite runs against
the emulator. **Shaurya Cement parity remains unverified.** The profile names
identify compatibility targets. See the SAP references in [Phase 1](../contracts/purchasing-basics.md),
[Phase 3](../contracts/stores.md), [Phase 4](../contracts/service-layer-profiles.md), and [Phase 5](../contracts/purchasing-production-and-dispatch.md).

## Profile selection

Each `./b1emu serve --profile NAME` invocation serves one endpoint and profile.
All four expose the same 17 business collections. Restarting a state directory
under another profile preserves its business records and requires a fresh login.

| Profile | Root | Wire and feature coverage |
| --- | --- | --- |
| `sl-v4-2405-poll` | `/b1s/v2/` | Default. FP 2405-style OData v4 business reads and writes. |
| `sl-v3-legacy` | `/b1s/v1/` | FP 2405-style OData v3 subset over the same business operations. Includes v3 metadata namespaces and function imports, `DataServiceVersion: 3.0`, `odata.metadata`, `odata.nextLink`, and numeric error codes with a language and message object. |
| `sl-v4-2405-sqlqueries` | `/b1s/v2/` | V4 business API plus company-scoped `SQLQueries` definitions and execution for two published templates. |
| `sl-v4-2602-events` | `/b1s/v2/` | V4 business API plus company-gated subscription management, notifications, and loopback delivery for `BusinessPartners.Created`. |

V4 responses use `OData-Version: 4.0`, `@odata.context`, `@odata.nextLink`,
and string error codes and messages. Legacy response dates and times retain the
shared ISO string representation. Legacy coverage is defined by the listed wire
conventions and the [Phase 4 contract](../contracts/service-layer-profiles.md).

## Business API shared by all profiles

`POST Login` accepts `CompanyDB`, `UserName`, and `Password`. A successful
login returns a `B1SESSION` cookie and the session ID, version, and timeout.
The cookie authenticates `GET` on the service root and `$metadata`, business
requests, and `POST Logout`. Accounts and permissions are local. Readers can
discover and read business resources. Writers can also create, apply the listed
patches, and invoke the listed actions. Sessions are company-bound and expire
on logout, idle timeout, or process restart. The idle timeout defaults to 30
minutes and can be set with `--session-timeout-seconds`. An expired or missing
session returns 401 with code 301. A reader's business write returns 403.

Every set below supports collection `GET`, keyed `GET`, and writer collection
`POST`. Creation returns the entity with HTTP 201 and a `Location` header.
Keyed `PATCH` and bound `POST` actions are listed individually and return 204.
Invoke a bound action at `EntitySet(key)/Action` with an empty body or `{}`.
String keys use OData single quotes and doubled embedded apostrophes.
Numeric keys are positive Int32 document identities, with a local sequence per
company and entity. Display numbers are readable fields.

| Entity set | Key | Create or inventory behavior | Additional writer operations |
| --- | --- | --- | --- |
| `BusinessPartners` | `CardCode` | Supplier (`cSupplier`) or customer (`cCustomer`). | |
| `Warehouses` | `WarehouseCode` | Warehouse code and name. | |
| `Items` | `ItemCode` | Item code and name. Reads include on-hand quantities for every company warehouse. | |
| `PurchaseOrders` | `DocEntry` | One supplier item line. Open quantity tracks partial receipts. | `PATCH` nullable `Comments`. `POST Close` for an open PO. `POST Cancel` for an open, entirely unreceived PO. |
| `PurchaseDeliveryNotes` | `DocEntry` | One goods-receipt line based on a PO (`BaseType` 22, `BaseLine` 0). Adds stock and reduces the PO's open quantity atomically. | `PATCH` nullable `Comments`. `POST Cancel` reverses eligible receipts, retains the original, creates a linked cancellation document, and reopens the PO quantity when the PO was not manually closed. |
| `InventoryGenEntries` | `DocEntry` | Adds stock for one or more standalone lines, or receives output based on a released production order (`BaseType` 202, `BaseLine` omitted or `-1`). | |
| `InventoryGenExits` | `DocEntry` | Issues stock for one or more standalone lines, or issues components based on a released production order (`BaseType` 202, zero-based component `BaseLine`). | |
| `StockTransfers` | `DocEntry` | Moves one or more lines between distinct header warehouses in one transaction. | |
| `PurchaseReturns` | `DocEntry` | One vendor-return line based on a goods receipt (`BaseType` 20, `BaseLine` 0). Reduces stock and uses the uninvoiced, unreturned receipt quantity. | |
| `InventoryCountings` | `DocumentEntry` | Captures one item and warehouse, the book balance, and optional counted quantity. A counted zero differs from an uncounted line. | `POST Close` closes an open count without posting. |
| `InventoryPostings` | `DocumentEntry` | Posts the stored variance of an open, counted line (`BaseType` 1470000065, `BaseLine` 1) and closes the count atomically. | |
| `Orders` | `DocEntry` | One customer item line. Partial deliveries consume its open quantity. | |
| `DeliveryNotes` | `DocEntry` | One customer shipment line based on a sales order (`BaseType` 17, `BaseLine` 0). Reduces stock. | |
| `Invoices` | `DocEntry` | One A/R line. A copy from delivery (`BaseType` 15, `BaseLine` 0) uses remaining delivery quantity. A direct item invoice reduces stock. | |
| `PurchaseInvoices` | `DocEntry` | One A/P line. A copy from a goods receipt (`BaseType` 20, `BaseLine` 0) shares its remaining copy quantity with returns. A direct item invoice adds stock. | |
| `PurchaseCreditNotes` | `DocEntry` | One A/P credit line based on a purchase invoice (`BaseType` 18, `BaseLine` 0). Requires `WithoutInventoryMovement` `tYES` and uses remaining creditable quantity. | |
| `ProductionOrders` | `AbsoluteEntry` | Special orders (`bopotSpecial`) with explicit manual components (`im_Manual`). Linked issues and receipts update issued and completed quantities as well as stock. | `PATCH ProductionOrderStatus` releases a planned order (`boposReleased` or `R`) or closes a released order (`boposClosed`). |

Linked invoices and quantity-only A/P credits are stock-neutral. Purchase
returns leave PO open quantity as recorded. A goods receipt with returns or
linked invoices, or with insufficient stock to reverse it, is ineligible for
cancellation. A stock movement on the counted item and warehouse makes a saved
count stale even if the balance later returns to the captured value. The
posting transaction checks outbound stock and linked copy limits. Quantity
inputs accept JSON numbers and decimal strings up to 999999999.999999, with at
most six fractional places and one inventory unit per item. State uses
fixed-point arithmetic and JSON reads can round large fractional balances.
See the exact payloads and local rules in [Phase 1](../contracts/purchasing-basics.md),
[Phase 3](../contracts/stores.md), and [Phase 5](../contracts/purchasing-production-and-dispatch.md).

## Query and polling limits

- Business collection `GET` supports `$select`, `$filter`, `$orderby`, `$skip`,
  and `$top`. Keyed `GET` supports `$select` only. Projection covers documented
  top-level fields, including line collections. Filtering and sorting cover
  documented scalar fields. Filters use the typed comparison operators `eq`,
  `ne`, `gt`, `ge`, `lt`, and `le`, with `and`, `or`, and parentheses. Strings
  are case-sensitive. See [Phase 2](../contracts/queries-and-sessions.md) for literal and ordering rules.
- The default page size is 20 (`--page-size`). A standalone
  `Prefer: odata.maxpagesize=N` header overrides it per request, including on
  continuations. Zero turns off server paging. Follow the supplied next link.
  Pagination reads live company data, with key order as the default and a key
  tie-breaker for explicit order. An overlapping modification read or later
  key scan can reconcile changes after backfill. Update timestamps use UTC at
  one-second resolution where exposed. Earlier migrated documents may have
  null timestamps. See [Phase 2](../contracts/queries-and-sessions.md).
- V3 adds collection `$inlinecount=allpages` or `none`, with a string
  `odata.count` for `allpages` after filtering and before skip/top. It accepts
  quoted ISO date/time and `datetime'YYYY-MM-DD'` date literals in filters.
  See [Phase 4](../contracts/service-layer-profiles.md).

## Optional APIs

### Named queries

`SQLQueries` permits collection `GET` and `POST`, keyed `GET`, `PATCH`, and
`DELETE`, and `GET` or `POST SQLQueries('code')/List`. `SqlName` and `SqlText`
are the mutable definition fields. Writers can manage definitions and run them.
A reader provisioned with `add-user --sql-query-execute` can read definitions
and execute them. All other readers receive 403 for this namespace. Collection
definition reads and `GET List` page with `$skip`. For the PO template supply
the required signed Int32 `minEntry` to `GET List` as a query parameter or to
`POST List` as `{"ParamList":"minEntry=1"}`. Follow the returned next link
with `GET` for additional results.

```sql
SELECT DocEntry, DocNum, CardCode FROM OPOR WHERE DocEntry >= :minEntry ORDER BY DocEntry
SELECT ItemCode, ItemName FROM OITM ORDER BY ItemCode
```

The emulator matches the two templates and evaluates them against company-scoped
business reads. SQL joins, arbitrary expressions, and database drivers are
outside the scope. [Phase 4 contract](../contracts/service-layer-profiles.md)

### Webhooks

An events-profile writer can read `CompanyService_GetAdminInfo` with `GET` and
toggle delivery with `POST CompanyService_UpdateAdminInfo` and
`{"AdminInfo":{"EnableWebhook":"tYES"}}` or `tNO`. Webhooks start disabled
per company. With the setting enabled, writers can read
`EventSubscriptionsService_GetEventCatalog` with `GET`, use `GET` and `POST` on
`EventSubscriptions`, keyed `GET`, `PATCH`, and `DELETE` on subscriptions, and
collection and keyed `GET` on `EventNotifications`. Subscription keys use
`WebhookID` and notification keys use `EventID`. Subscription patches update
`WebhookURL`. Both read collections support the common v4 query subset and
keyed `$select`. Readers receive 403 on these routes.

The catalog contains `BusinessPartners.Created` (object type 2), for both
customers and suppliers. Capture occurs on commit while the events profile and
the company setting are active. Callbacks use HTTP on literal loopback IPs with
`AuthenticationType` `None` and a one-event CloudEvents 1.0 JSON array. If
configured, handshake uses a GET with `X-B1-Webhook-Token` and expects HTTP 200
with the token in the JSON `Challenge` field. The three keyed `POST` actions
are `Handshake`, `Replay`, and `Resume`. `Replay` and `Resume` require an
inactive subscription. `Handshake` and `Replay` require a configured handshake.
`Replay` redelivers eligible events and pauses ordinary delivery while it runs.
`Resume` skips events missed during inactivity.

Retries preserve the event ID and delivery state across restart. Defaults are
2 seconds for initial retry delay, 3 additional attempts, 10 seconds for the
callback timeout, 24 hours for delivery TTL, and 30 days for retention. Retention
must be at least TTL. Polling remains available to reconcile expired events.
The full request formats and `--event-*` flags are in [Phase 4](../contracts/service-layer-profiles.md).

## Fidelity, release limits, and data policy

- SAP conventions represented here include the two Service Layer roots, cookie
  sessions, OData discovery and paging, common object and field names, and the
  documented base-line links and inventory effects. The emulator defines its
  own account roles, error text and validation, document numbering, paging,
  count cutoff, and event delivery policy. Production and trade model quantities
  and links using the behavior above.
- Full OData and Service Layer access are out of scope, including `$batch`,
  `$expand`, v4 `$count`, nested query functions, ETags and revision history,
  general-purpose document edits and cancellations, and endpoints for SAP GUI,
  DI API, or database clients. Creates are non-idempotent. Reconcile a lost
  receipt response by reading the committed documents and stock.
- Business scenarios outside this release include financial postings, pricing,
  taxes, costing, payments, reservation or available-to-promise quantities,
  multi-line purchasing and sales documents, configurable numbering series,
  multiple units of measure, bins, batch and serial tracking, site-specific
  inventory cutoff rules, BOMs, backflush, and by-products. Events are limited
  to the published catalog entry, local callbacks, and the FP 2602 subset.
- A fresh `init` generates local account configuration and TLS files. First
  serve creates the empty SQLite schema. Business records, named query
  definitions, subscriptions, and events are never seeded. Test fixtures run
  in temporary state directories and are removed by the suite. Any future
  population of the regular instance requires separate authorization.
- Shaurya validation needs authorized evidence for the deployed version and
  database platform, enabled interfaces and permissions, client-visible
  metadata and payloads, and representative purchasing, stock, production,
  and dispatch rules under the plant's settings. Local acceptance verifies the
  listed subset without accessing Shaurya systems or data.

## Local acceptance evidence

The release check passed all 21 tests with `./b1emu test` in a clean temporary
source snapshot using Linux, Python 3.12.3, SQLite 3.45.1, and OpenSSL 3.0.13.
The network namespace enabled only loopback. The suite uses disposable HTTPS
servers and webhook receivers and leaves no regular instance state or database.

| Capability | Test evidence |
| --- | --- |
| Discovery lists all 17 business sets, fresh collections are empty, and a partial GRPO and invalid base line leave the expected PO and stock state through restart | [`test_purchase_receipt_persists_over_restart`](../../tests/test_phase1.py#L196) |
| Projection, filters, order, pages, legacy database reads, backfill, sessions, roles, company isolation, and competing receipts | [`test_phase2.py`](../../tests/test_phase2.py) |
| Stock moves and rollbacks, vendor returns, physical counts, stale cutoff, and PO, receipt, and count actions | [`test_phase3.py`](../../tests/test_phase3.py) |
| V3 envelopes and namespaces, inline counts and continuations, actions, and persisted state across a profile switch | [`test_legacy_protocol_and_shared_state`](../../tests/test_phase4.py#L171) |
| SQL definitions, both templates, continuations, permissions, and company scope | [`test_sql_templates_paging_permissions_and_company_isolation`](../../tests/test_phase4.py#L223) |
| Webhook handshake, delivery retries, restart, replay and resume, ordinary delivery pause, TTL and retention, and polling fallback | [`test_phase4.py`](../../tests/test_phase4.py) |
| Linked purchasing and dispatch, direct invoices and credit limits, manual production and stock effects, rejected writes, permissions, and restart | [`test_phase5.py`](../../tests/test_phase5.py) |
