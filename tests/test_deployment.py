"""Exercise a gateway URL with a different loopback binding and TLS identity."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server


class DeploymentTest(unittest.TestCase):
    def test_custom_gateway_preserves_session_scope_links_and_tls(self):
        with TemporaryDirectory(prefix="b1emu-gateway-") as temporary:
            state = Path(temporary) / "state"
            subprocess.run([
                CLI, "init", "--state-dir", state, "--company", CREDENTIALS["CompanyDB"],
                "--username", CREDENTIALS["UserName"], "--password", CREDENTIALS["Password"],
            ], check=True, capture_output=True, timeout=15)
            cert = Path(temporary) / "gateway.pem"
            key = Path(temporary) / "gateway-key.pem"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=127.0.0.2", "-addext", "subjectAltName=IP:127.0.0.2",
                "-keyout", key, "-out", cert,
            ], check=True, capture_output=True, timeout=15)
            args = ("--listen", "127.0.0.2", "--path-prefix", "/gateway/company",
                    "--tls-cert", cert, "--tls-key", key)
            with running_server(state, page_size=1, serve_args=args) as url:
                self.assertTrue(url.startswith("https://127.0.0.2:"))
                self.assertTrue(url.endswith("/gateway/company/b1s/v2/"))
                wrong_certificate = ServiceClient(url, state)
                with self.assertRaisesRegex(OSError, "CERTIFICATE_VERIFY_FAILED"):
                    wrong_certificate.request("Items")
                client = ServiceClient(url, state, cafile=cert)
                self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
                self.assertEqual(next(iter(client.cookies)).path, "/gateway/company/b1s/v2/")
                self.assertEqual(client.request("/b1s/v2/Items")[0], 404)
                for code in ("I1", "I2"):
                    status, _, headers = client.request(
                        "Items", method="POST", payload={"ItemCode": code, "ItemName": code},
                    )
                    self.assertEqual(status, 201)
                    self.assertEqual(headers["Location"], f"/gateway/company/b1s/v2/Items('{code}')")
                status, body, _ = client.request("Items?$select=ItemCode")
                self.assertEqual(status, 200)
                self.assertEqual(body["value"], [{"ItemCode": "I1"}])
                self.assertTrue(body["@odata.nextLink"].startswith("/gateway/company/b1s/v2/"))
                status, second, _ = client.request(body["@odata.nextLink"])
                self.assertEqual(status, 200)
                self.assertEqual(second["value"], [{"ItemCode": "I2"}])
