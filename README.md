# SAP Business One emulator

A standalone local emulator of a small SAP Business One Service Layer interface.
The first profile, `sl-v4-2405-poll`, targets an OData v4 subset of SAP Business
One 10.0 FP 2405. It supports an item purchase order followed by a partial
goods receipt, paged reads, document comment edits, and scoped reader and
writer sessions. Stores can receive, issue, return, and transfer stock, record
physical counts, and post their discrepancies. Dispatch supports multi-line
sales orders, deliveries, and A/R invoices. Multi-line purchasing covers
orders, goods receipts, vendor returns, A/P invoices, and A/P credits. Sales
and purchase orders can be invoiced directly. Sales, purchasing, standalone
stock movements, and transfers support fixed unit conversions. Standard
production orders copy a bill of materials, and standard and special orders
support manual issues, backflush, and by-products. Production also covers
rejection, disassembly, warehouse availability, material requirements, and
local capacity planning. Priced trade can use landed costs, effective VAT,
dated exchange rates, posting periods, payments, local-currency internal
reconciliation, and open-item aging.
A fresh instance starts with empty business collections.
Shaurya Cement site parity requires a reference comparison.

## Start locally

Requires Linux or macOS, Python 3.10+, and an `openssl` command that supports
`req -addext`. The emulator uses the Python standard library and local SQLite.

```sh
./b1emu init
./b1emu serve
```

The default endpoint is `https://127.0.0.1:50000/b1s/v2/`. Press Ctrl+C to stop
the server and retain its local state. Trust the server certificate at
`.b1emu/cert.pem` in the client. Retrieve the generated password from
`.b1emu/config.json`. The default company is `LOCAL` and username is `manager`.

Use `--state-dir` on both commands to run against a separate directory.
`serve --port 0` selects a free loopback port and prints the resulting URL.
Adjust the server page size with `--page-size`.

Create another local company account with `add-user`. The credentials are
stored in the same local configuration and take effect on the next startup.

```sh
./b1emu add-user --company LOCAL --username reader --role reader
```

Run these commands from another terminal with curl 7.76 or later.

```sh
python3 -c 'import json; c = json.load(open(".b1emu/config.json")); print(json.dumps(dict(CompanyDB=c["company"], UserName=c["username"], Password=c["password"])))' |
  curl --fail-with-body --cacert .b1emu/cert.pem -c .b1emu/cookies.txt \
    -H 'Content-Type: application/json' --data-binary @- \
    https://127.0.0.1:50000/b1s/v2/Login

curl --fail-with-body --cacert .b1emu/cert.pem -b .b1emu/cookies.txt \
  https://127.0.0.1:50000/b1s/v2/PurchaseOrders
```

## Optional profiles

Choose a single profile with `./b1emu serve --profile NAME`. Restarting the
same state directory under another profile retains its business records.

| Profile | Endpoint | Coverage |
| --- | --- | --- |
| `sl-v4-2405-poll` | `/b1s/v2/` | Default v4 business API |
| `sl-v3-legacy` | `/b1s/v1/` | FP 2405 v3 compatibility subset |
| `sl-v4-2405-sqlqueries` | `/b1s/v2/` | Two allowlisted, read-only named query templates |
| `sl-v4-2602-events` | `/b1s/v2/` | Opt-in, loopback webhook deliveries for business partner creation |

[Phase 4 contract](PHASE4.md) lists the exact query templates, permissions,
webhook subscription and handshake formats, and retry settings.
[Integration scenarios](INTEGRATION_SCENARIOS.md) covers file exports, weighbridge
fields, reporting databases, the Windows Automation bridge, and HTTPS deployment.
Enable [inventory valuation](INTEGRATION_SCENARIOS.md#inventory-valuation-and-journals)
before entering stock for a company that will use inventory journals or
nonperpetual valuation reports.

## Verify

```sh
./b1emu test
```

The acceptance suite uses its own temporary companies and TLS material and
removes them at teardown. It does not write to the ordinary instance.
[Phase 6 release manifest](PHASE6.md) lists verified capabilities and release limits.
[Reference compatibility](REFERENCE_COMPATIBILITY.md) describes the read-only comparison probe.
[Native client checks](INTEGRATION_SCENARIOS.md#native-client-checks) covers SQL Server, HANA, and the Windows DI API reference probe.
[Phase 1 contract](PHASE1.md) lists the baseline fields and workflow.
[Phase 2 contract](PHASE2.md) covers query syntax, account roles, and recovery.
[Phase 3 contract](PHASE3.md) covers stores transactions, counts, and reversals.
[Purchasing, production, and dispatch](PHASE5.md) describes the document and stock workflows.
