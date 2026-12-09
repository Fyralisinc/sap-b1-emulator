# SAP Business One reference compatibility

Phase 6 established that the local profiles pass their declared contracts.
The reference check adds an independent comparison for client behavior. Its
first scenario is an open purchase order and a known partial goods receipt.
The probe has passed on the local OData v3 and v4 profiles. Use it for
additional validation if access to a real SAP test system becomes available.
Synthetic-data testing can proceed against the declared emulator profiles
once population is approved.

## Run the read-only probe

Use an approved Service Layer URL, its trusted certificate chain, and a
company account with permission to read purchase orders, purchase receipts,
and items. Run the client from a machine that can reach the endpoint.
The probe requires Python's standard library. It verifies TLS, uses a cookie
jar, and follows the server's continuation link within the configured service
root. It connects directly and refuses redirects. Business calls are GET
requests. Login and logout manage its own session.

Set `B1_PROBE_COMPANY` and `B1_PROBE_USER` in the environment. The command
prompts for the password, or reads it from `B1_PROBE_PASSWORD` if supplied.
Use `--ca` for a private CA bundle. System trust is the default.

```sh
python3 scripts/check_service_layer.py --url https://approved-host.example/b1s/v2/ \
  --ca /path/to/reference-ca.pem --fixture /path/to/reference-fixture.json
```

Use a fixture with a known partial receipt and warehouse balance. A stable
sandbox makes it possible to compare quantities without overlapping business
activity. This sample illustrates the schema. Use the approved test company's
actual fixture keys and independently known expectations.

```json
{
  "po_entry": 1,
  "receipt_entry": 1,
  "po_line": 0,
  "receipt_line": 0,
  "po_quantity": 10,
  "open_quantity": 6,
  "receipt_quantity": 4,
  "warehouse_stock": 4
}
```

The report contains check results, selected EDM field types, and the service
version when the response supplies it as digits. It omits endpoint addresses,
login details, session IDs, document identifiers, and observed business values.
A failed check exits with code 1. Invalid input exits with code 2. A skipped
check is visible in the report and is not evidence that the behavior passed.
Without a fixture the purchase receipt check is skipped. Paging needs at
least two visible purchase orders and a server-issued continuation.

The probe checks a bounded page sequence, the selected metadata, the existing PO/receipt
link, open quantity, stock, and invalidation of the original session cookie
on logout. It checks read permission under the supplied account. Write,
inactivity expiry, cross-company permissions, historical reconciliation
during writes, and native webhook comparisons need separate approved tests.
[SAP Service Layer guide, sections 3.1 and 3.6](https://help.sap.com/doc/fc2f5477516c404c8bf9ad1315a17238/10.0/en-US/Working_with_SAP_Business_One_Service_Layer.pdf)
· [SAP API reference](https://help.sap.com/doc/056f69366b5345a386bb8149f1700c19/10.0/en-US/Service%20Layer%20API%20Reference.html)

## Compare two runs

Save the probe's JSON output separately for the emulator and the authorized
reference. Use the same OData protocol and independent fixture expectations
for each environment. The comparison runs offline.

```sh
python3 scripts/check_service_layer.py --compare emulator.json reference.json
```

| Exit | Result |
| --- | --- |
| 0 | Every required check passed on both sides and the captured EDM types agree. |
| 1 | A check failed, the selected protocols differ, or the captured types disagree. |
| 2 | One of the report files is unreadable or invalid. |
| 3 | Required evidence was skipped or absent. |

The comparison shows report versions, check outcomes, and field differences.
Build numbers provide context and can differ. A match covers these probe
checks. Record the reference build, engine, deployment path, and role next
to the saved report to identify which client configuration the result covers.

## Evidence for real SAP compatibility claims

| Reference scenario | Evidence for acceptance |
| --- | --- |
| Current v4 Service Layer | Exact build, engine and access configuration. Run the read probe, then compare a controlled sandbox receipt, session restrictions, and backfill under change. |
| Legacy v3 access | Run the same check on the exposed v3 route when the deployment supports it. Compare EDM types, date and time formats, numeric error codes, and continuation syntax. |
| HANA and SQL Server | The [native reporting checks](integration-scenarios.md#native-client-checks) exercise the emulator's SQL exports on each engine. For Service Layer comparisons, record the database engine and run the same read probe against each reference in scope. |
| Windows DI API | Run the [Windows reference probe](integration-scenarios.md#windows-di-api-reference-probe) with a matching COM runtime and existing test documents. Record which lookups ran and the company database version. |
| On-premises private and partner-hosted access | Run from the intended client network. Record the route, trust chain, authentication, and exposed interfaces. Exercises requiring a callback need the actual callback path. |
| SQLQueries and native webhooks | Check the permitted query and role with the exact build. For events, compare the company catalog and an approved sandbox delivery, retry, and replay. These checks are separate from the purchase probe. |
| Shaurya-specific workflows | Compare approved samples and settings for stores, counts, posting, returns, and production. Native database clients, DI API, and partner exports each require their own authorized reference when selected. |

Use any observed mismatches to refine the declared profiles and add regression
tests. Claims about a specific SAP configuration require evidence from that
configuration. Population is a separately approved stage.
