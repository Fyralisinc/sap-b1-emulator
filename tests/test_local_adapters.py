"""Disposable acceptance checks for the DI bridge and plant-specific export profiles."""

import csv
import json
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
from xml.etree import ElementTree
from zipfile import ZipFile

from b1emu_lib.di_bridge import Company, DiError
from b1emu_lib.state import Store
from test_phase1 import CLI, CREDENTIALS, ServiceClient, running_server

COMPANY = CREDENTIALS["CompanyDB"]


class LocalAdapters(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="b1emu-adapters-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.run_cli("init", "--company", COMPANY, "--username", CREDENTIALS["UserName"],
                     "--password", CREDENTIALS["Password"])
        with closing(Store(self.state / "state.sqlite3")) as store:
            store.create(COMPANY, "BusinessPartners", {"CardCode": "C'1", "CardName": "Buyer", "CardType": "cCustomer"})
            store.create(COMPANY, "Items", {"ItemCode": "CEM", "ItemName": "Cement"})
            store.create(COMPANY, "Warehouses", {"WarehouseCode": "D", "WarehouseName": "Dispatch"})
            store.create(COMPANY, "InventoryGenEntries", {"DocumentLines": [
                {"ItemCode": "CEM", "WarehouseCode": "D", "Quantity": 10},
            ]})

    def run_cli(self, command, *args):
        return subprocess.run([CLI, command, "--state-dir", self.state, *args], check=True,
                              capture_output=True, timeout=20)

    def test_di_bridge_reads_documents_and_read_only_recordsets(self):
        self.run_cli("export", "--format", "sqlite", "--output", self.root / "report.sqlite")
        settings = self.root / "B1Emu"
        settings.mkdir()
        (settings / "di-bridge.json").write_text(json.dumps({
            "report": str(self.root / "report.sqlite"), "company": COMPANY,
        }))
        with running_server(self.state) as url, mock.patch.dict("os.environ", {"LOCALAPPDATA": str(self.root)}):
            company = Company()
            company.ServiceLayerUrl = url
            company.CertificateFile = str(self.state / "cert.pem")
            company.CompanyDB = COMPANY
            company.UserName = CREDENTIALS["UserName"]
            company.Password = CREDENTIALS["Password"]
            self.assertEqual(company.Connect(), 0, company.GetLastErrorDescription())
            partner = company.GetBusinessObject(2)
            self.assertTrue(partner.GetByKey("C'1"))
            self.assertEqual(partner.CardName, "Buyer")
            receipt = company.GetBusinessObject(59)
            self.assertTrue(receipt.GetByKey(1))
            self.assertEqual((receipt.Lines.Count, receipt.Lines.ItemCode, receipt.Lines.Quantity), (1, "CEM", 10))
            self.assertFalse(receipt.GetByKey(99))
            self.assertEqual(company.GetLastErrorCode(), -2028)
            self.assertEqual(receipt.DocEntry, 1)  # DI GetByKey preserves the loaded object on a miss.
            recordset = company.GetBusinessObject(300)
            recordset.DoQuery("SELECT ItemCode, OnHand FROM OITW WHERE OnHand > 0")
            self.assertEqual((recordset.Fields.Item("ItemCode").Value, recordset.Fields.Item(1).Value), ("CEM", 10))
            recordset.MoveNext()
            self.assertTrue(recordset.EoF)
            with self.assertRaises(DiError):
                recordset.DoQuery("UPDATE OITW SET OnHand = 0")
            self.assertEqual(recordset.RecordCount, 0)
            company.Disconnect()
            self.assertFalse(receipt.GetByKey(1))
            self.assertEqual(company.GetLastErrorCode(), -1004)

    def test_weighbridge_schema_validation_and_custom_export(self):
        schema = self.root / "extension.json"
        schema.write_text(json.dumps({
            "header": {"U_Ticket": "text", "U_Gross": "quantity", "U_Tare": "quantity", "U_Net": "quantity"},
            "line": {"U_Trip": "text"},
            "weighbridge": {"scope": "header", "ticket": "U_Ticket", "gross": "U_Gross",
                            "tare": "U_Tare", "net": "U_Net", "unit": "kg"},
        }))
        self.run_cli("configure-document-extensions", "--entity", "DeliveryNotes", "--schema", schema)
        payload = {"CardCode": "C'1", "U_Ticket": "BR-017", "U_Gross": "11250.25", "U_Tare": "3250.25",
                   "DocumentLines": [{"ItemCode": "CEM", "WarehouseCode": "D", "Quantity": 4, "U_Trip": "Dispatch A"}]}
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            status, _, _ = client.request("DeliveryNotes", method="POST", payload={**payload, "U_Net": 10})
            self.assertEqual(status, 400)
            status, result, _ = client.request("DeliveryNotes", method="POST", payload=payload)
            self.assertEqual(status, 201, result)
            self.assertEqual((result["DocEntry"], result["U_Net"], result["DocumentLines"][0]["U_Trip"]),
                             (1, 8000, "Dispatch A"))
            status, result, _ = client.request("DeliveryNotes?$select=DocEntry,U_Ticket&$filter=U_Net%20eq%208000")
            self.assertEqual((status, result["value"]), (200, [{"DocEntry": 1, "U_Ticket": "BR-017"}]))
        profile = self.root / "profile.json"
        columns = {"Ticket": "header.U_Ticket", "Item": "line.ItemCode", "Net kg": "header.U_Net", "Trip": "line.U_Trip"}
        profile.write_text(json.dumps({"entity": "DeliveryNotes", "columns": columns, "delimiter": ";"}))
        csv_file = self.root / "dispatch.csv"
        self.run_cli("export-custom", "--profile", profile, "--output", csv_file)
        with csv_file.open(newline="") as stream:
            self.assertEqual(list(csv.DictReader(stream, delimiter=";")),
                             [{"Ticket": "BR-017", "Item": "CEM", "Net kg": "8000", "Trip": "Dispatch A"}])
        profile.write_text(json.dumps({"entity": "DeliveryNotes", "columns": columns, "format": "jsonl"}))
        jsonl = self.root / "dispatch.jsonl"
        self.run_cli("export-custom", "--profile", profile, "--output", jsonl)
        self.assertEqual(json.loads(jsonl.read_text()), {"Ticket": "BR-017", "Item": "CEM", "Net kg": 8000, "Trip": "Dispatch A"})
        profile.write_text(json.dumps({"entity": "DeliveryNotes", "columns": columns, "format": "xlsx"}))
        xlsx = self.root / "dispatch.xlsx"
        self.run_cli("export-custom", "--profile", profile, "--output", xlsx)
        with ZipFile(xlsx) as workbook:
            xml = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
            headers, body = xml.findall(".//{*}row")
            self.assertEqual([node.text for node in headers.findall(".//{*}t")], list(columns))
            self.assertEqual([node.text for node in body.findall(".//{*}t")], ["BR-017", "CEM", "Dispatch A"])
            self.assertEqual(body.find(".//{*}v").text, "8000")

    def test_capacity_plan_respects_date_overrides_and_shared_resources(self):
        profile = self.root / "capacity.json"
        configuration = {
            "resources": {
                "KILN": {"weekdays": [8, 8, 8, 8, 8, 0, 0], "overrides": {"2025-06-03": 0}},
                "PACK": {"weekdays": [4, 4, 4, 4, 4, 0, 0]},
            },
            "routes": {"CEM": [{"resource": "KILN", "setupHours": 0, "hoursPerUnit": 2},
                               {"resource": "PACK", "setupHours": 0, "hoursPerUnit": 1}]},
        }
        with closing(Store(self.state / "state.sqlite3")) as store:
            store.create(COMPANY, "Items", {"ItemCode": "RAW", "ItemName": "Material"})
            store.create(COMPANY, "ProductTrees", {"TreeCode": "CEM", "TreeType": "iProductionTree",
                                                 "ProductTreeLines": [{"ItemCode": "RAW", "Quantity": 1}]})
        profile.write_text(json.dumps(configuration))
        self.run_cli("configure-resource-capacity", "--profile", profile)
        with closing(Store(self.state / "state.sqlite3")) as store:
            for _ in range(3):
                store.create(COMPANY, "ProductionOrders", {
                    "ItemNo": "CEM", "Warehouse": "D", "PlannedQuantity": 2,
                    "PostingDate": "2025-06-02", "DueDate": "2025-06-04",
                })
        configuration["routes"]["CEM"][0]["hoursPerUnit"] = 4
        profile.write_text(json.dumps(configuration))
        self.run_cli("configure-resource-capacity", "--profile", profile)
        result = json.loads(self.run_cli("capacity-plan", "--from", "2025-06-02", "--through", "2025-06-04").stdout)
        self.assertEqual([order["Status"] for order in result["Orders"]], ["scheduled", "scheduled", "shortfall"])
        self.assertEqual(result["ResourceLoads"], [
            {"Resource": "KILN", "Date": "2025-06-02", "Hours": 8, "Capacity": 8},
            {"Resource": "PACK", "Date": "2025-06-04", "Hours": 4, "Capacity": 4},
        ])
        forward = json.loads(self.run_cli("capacity-plan", "--from", "2025-06-02", "--through", "2025-06-04",
                                          "--direction", "forward").stdout)
        self.assertEqual(forward["ResourceLoads"][1]["Date"], "2025-06-03")
        with running_server(self.state) as url:
            client = ServiceClient(url, self.state)
            self.assertEqual(client.request("Login", method="POST", payload=CREDENTIALS)[0], 200)
            status, result, _ = client.request("b1emu.ResourceCapacity?FromDate=2025-06-02&ThroughDate=2025-06-04&Direction=forward")
            self.assertEqual((status, result), (200, forward))
