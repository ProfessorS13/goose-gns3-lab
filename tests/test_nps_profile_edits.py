import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import background_node as bg
import lab_qos
import nps_cascade_qos as cli
import ovs_tc as tc
from ovs_profiles import CASCADE, STAR, nps_egress_profile, nps_presets, nps_project_ports


PORT, BRIDGE = "tap-nps-near", "br-g0cb5c3a12e"
NORMAL = "cookie=0x0, duration=12.4s, table=0, n_packets=145, n_bytes=8500, priority=0 actions=NORMAL"


class ProfileEdits(unittest.TestCase):
    def setUp(self):
        self.config = dict(tc.config_for(nps_egress_profile(PORT)),
                           profile_id="passport", media="copper", speed_mbps=100)
        self.label = {"version": 2, "config": self.config, "buffer_source": "manual_override",
                      "pcp_source": "manual_override", "original_offload": dict.fromkeys(tc.OFFLOAD_NAMES, True),
                      "original_priority_tags": "if-nonzero"}
        self.row = {"_uuid": "port-uuid", "name": PORT, "interfaces": ["iface"], "qos": [],
                    "other_config": {"priority-tags": "always"}, "external_ids": {tc.TAG: json.dumps(self.label)}}
        self.state = {"ifindex": 12, "boot_id": "boot", "kernel_release": "kernel", "filters": [], "classes": [],
                      "qdiscs": [{"kind": "htb", "root": True, "handle": "1:"}],
                      "offload": {k: {"enabled": False, "fixed": False} for k in tc.OFFLOAD_NAMES}}

    def preview(self, body):
        with (patch.object(tc, "read_state", return_value=self.state) as read,
              patch.object(tc, "tree_diff", return_value=["htb_rate"]),
              patch.object(tc, "managed_veth", return_value=True), patch.object(tc, "ovs", return_value=BRIDGE),
              patch.object(tc, "tc_command") as change, patch.object(tc, "set_offload") as flags):
            report = tc.apply(BRIDGE, self.row, body, preview=True)
            read.assert_called_once_with(PORT, tuple(tc.OFFLOAD_NAMES))
            change.assert_not_called()
            flags.assert_not_called()
            return report

    def test_rate_only_preview_keeps_metadata_and_changes_only_rate(self):
        result = self.preview({"backend": tc.BACKEND, "port": PORT, "limit_kbps": 99000})
        self.assertEqual(result["desired"], dict(self.config, limit_kbps=99000))
        self.assertEqual([x["operation"] for x in result["diff"]], ["update_port_profile", "reconcile_tc"])
        self.assertEqual(result["diff"][1]["fields"], ["htb_rate"])

    def test_full_queue_form_inherits_metadata_and_preserves_explicit_passport_edit(self):
        body = nps_egress_profile(PORT)
        del body["offload_profile"]
        body["speed_mbps"] = 1000
        body["queue_limits"][3]["limit"] = 65536
        expected = dict(self.config, queue_limits=body["queue_limits"], speed_mbps=1000)
        self.assertEqual(tc.requested_config(body, self.config), expected)

    def test_explicit_offload_downgrade_restores_three_features_and_saved_tag(self):
        body = {"backend": tc.BACKEND, "port": PORT, "limit_kbps": 99000, "offload_profile": None}
        report = self.preview(body)
        self.assertNotIn("offload_profile", report["desired"])
        ops = {x["operation"]: x for x in report["diff"]}
        self.assertEqual(ops["configure_offload"]["new"],
                         {"rx": False, "tx": False, "gro": True, "tso": True, "gso": True})
        self.assertEqual(ops["set_priority_tags"]["new"], "if-nonzero")
        self.assertEqual(report["desired"]["profile_id"], "passport")

    def test_readback_contains_actual_flow_and_ovs_qos(self):
        bridge = {"_uuid": "bridge", "ports": ["port-uuid"], "controller": []}
        def rows(table, columns, ids):
            return {"Bridge": [bridge], "Port": [self.row], "QoS": [], "Queue": []}[table]
        for extra, normal in (("", True), ("\n" + NORMAL, False),
                              ("\n" + NORMAL.replace("actions=NORMAL", "actions=drop"), False)):
            with (self.subTest(extra=extra), patch.object(lab_qos, "rows", rows),
                  patch.object(lab_qos, "read_bridge", return_value=SimpleNamespace(mirrors=[])),
                  patch.object(lab_qos, "ofctl", return_value=NORMAL + extra),
                  patch.object(tc, "read_port_status", return_value={"verified": True, "drift": []})):
                view = lab_qos.read_qos(BRIDGE, counters=True).public
                status = view["port_status"][PORT]
                self.assertEqual(status["ovs_qos"], [])
                self.assertEqual(status["openflow_rules"], (NORMAL + extra).splitlines())
                self.assertEqual(status["openflow_normal"], normal)
                self.assertEqual(status["verified"], normal)
                self.assertEqual(view["nps_presets"], nps_presets())
        self.assertFalse(lab_qos.normal_flow(NORMAL.replace("priority=0", "in_port=2,priority=0")))
        self.assertFalse(lab_qos.normal_flow(NORMAL.replace("actions=NORMAL", "idle_timeout=3 actions=NORMAL")))

    def test_profile_catalog_and_project_inventory(self):
        self.assertEqual([(p["id"], p["rate_mbps"]) for p in nps_presets()], [("nps-100", 100), ("nps-10", 10)])
        self.assertEqual(nps_egress_profile(PORT, 10)["htb"]["burst_bytes"], 3277)
        self.assertEqual(nps_egress_profile(PORT, 10)["queue_limits"][0]["limit"], 13108)
        for project, count in ((STAR, 5), (CASCADE, 7)):
            self.assertEqual(sum(map(len, nps_project_ports(project).values())), count)
            self.assertEqual(sum(map(len, nps_project_ports(project, background=False).values())), count-1)
        self.assertEqual(nps_project_ports("other"), {})

    def test_cli_uses_one_project_preview_and_one_project_apply(self):
        bridge, ports = next(iter(nps_project_ports(STAR).items()))
        peers = ["kc-01", "uso-01", "uso-02", "uso-03", bg.NAME]
        switch = {"title": "OVS", "bridge": bridge, "initial": {"ports": dict.fromkeys(ports, {})},
                  "port_inventory": [{"name": p, "peers": [{"name": role}]} for p, role in zip(ports, peers)]}
        nodes = [{"name": "OVS", "node_id": "switch", "node_type": "cloud"},
                 {"name": bg.NAME, "node_id": bg.node_id(STAR), "node_type": "docker"}]
        posts = []
        def panel(path, body=None):
            if body is not None:
                self.assertEqual(path, "/project-qos")
                posts.append(body)
                return {"token": "token"} if body["preview"] else {"applied": True, "preflight": {"passed": True}}
            return {"ports": ports} if path.endswith("/qos") else switch
        with (patch.object(bg, "verify_node"), patch.object(cli, "normalized_readback", return_value={}),
              patch("lab_ovs.rows", return_value=[{"name": p} for p in ports])):
            cli.profile_topology(STAR, nodes, panel, 100, apply=True)
        self.assertEqual(posts, [{"profile_id": "nps-100", "preview": True},
                                 {"profile_id": "nps-100", "preview": False, "token": "token"}])


if __name__ == "__main__":
    unittest.main()
