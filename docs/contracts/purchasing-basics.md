# Phase 1 contract

Profile `sl-v4-2405-poll` is an independently authored SAP Business One 10.0 FP
2405 OData v4 subset. SAP's [Service Layer API reference](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html),
[Service Layer guide](https://help.sap.com/doc/fc2f5477516c404c8bf9ad1315a17238/10.0/en-US/Working_with_SAP_Business_One_Service_Layer.pdf)
and [Document Lines SDK reference](https://help.sap.com/doc/089315d8d0f8475a9fc84fb919b501a3/10.0/en-US/SDKHelp/SAPbobsCOM~Document_Lines_members.html)
guide this contract. Local validations, error text, document sequences, and minimal
schemas are emulator choices without an FP 2405 reference comparison.
This document describes the original single-line release. The [current
purchasing contract](purchasing-production-and-dispatch.md#purchasing-and-sales) includes multi-line orders
and receipts.

## Public HTTPS surface

Root `/b1s/v2/`, XML `$metadata`, `POST Login` and `POST Logout`.
Login uses `CompanyDB`, `UserName`, and `Password`. It returns HTTP 200,
`SessionId`, `Version`, and `SessionTimeout` (minutes), and issues a
`B1SESSION` cookie. Logout returns 204 and invalidates the session. Business
resources and discovery require authentication. An invalid session returns 401
with code `"301"`. Sessions do not survive process restart.

The five entity sets below support collection GET, keyed GET, and collection POST.
POST returns 201 with the new entity and `Location`. Collection GET wraps rows
in `value`. Keys use quoted OData strings or unquoted integers. Unsupported
methods, fields, or query options fail visibly. No collection paging, PATCH,
cancellations, or webhooks in Phase 1.

| Set | Create body | Read fields and key |
| --- | --- | --- |
| BusinessPartners | CardCode, CardName, CardType (cSupplier) | Same fields, key CardCode |
| Warehouses | WarehouseCode, WarehouseName | Same fields, key WarehouseCode |
| Items | ItemCode, ItemName | Same fields, key ItemCode, ItemWarehouseInfoCollection with WarehouseCode and InStock |
| PurchaseOrders | CardCode, optional DocDate (ISO calendar date, default current UTC date), DocumentLines containing one ItemCode, WarehouseCode, and Quantity | Key DocEntry, DocNum, CardCode, DocDate, DocumentStatus, DocumentLines with LineNum, ItemCode, WarehouseCode, Quantity, RemainingOpenQuantity, LineStatus |
| PurchaseDeliveryNotes | CardCode, optional DocDate, DocumentLines containing one BaseType (22), BaseEntry, BaseLine (0), and Quantity | Key DocEntry, DocNum, CardCode, DocDate, DocumentStatus, DocumentLines with LineNum, BaseType, BaseEntry, BaseLine, ItemCode, WarehouseCode, Quantity |

Orders and lines use `bost_Open` and `bost_Close`. Receipts expose
`bost_Open` in this slice. Receipt item and warehouse come from the base line.
Positive quantities up to 999999999.999999 with at most six fractional digits
accept JSON numbers or decimal strings and use exact fixed-point arithmetic
in state. Read quantities are JSON numbers using double precision. Large
fractional cumulative balances can round in the response. One inventory unit
per item.
An item lists all company warehouses, including zero balances. Ordering rows by
key is an emulator choice. Document identities are company and entity scoped.
Posting a valid receipt atomically inserts the receipt, reduces PO open quantity,
and increases warehouse on-hand. Reject unknown/closed bases, wrong vendor,
and quantities greater than the open balance. The PO and its line close at zero.

V4 errors use `{"error":{"code":"<string>","message":"<string>"}}`.
State supplies local categories for validation, missing resource, and
duplicate key. HTTP maps them to 400, 404, and 409 respectively. Invalid
receipt bases are validation errors. Method rejection uses 405.

## Internal integration

`b1emu_lib.state.Store(db_path)` initializes persistent SQLite state.
`store.create(company, entity, payload)`, `store.get(company, entity, key)`,
and `store.list(company, entity)` return JSON-ready dictionaries or a list.
`StateError(status, code, message)` exposes those three attributes.
HTTP parses fractional JSON inputs with Decimal. State also accepts int,
float, and decimal strings where quantities are supported.

`b1emu_lib.service.make_server(host, port, store, *, company, username,
password)` returns a threaded HTTP server. CLI configures TLS before calling
`serve_forever`. Listen on loopback using port 50000 by default. Port 0 is
supported and prints the actual HTTPS URL on a flushed stdout line starting
with `https://`. CLI syntax is `./b1emu init --state-dir DIR [--company NAME]
[--username NAME] [--password PASSWORD]`, then `./b1emu serve --state-dir DIR
[--port PORT] [--profile sl-v4-2405-poll]`. Defaults use company LOCAL and
username manager. Init generates a password by default and writes `cert.pem`
as the local TLS trust file. `./b1emu test` runs the offline acceptance suite.

## Acceptance

On a disposable state directory using a trusted local HTTPS connection, verify
empty collections, log in, create one vendor, item, and warehouse, post a PO
for 10, read zero stock and 10 open, then post a receipt for 4 against that
line. Read the receipt link, original PO quantity 10 with 6 open, and stock 4.
Reject an invalid base line without adding a receipt or changing quantities.
Restart with the same state directory, log in again, and verify all persisted
facts. Test cleanup removes the temporary directory. Ordinary initialization
creates configuration, credentials, and TLS material only.

Phase 1 excludes site parity, accounting, tax, costs, alternate interfaces,
production, and seeded data. A later population phase needs separate approval.
