# Phase 2 contract

This extends the `sl-v4-2405-poll` profile in [Phase 1](purchasing-basics.md). The
ordinary instance starts with empty business collections. Tests create their
own records and state directory. SAP's [Service Layer guide, sections 3.1–3.6](https://help.sap.com/doc/fc2f5477516c404c8bf9ad1315a17238/10.0/en-US/Working_with_SAP_Business_One_Service_Layer.pdf)
and [API reference](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html)
define the target. Page transitions, authorization policy, and modification
timestamps below describe the emulator profile.

- All five sets support collection `$filter`, `$orderby`, `$select`,
  `$skip`, and `$top`. Keyed GET supports `$select`. Top-level collection
  properties are selectable. Only documented scalar fields are filterable
  and sortable. Operators are `eq ne gt ge lt le`, `and or`, and grouping.
  Strings use doubled single quotes. Integers, ISO calendar dates and
  times, and `null` comparisons are typed. Unsupported forms return 400.
  Strings are case-sensitive. Ordered comparisons against null are false.
  Sorting puts nulls first ascending and last descending. Explicit ordering
  has a stable unique key tie-breaker. Default order is key ascending.
  Page size defaults to 20 and can be configured locally. A collection GET
  can override it with a standalone `Prefer: odata.maxpagesize=N` header
  (resend it on continuations). Size zero disables server paging.
  Server-issued `@odata.nextLink` preserves the query and advances `$skip`,
  decrementing a specified `$top`. Pages are live reads. The local query
  layer materializes a company's collection before filtering and paging.
- `PurchaseOrders` and `PurchaseDeliveryNotes` expose nullable `Comments`,
  `UpdateDate` (`YYYY-MM-DD`), and `UpdateTime` (`HH:MM:SS`) in UTC at
  one-second resolution. New documents get an update date and time.
  Receipt posting also updates the base PO's timestamp. Older databases
  migrate automatically. Legacy documents with no known update time keep
  null date/time until edited, and can be found with a key scan.
- A keyed PATCH on either document set accepts exactly `{"Comments": string
  or null}` and returns 204. It updates the modification fields and does
  not change document links, posting dates, or quantities. Failed writes
  leave state unchanged.
- Each login is bound to the company and role used at login. The default
  account is a writer. A reader can discover and GET business resources.
  POST or PATCH of a business resource with a reader's session returns
  403 with `"FORBIDDEN"`. Login/logout are allowed for both roles. An idle
  session returns 401 with `"301"`. Sessions are in memory and are discarded
  on restart. A company absent from local config cannot authenticate.
- The local CLI adds accounts with `./b1emu add-user --state-dir DIR --company
  NAME --username NAME --role reader|writer [--password PASSWORD]`.
  New configuration applies on next startup. `serve --page-size N` and
  `--session-timeout-seconds N` allow deterministic local testing of small
  pages and expiry. Login reports timeout in whole minutes rounded up.
  Business API does not expose account configuration, time or fault controls.

## Internal boundaries

State implements `Store.patch(company, entity, key, payload)` (returns None)
and reads/writes the added document fields. Metadata uses `Edm.Date` and
`Edm.TimeOfDay` for modification fields. The HTTP module imports
`QueryError` and `apply_query` from `.query`.
`apply_query(entity, query, rows, *, page_size=20, keyed=False)` accepts
a raw URL query string and a list of records, or a record dict with
`keyed=True`. Returns `(result, next_query)`, where `next_query` is a raw
encoded query string or None. QueryError's text goes in the 400 envelope.
HTTP builds the next link from the entity path and returned query. Existing
queries on discovery, login or writes stay unsupported.

HTTP factory keeps the Phase 1 keyword credentials and adds optional
`users` (list of dicts with company, username, password, role),
`page_size=20`, and `session_timeout_seconds=1800`.

## Acceptance

The offline client follows next links, tests typed query and errors, confirms
wrong credentials, missing/ambiguous display-number search, authorization and
company isolation, and proves session expiry and restart. The backfill client
scans an initial immutable key range and reconciles after intervening
insertion, old-document comments edit, and PO closure. It deduplicates by
company/entity/key and compares an overlapping modification read or subsequent
key reconciliation with final state. Two edits within one second may collapse
into one observation. Revision history and ETags are outside this profile.
The ambiguity case uses the same display number in two companies. Multiple
numbering series within one company are outside the current profile.

To backfill documents, capture the largest `DocEntry` for the company and
entity. Follow the server's links for that key range ordered by `DocEntry`.
Use an overlapping modification read after the scan to collect new and
updated rows. Merge by company, entity, and `DocEntry`. A key-based
reconciliation also covers legacy rows with unknown timestamps. Filters
such as open status can lose rows between live pages when the status changes.

A lost receipt response is modeled by discarding the response body and finding
the committed receipt and base quantities through independent reads. Do not
blindly retry a non-idempotent receipt. Two concurrent receipts competing for
the same open quantity produce one success and one rejected over-receipt.
