import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import measurement_qos
from background_node import CASCADE
from ovs_profiles import nps_project_ports


class GateTests(unittest.TestCase):
    def test_incomplete_positive_matrix_cannot_admit_a_run(self):
        rows = [{"port": port, "bridge": bridge}
                for bridge, ports in nps_project_ports(CASCADE).items() for port in ports]
        for records in (rows, rows[:-1], [rows[0]] * len(rows)):
            reply = {"project_id": CASCADE, "revision": "snap", "ports": records,
                     "preflight": {"passed": True, "violations": []}}
            with self.subTest(records=records), patch.object(measurement_qos, "urlopen",
                        return_value=io.BytesIO(json.dumps(reply).encode())):
                if records == rows:
                    self.assertEqual(measurement_qos.read_matrix(CASCADE), reply)
                else:
                    with self.assertRaisesRegex(ValueError, "все рабочие выходы"):
                        measurement_qos.require_matrix(CASCADE)

    def test_unavailable_port_reports_the_underlying_error(self):
        reply = {"project_id": CASCADE, "revision": None, "ports": [],
                 "preflight": {"passed": False, "violations": ["tap-nps-near: missing"]}}
        with patch.object(measurement_qos, "urlopen", return_value=io.BytesIO(json.dumps(reply).encode())):
            with self.assertRaisesRegex(ValueError, "tap-nps-near: missing"):
                measurement_qos.require_matrix(CASCADE)
