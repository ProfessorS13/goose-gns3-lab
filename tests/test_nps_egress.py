from contextlib import ExitStack
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import lab_qos
import nps_cascade_transit
import ovs_tc as tc
from ovs_profiles import nps_egress_profile


PORT, BRIDGE = "tap-nps-near", "br-g0cb5c3a12e"
PRIOR = {"rx": True, "tx": True, "gro": False, "tso": True, "gso": True}


def saved(config, original):
    profile = {"version": 1, "original_offload": original, "config": config,
               "buffer_source": "lab_assumption", "pcp_source": "lab_assumption"}
    if "offload_profile" in config:
        profile.update(version=2, original_priority_tags=None)
    return profile


def row(profile, tags):
    return {"_uuid": "port-uuid", "name": PORT, "interfaces": ["interface-uuid"], "qos": [],
            "other_config": tags, "external_ids": {tc.TAG: json.dumps(profile)} if profile else {}}


def state(flags, tree="htb"):
    return {"ifindex": 12, "boot_id": "boot", "kernel_release": "kernel", "filters": [], "classes": [],
            "qdiscs": [{"kind": tree, "root": True, "handle": "1:" if tree == "htb" else "0:"}],
            "offload": {k: {"enabled": v, "fixed": False} for k, v in flags.items()}}


class EgressTests(unittest.TestCase):
    def setUp(self):
        self.legacy = tc.config_for({"backend": "tc-ets", "port": PORT, "limit_kbps": 650, "priority_goose": True})
        self.unified = tc.config_for(nps_egress_profile(PORT))

    def test_profile_commands_and_legacy_classifier(self):
        self.assertIn((20, "0x88b8", "flower", None, 0), tc.filter_spec(self.legacy))
        p = self.unified
        self.assertEqual(p["pcp_to_queue"], [3, 2, 1, 1, 0, 0, 0, 0])
        self.assertEqual(tc.filter_spec(p), [(10+i, "802.1Q", "flower", i, band)
                                             for i, band in enumerate(p["pcp_to_queue"])] +
                         [(30, "all", "matchall", None, 3)])
        cmds = list(tc.tree_commands(PORT, p))
        self.assertIn(("class", "replace", "parent", "1:", "classid", "1:1", "htb", "rate", "100000kbit",
                       "ceil", "100000kbit", "burst", "32768", "cburst", "32768"), cmds)
        self.assertIn(("qdisc", "replace", "parent", "1:1", "handle", "10:", "ets", "bands", "4", "strict",
                       "1", "quanta", "6056", "3028", "1514"), cmds)
        self.assertEqual([cmd[-1] for cmd in cmds if "bfifo" in cmd], ["131072"] * 4)

    def test_historical_and_new_labels_have_distinct_ownership(self):
        old = saved(self.legacy, {"rx": True, "tx": False})
        full = saved(self.unified, PRIOR)
        for label in (old, full):
            self.assertEqual(tc.read_label(row(label, {})), label)
        full["original_offload"] = {"rx": True, "tx": True}
        with self.assertRaises(ValueError):
            tc.read_label(row(full, {}))

    def test_offload_set_uses_ethtool_names_and_requires_all_readbacks(self):
        fake = dict.fromkeys(tc.OFFLOAD_NAMES, True)
        history = []
        def ethtool(cmd, *, privileged=False):
            if cmd[:2] == ["ethtool", "-k"]:
                return "\n".join(f"{name}: {'on' if fake[k] else 'off'}" for k,name in tc.OFFLOAD_NAMES.items())
            history.append(cmd)
            for name in cmd[3::2]:
                key = next(k for k, v in tc.OFFLOAD_ARGS.items() if v == name)
                fake[key] = False
            return ""
        with patch.object(tc, "execute", ethtool):
            tc.set_offload(PORT, dict.fromkeys(fake, False))
        self.assertEqual(history, [["ethtool", "-K", PORT, "rxvlan", "off", "txvlan", "off", "gro", "off",
                                    "tso", "off", "gso", "off"]])
        raw = "\n".join(f"{name}: off" for key,name in tc.OFFLOAD_NAMES.items() if key != "gso")
        with patch.object(tc, "execute", return_value=raw), self.assertRaisesRegex(ValueError, "generic-segmentation"):
            tc.read_offload(PORT, tc.managed_features(self.unified))
        with patch.object(tc, "execute", return_value=raw):
            self.assertEqual(set(tc.read_offload(PORT)), {"rx", "tx"})

    def test_incomplete_measurement_readback_does_not_invalidate_old_archive(self):
        historic = state({"rx": False, "tx": False})
        self.assertNotIn("vlan_offload", tc.tree_diff(self.legacy, historic))
        self.assertIn("offload", tc.tree_diff(self.unified, historic))
        current = state(dict.fromkeys(PRIOR, False))
        self.assertNotIn("offload", tc.tree_diff(self.unified, current))
        current["offload"]["tso"]["enabled"] = True
        self.assertIn("offload", tc.tree_diff(self.unified, current))

    def driver(self, before, final, drift):
        stack = ExitStack()
        self.addCleanup(stack.close)
        def mock(name, **kwargs):
            return stack.enter_context(patch.object(tc, name, **kwargs))
        mock("ifindex", return_value=12)
        mock("managed_veth", return_value=True)
        mock("ovs", return_value=BRIDGE)
        mock("tc_rows", return_value=before["qdiscs"])
        mock("read_state", side_effect=[before, final])
        mock("tree_diff", side_effect=[drift, []])
        return SimpleNamespace(
            offloads=mock("set_offload"), tc=mock("tc_command"), tags=mock("set_priority_tags"),
            label=mock("write_label"), rows=mock("rows", return_value=[
                {"qos": [], "other_config": {"priority-tags": "always"}}]))

    def test_upgrade_v1_saves_preexisting_flags_and_rebuilds_old_filters(self):
        old = saved(self.legacy, {"rx": True, "tx": True})
        actual = dict(PRIOR, rx=False, tx=False)
        driver = self.driver(state(actual), state(dict.fromkeys(PRIOR, False)), ["classifier", "queue_limits"])
        tc.apply(BRIDGE, row(old, {"unrelated": "keep"}), self.unified, preview=False)
        profile = driver.label.call_args.args[1]
        self.assertEqual(profile["original_offload"], PRIOR)
        self.assertIsNone(profile["original_priority_tags"])
        self.assertEqual(tc.read_label(row(profile, {})), profile)
        driver.tags.assert_called_once_with("port-uuid", {"unrelated": "keep"}, "always")
        driver.offloads.assert_called_once_with(PORT, dict.fromkeys(PRIOR, False))
        commands = [call.args[1:] for call in driver.tc.call_args_list]
        self.assertEqual(commands[0], ("qdisc", "del", "root", "handle", "1:"))
        self.assertFalse(any("20" in command for command in commands))

    def test_disable_v2_restores_all_offloads_and_original_absent_tag(self):
        old = saved(self.unified, PRIOR)
        disabled = {"backend": tc.BACKEND, "port": PORT, "limit_kbps": 0}
        driver = self.driver(state(dict.fromkeys(PRIOR, False)), state(PRIOR, "fq_codel"), [])
        driver.rows.return_value = [{"other_config": {}, "qos": []}]
        tc.apply(BRIDGE, row(old, {"priority-tags": "always"}), disabled, preview=False)
        driver.offloads.assert_called_once_with(PORT, PRIOR)
        driver.tags.assert_called_once_with("port-uuid", {"priority-tags": "always"}, None)
        driver.label.assert_called_once_with("port-uuid", None)

    def test_default_fq_codel_replaced_without_old_label(self):
        driver = self.driver(state(PRIOR, "fq_codel"), state(dict.fromkeys(PRIOR, False)), ["htb_rate"])
        tc.apply(BRIDGE, row(None, {}), self.unified, preview=False)
        self.assertEqual(driver.tc.call_args_list[0].args[1:],
                         ("qdisc", "replace", "root", "handle", "1:", "htb", "default", "1"))

    def test_failed_ovs_readback_restores_v1_tree_ownership_and_previous_flags(self):
        old = saved(self.legacy, {"rx": True, "tx": True})
        actual = dict(PRIOR, rx=False, tx=False)
        driver = self.driver(state(actual), state(dict.fromkeys(PRIOR, False)), ["classifier"])
        driver.rows.return_value = [{"qos": [], "other_config": {}}]
        with self.assertRaisesRegex(ValueError, "OVSDB readback"):
            tc.apply(BRIDGE, row(old, {}), self.unified, preview=False)
        self.assertEqual(driver.offloads.call_args.args, (PORT, actual))
        self.assertEqual(driver.tags.call_args.args, ("port-uuid", {"priority-tags": "always"}, None))
        self.assertIn(("filter", "replace", "parent", "10:", "protocol", "0x88b8", "pref", "20",
                       "flower", "skip_hw", "classid", "10:1"), [c.args[1:] for c in driver.tc.call_args_list])
        driver.label.assert_called_once_with("port-uuid", old)

    def test_foreign_qos_refused_before_any_tc_change(self):
        snap = SimpleNamespace(ports={PORT: {"qos": "foreign"}}, policies={},
                               public={"revision": "r", "ports": [PORT], "tc_ets_supported": True, "blocked": "foreign"})
        with patch.object(lab_qos, "read_qos", return_value=snap), patch.object(tc, "apply") as apply:
            with self.assertRaises(ValueError):
                lab_qos.change_qos_locked(BRIDGE, self.unified, "r", port=PORT, preview=False)
            apply.assert_not_called()

    def test_volatile_veth_restore_reuses_five_feature_policy(self):
        features = tc.managed_features(self.unified)
        with (patch.object(tc, "read_state", side_effect=[state(PRIOR, "fq_codel"), state(dict.fromkeys(PRIOR, False))]),
              patch.object(tc, "tree_diff", return_value=[]), patch.object(tc, "tc_command") as change,
              patch.object(tc, "set_offload") as offload):
            nps_cascade_transit.ensure_tree(PORT, self.unified, configure=True)
            offload.assert_called_once_with(PORT, dict.fromkeys(features, False))
            self.assertTrue(all(call.args[0] == PORT for call in change.call_args_list))


if __name__ == "__main__":
    unittest.main()
