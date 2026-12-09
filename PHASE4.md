# Phase 4 optional interface profiles

All profiles use the existing local business state. Each invocation selects one
wire profile. The default stays `sl-v4-2405-poll`. Initialization creates no
business data, named queries, subscriptions, or events.

The scope follows the published Service Layer behavior for OData, named
queries, and FP 2602 events. Deployment settings and Shaurya-specific
compatibility need reference evidence. [SAP Service Layer guide](https://help.sap.com/doc/fc2f5477516c404c8bf9ad1315a17238/10.0/en-US/Working_with_SAP_Business_One_Service_Layer.pdf)
· [FP 2602 API changes](https://help.sap.com/doc/25b17ff712de4af99c129dd18da0f051/10.0/en-US/10.0_FP2602_VS_SP2511.html)

| Profile | Surface |
| --- | --- |
| `sl-v4-2405-poll` | Existing OData v4 surface at `/b1s/v2/` |
| `sl-v3-legacy` | FP 2405 backward-compatible subset at `/b1s/v1/` |
| `sl-v4-2405-sqlqueries` | Existing v4 surface plus restricted SQLQueries |
| `sl-v4-2602-events` | Existing v4 surface plus a company-gated webhook subset |

## OData v3

Reuse business operations and state. Use v3 metadata namespaces and
FunctionImport declarations, `DataServiceVersion: 3.0`, `odata.metadata`,
`odata.nextLink`, and the SAP v3 error shape with numeric code and
`message: {lang: "en-us", value: text}`. Key and response locations use
`/b1s/v1/`. Support `$inlinecount=allpages` / `none` for collections
and string `odata.count` for allpages after filtering and before skip/top.
Accept quoted ISO date/time literals and the v3
`datetime'YYYY-MM-DD'` date literal. Other Phase 2 query forms keep their
meaning. Compatibility targets FP 2405's v3 subset.

## Named SQLQueries

Writer manages named queries and can execute them. Reader may execute and
read definitions only if provisioned using `add-user --sql-query-execute`.
The entire namespace denies other users. Definitions and results are company
scoped. Support collection GET/POST, keyed GET/PATCH/DELETE, and
GET/POST `SQLQueries('code')/List`. Definition bodies use `SqlCode`,
`SqlName`, and `SqlText`, with only SqlName and SqlText mutable. Return
`ParamList`, `CreateDate`, and `UpdateDate` with definitions.
POST List accepts the SAP-style `{"ParamList":"minEntry=1"}`. GET List
accepts `?minEntry=1`; continue with issued v4 next links and `$skip`.
Publish the exact allowlisted templates before executing any request.

- `SELECT DocEntry, DocNum, CardCode FROM OPOR WHERE DocEntry >= :minEntry ORDER BY DocEntry`
- `SELECT ItemCode, ItemName FROM OITM ORDER BY ItemCode`

The emulator matches these templates with harmless whitespace/case or
identifier quoting variations and evaluates through existing state reads.
It executes no supplied SQL on the local database. SQL joins, arbitrary
expressions, SQL dialect probing, and native drivers are outside this profile.

## FP 2602 webhooks

Start disabled per company. Writers enable via
`POST CompanyService_UpdateAdminInfo` with `{"AdminInfo":{"EnableWebhook":"tYES"}}`
or disable with tNO. `GET CompanyService_GetAdminInfo` returns
`{"EnableWebhook":"tYES"|"tNO"}`. Writer manages subscriptions and reads
the notification log. Reader access is denied. Support catalog GET via
`EventSubscriptionsService_GetEventCatalog`, using the documented
`BusinessPartners.Created` pair only, object type 2. Support collection
GET/POST, keyed GET/PATCH/DELETE for `EventSubscriptions`, and keyed and
collection GET for `EventNotifications`. Registration accepts `WebhookID`,
`WebhookURL`, `AuthenticationType:"None"`, `Handshake:"tYES"|"tNO"`,
and `EventCollection:[{"BusinessObject":"BusinessPartners","TransactionType":"Created"}]`.
PATCH allows updating WebhookURL and should preserve progress. Local callbacks
are HTTP on literal loopback (no redirects). Handshake GET uses
`X-B1-Webhook-Token`. The receiver returns HTTP 200 with a JSON body
`{"Challenge":"<token>"}`. Creation and Resume perform the handshake
automatically when enabled. Support
manual POST `Handshake`, `Replay`, and `Resume` on keyed subscriptions.
Replay requires Inactive and handshake configured; replay begins after the
last successful delivery and uses retained events still eligible by TTL.
The messenger pauses ordinary deliveries while replay is active, including
between retry attempts. Resume skips events missed during inactivity.

Callback payload is a one-event CloudEvents 1.0 JSON array. Send stable id,
source `/default/sap.b1/<CompanyDB>`, type `sap.b1.BusinessPartners.Created.v1`,
subject (CardCode), time UTC, content type, and `data:{"CardCode":...}`.
Capture in the same SQLite transaction as a supported committed business write.
No event for a pre-enable record, rejected mutation, or uncovered object.
Retry transient failures with exponential backoff and a stable ID. Retain
delivery state across restart. Replay only supported, retained events.
Configure retries locally:
`--event-retry-seconds` (2), `--event-retry-count` (3 extra attempts),
`--event-timeout-seconds` (10), `--event-ttl-seconds` (86400),
`--event-retention-seconds` (2592000). Retention must be at least TTL.
Expired delivery is reconciled using polling. One-event batches,
loopback/plain HTTP with no authentication, and local management roles are
profile limits. FP 2608 extensions are excluded.

## Local implementation

The legacy metadata adapter is in `legacy.py`. The optional SQL and webhook
surfaces are in `sql_queries.py` and `webhooks.py`.
Extension handlers are `dispatch(handler, session, segment, query)` and
return True when the route was handled, False when unknown. Handler exposes
`self.root`, `self.metadata_url`, `self.server.store`, method in
`self.command`, `_send_json(status, obj, headers=...)`,
`_send(status, body=b"", headers=...)`, `_json_body(optional=False)`,
`_require_method(*allowed)`, and `_preferred_page_size()` (None for default).
Use `StateError(status, code, message)` for errors. Session has company, role,
and sql_execute. Agents can use `with store._transaction(write=True) as db`
for extension persistence. Modules expose `SCHEMA` and metadata fragments or
an equivalent metadata interface agreed with the coordinator.

The webhook module exposes `record_event(db, company, card_code)` and
`Messenger(store, *, retry_seconds, retry_count, timeout_seconds, ttl_seconds,
retention_seconds)` with `start()` and `close()`. Coordinator starts it
only in the events profile. HTTP handlers can access `handler.server.messenger`.
The business transaction calls capture on BusinessPartners POST. Tests exercise
optional profiles as local HTTPS clients, verify recovery using loopback,
and remove every test directory and receiver on completion.
