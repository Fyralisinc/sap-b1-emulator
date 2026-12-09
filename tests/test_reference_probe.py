"""Exercise the independent reference probe with disposable emulator records."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server


SCRIPT = CLI.parent / "scripts" / "check_service_layer.py"


class ReferenceProbeTest(unittest.TestCase):
    def test_reader_probe_checks_both_protocols_and_reports_a_fixture_mismatch(self):
        with TemporaryDirectory(prefix="b1emu-reference-") as temporary:
            directory = Path(temporary)
            state = directory / "state"
            reader_password = "reference-probe-test-password"
            commands = [
                [
                    CLI, "init", "--state-dir", state, "--company", CREDENTIALS["CompanyDB"],
                    "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"],
                ],
                [
                    CLI, "add-user", "--state-dir", state, "--company", CREDENTIALS["CompanyDB"],
                    "--username", "reference-reader", "--password", reader_password, "--role", "reader",
                ],
            ]
            for command in commands:
                subprocess.run(command, check=True, capture_output=True, timeout=15)
            environment = {
                **os.environ,
                "B1_PROBE_COMPANY": CREDENTIALS["CompanyDB"],
                "B1_PROBE_USER": "reference-reader",
                "B1_PROBE_PASSWORD": reader_password,
            }
            with running_server(state) as url:
                empty = subprocess.run(
                    [sys.executable, SCRIPT, "--url", url, "--ca", state / "cert.pem"],
                    env=environment, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(empty.returncode, 0, empty.stdout + empty.stderr)
                checks = json.loads(empty.stdout)["checks"]
                self.assertEqual(checks["filtered_paging"]["result"], "skip")
                self.assertEqual(checks["purchase_receipt"]["result"], "skip")
                writer = ServiceClient(url, state)

                def post(path, body, status=201):
                    actual, result, _ = writer.request(path, method="POST", payload=body)
                    self.assertEqual(actual, status)
                    return result

                post("Login", CREDENTIALS, 200)
                post("BusinessPartners", {"CardCode": "T1", "CardName": "Test vendor", "CardType": "cSupplier"})
                post("Warehouses", {"WarehouseCode": "W1", "WarehouseName": "Test warehouse"})
                post("Items", {"ItemCode": "I1", "ItemName": "Test item"})
                order = {"CardCode": "T1", "DocumentLines": [{"ItemCode": "I1", "WarehouseCode": "W1", "Quantity": 10}]}
                first = post("PurchaseOrders", order)["DocEntry"]
                post("PurchaseOrders", order)
                goods = {
                    "CardCode": "T1", "DocumentLines": [
                        {"BaseType": 22, "BaseEntry": first, "BaseLine": 0, "Quantity": 4},
                    ],
                }
                receipt = post("PurchaseDeliveryNotes", goods)["DocEntry"]

            fixture = {
                "po_entry": first, "receipt_entry": receipt, "po_line": 0, "receipt_line": 0,
                "po_quantity": 10, "open_quantity": 6, "receipt_quantity": 4, "warehouse_stock": 4,
            }
            fixture_path = directory / "fixture.json"
            fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
            reports = {}
            for profile, protocol in (("sl-v4-2405-poll", "v4"), ("sl-v3-legacy", "v3")):
                with self.subTest(profile=profile), running_server(state, profile=profile) as url:
                    command = [sys.executable, SCRIPT, "--url", url, "--ca", state / "cert.pem"]
                    result = subprocess.run(
                        [*command, "--fixture", fixture_path], env=environment,
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    report = json.loads(result.stdout)
                    reports[protocol] = report
                    self.assertEqual(report["protocol"], protocol)
                    self.assertEqual(set(report["checks"]), {
                        "missing_session", "login", "discovery_and_metadata",
                        "filtered_paging", "purchase_receipt", "logout", "logged_out_session",
                    })
                    self.assertEqual({check["result"] for check in report["checks"].values()}, {"pass"})
                    self.assertEqual(report["metadata"]["PurchaseOrders"]["line_fields"]["Quantity"], "Edm.Double")
                    self.assertNotIn(reader_password, result.stdout)
                    self.assertNotIn("Test vendor", result.stdout)
                    self.assertNotIn("SessionId", result.stdout)

                    if protocol == "v4":
                        wrong = directory / "wrong.json"
                        wrong.write_text(json.dumps({**fixture, "open_quantity": 5}), encoding="utf-8")
                        result = subprocess.run(
                            [*command, "--fixture", wrong], env=environment,
                            capture_output=True, text=True, timeout=15,
                        )
                        self.assertEqual(result.returncode, 1)
                        checks = json.loads(result.stdout)["checks"]
                        self.assertEqual(checks["purchase_receipt"]["result"], "fail")
                        self.assertEqual(checks["logged_out_session"]["result"], "pass")

            baseline = directory / "emulator.json"
            baseline.write_text(json.dumps(reports["v4"]), encoding="utf-8")
            comparison = {
                "different_version": (0, "match", {**reports["v4"], "service_version": "1000320"}),
                "skipped_fixture": (3, "incomplete", json.loads(empty.stdout)),
                "different_protocol": (1, "different", reports["v3"]),
            }
            changed = json.loads(baseline.read_text(encoding="utf-8"))
            changed["metadata"]["PurchaseOrders"]["line_fields"]["Quantity"] = "Edm.Decimal"
            comparison["different_field_type"] = (1, "different", changed)
            candidate = directory / "reference.json"
            for scenario, (exit_code, outcome, reference) in comparison.items():
                with self.subTest(comparison=scenario):
                    candidate.write_text(json.dumps(reference), encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, SCRIPT, "--compare", baseline, candidate],
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
                    compared = json.loads(result.stdout)
                    self.assertEqual(compared["outcome"], outcome)
                    if scenario == "different_field_type":
                        self.assertEqual(compared["metadata_differences"], {
                            "PurchaseOrders.line_fields.Quantity": {"emulator": "Edm.Double", "reference": "Edm.Decimal"},
                        })
                    if scenario == "skipped_fixture":
                        self.assertEqual(compared["checks"]["purchase_receipt"]["reference"], "skip")
