import json
import os
from contextlib import contextmanager, ExitStack, nullcontext, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import nps_background_calibration as calibration
import project_isolation as isolation

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gns3_polling


TARGET = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
OTHER = "526c438e-c077-4d05-a8b9-d256df0bffaa"
NODE = "6bfcd61c-616e-4798-b495-cac8811b1507"
CID = "b" * 64
WATCHER = f"gns3-goose-autostart-{TARGET}.service"
OTHER_WATCHER = f"gns3-goose-autostart-{OTHER}.service"
MONITOR = "gns3-goose-monitor.service"


def project(identifier, status):
    return {"project_id": identifier, "name": "cascade" if identifier == TARGET else "other",
            "path": "/opt/gns3/projects/" + identifier, "status": status, "nodes": []}


def clean_inventory():
    selected = project(TARGET, "opened")
    selected["nodes"].append({"node_id": NODE, "name": "kc-01", "node_type": "docker",
                              "status": "started", "container_id": CID})
    cwd = f"{selected['path']}/project-files/docker/{NODE}"
    return {
        "project_id": TARGET, "projects": [selected, project(OTHER, "closed")],
        "containers": [{"id": CID, "name": f"GNS3.kc-01.{TARGET}"}],
        "ubridges": [{"pid": 42, "cwd": cwd, "stdout": cwd + "/ubridge.log",
                      "parent_argv": ["/usr/bin/python3", "/opt/venv/bin/gns3server"]}],
        "polling": {"paused": True, "units": {
            WATCHER: {"enabled": "enabled", "state": "inactive", "pid": 0, "project_id": TARGET},
            OTHER_WATCHER: {"enabled": "disabled", "state": "inactive", "pid": 0, "project_id": OTHER},
            MONITOR: {"enabled": "enabled", "state": "inactive", "pid": 0}}},
        "errors": []}


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = clean_inventory()
        self.assertEqual(isolation.evaluate_inventory(self.snapshot), [])

    def test_extra_open_project(self):
        self.snapshot["projects"][1]["status"] = "opened"
        self.assertTrue(isolation.evaluate_inventory(self.snapshot))

    def test_foreign_container_including_forged_target_name(self):
        for name in ("unrelated", f"GNS3.kc-01.{TARGET}"):
            with self.subTest(name=name):
                snapshot = deepcopy(self.snapshot)
                snapshot["containers"].append({"id": "c" * 64, "name": name})
                self.assertTrue(isolation.evaluate_inventory(snapshot))

    def test_dangling_ubridge_in_target_directory(self):
        # A project path prefix alone does not establish a live GNS3 node owner.
        bad = "/opt/gns3/projects/" + TARGET + "/project-files/docker/" + OTHER
        self.snapshot["ubridges"].append({**self.snapshot["ubridges"][0], "pid": 43,
                                          "cwd": bad, "stdout": bad + "/ubridge.log"})
        self.assertTrue(isolation.evaluate_inventory(self.snapshot))

    def test_duplicate_ubridge_for_one_started_node(self):
        self.snapshot["ubridges"].append({**self.snapshot["ubridges"][0], "pid": 43})
        self.assertTrue(isolation.evaluate_inventory(self.snapshot))

    def test_two_active_watchers_during_preparation(self):
        self.snapshot["polling"]["paused"] = False
        units = self.snapshot["polling"]["units"]
        units[WATCHER].update(state="active", pid=44)
        self.assertEqual(isolation.evaluate_inventory(self.snapshot, require_paused=False), [])
        units[OTHER_WATCHER].update(state="active", enabled="enabled", pid=45)
        self.assertTrue(isolation.evaluate_inventory(self.snapshot, require_paused=False))

    def test_unpaused_polling_or_live_service(self):
        for fault in ("no_marker", WATCHER, MONITOR):
            with self.subTest(fault=fault):
                snapshot = deepcopy(self.snapshot)
                if fault == "no_marker":
                    snapshot["polling"]["paused"] = False
                else:
                    snapshot["polling"]["units"][fault].update(state="active", pid=81)
                self.assertTrue(isolation.evaluate_inventory(snapshot))


class VirtualMachine:
    """Only the live VM boundaries are replaced. Validation and guard logic are real."""
    def __init__(self):
        self.state = clean_inventory()
        self.polling = self.state["polling"]
        self.polling["paused"] = False
        self.polling["units"][WATCHER].update(state="active", pid=44)
        self.actions = []
        self.held = False

    @contextmanager
    def lease(self):
        if self.held:
            raise ValueError("VM lease already held")
        entry_pause = self.polling["paused"]
        self.held = True
        try:
            yield self
        finally:
            if self.polling["paused"] != entry_pause:
                self.command("pause" if entry_pause else "resume")
            self.held = False

    def command(self, action, unit=None):
        self.assert_held()
        if action == "select":
            for name in (WATCHER, OTHER_WATCHER):
                selected = name == unit
                self.polling["units"][name].update(enabled="enabled" if selected else "disabled",
                                                    state="active" if selected else "inactive", pid=44 if selected else 0)
        elif action in ("pause", "resume"):
            self.polling["paused"] = action == "pause"
            for entry in self.polling["units"].values():
                active = action == "resume" and entry["enabled"] == "enabled"
                entry.update(state="active" if active else "inactive", pid=44 if active else 0)
        elif action != "status":
            raise AssertionError(f"Unexpected polling action {action}")
        return {**deepcopy(self.polling), "ubridges": deepcopy(self.state["ubridges"])}

    def assert_held(self):
        if not self.held:
            raise AssertionError("access outside the VM lease")

    def api(self, gns3, path, method="GET"):
        self.assert_held()
        self.actions.append((method, path))
        parts = path.strip("/").split("/")
        if not parts[0]:
            return [{k: v for k, v in p.items() if k != "nodes"} for p in self.state["projects"]]
        entry = next(p for p in self.state["projects"] if p["project_id"] == parts[0])
        endpoint = "/".join(parts[1:])
        if method == "GET" and endpoint == "nodes":
            return [{**n, "properties": {"container_id": n.get("container_id")}} for n in entry["nodes"]]
        if method == "POST" and endpoint in ("open", "close"):
            entry["status"] = "opened" if endpoint == "open" else "closed"
            return {}
        if method == "POST" and endpoint == "nodes/stop":
            retired = {n.get("container_id") for n in entry["nodes"]}
            for node in entry["nodes"]:
                node["status"] = "stopped"
            self.state["containers"] = [c for c in self.state["containers"] if c["id"] not in retired]
            self.state["ubridges"] = [u for u in self.state["ubridges"] if not u["cwd"].startswith(entry["path"] + "/")]
            return {}
        raise AssertionError(f"Unexpected GNS3 operation: {method} {path}")


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.vm = VirtualMachine()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(isolation, "_lease", self.vm.lease))
        self.qos_locks = self.stack.enter_context(patch.object(isolation, "bridge_lock", side_effect=lambda _: nullcontext()))
        self.qos_reader = self.stack.enter_context(patch.object(isolation.measurement_qos, "read_matrix",
            return_value={"project_id": TARGET, "revision": "test-version", "preflight": {"passed": True, "violations": []}}))
        self.stack.enter_context(patch.object(isolation, "_api", self.vm.api))
        self.stack.enter_context(patch.object(isolation, "_containers",
                                              side_effect=lambda: deepcopy(self.vm.state["containers"])))

    def test_select_stops_and_closes_other_without_deleting_projects(self):
        selected, other = self.vm.state["projects"]
        selected["status"], other["status"] = "closed", "opened"
        other["nodes"], selected["nodes"] = selected["nodes"], []
        self.vm.state["containers"][0]["name"] = f"GNS3.kc-01.{OTHER}"
        old_bridge = self.vm.state["ubridges"][0]
        old_bridge["cwd"] = old_bridge["cwd"].replace(TARGET, OTHER)
        old_bridge["stdout"] = old_bridge["cwd"] + "/ubridge.log"
        isolation.select_exclusive(TARGET)
        changes = [r for r in self.vm.actions if r[0] != "GET"]
        self.assertEqual(changes, [("POST", f"/{OTHER}/nodes/stop"), ("POST", f"/{OTHER}/close"),
                                   ("POST", f"/{TARGET}/open")])
        self.assertEqual([p["status"] for p in self.vm.state["projects"]], ["opened", "closed"])
        self.assertEqual((self.vm.state["containers"], self.vm.state["ubridges"]), ([], []))
        self.qos_reader.assert_not_called()
        self.qos_locks.assert_not_called()

    def test_matrix_blocks_measurement_before_capture_and_preserves_receipt(self):
        result = {"project_id": TARGET, "revision": "test-version",
                  "preflight": {"passed": False, "violations": ["tap-bg-cascade: gso=on"]}}
        self.qos_reader.return_value = result
        with self.assertRaisesRegex(ValueError, "tap-bg-cascade: gso=on"):
            with isolation.run_guard(TARGET, self.folder):
                self.fail("A failed QoS check entered the measurement window")
        self.assertEqual(json.loads((self.folder / "project-qos-before.json").read_bytes()), result)
        self.assertTrue(json.loads((self.folder / "project-isolation-before.json").read_bytes())["passed"])
        self.assertFalse(self.vm.held or self.vm.polling["paused"])

    def test_drift_between_calibration_windows_is_checked_again(self):
        with isolation.run_guard(TARGET, self.folder) as guard:
            self.qos_reader.return_value = {"project_id": TARGET, "revision": "changed",
                "preflight": {"passed": False, "violations": ["tap-nps-far: fq_codel"]}}
            with self.assertRaisesRegex(ValueError, "fq_codel"):
                guard.checkpoint("load-095-2-before")
        self.assertTrue((self.folder / "project-qos-load-095-2-before.json").is_file())

    def test_body_failure_keeps_evidence_and_releases_lock(self):
        with self.assertRaisesRegex(RuntimeError, "measurement interrupted"):
            with isolation.run_guard(TARGET, self.folder):
                self.assertTrue(self.vm.held)
                self.assertTrue(self.vm.polling["paused"])
                raise RuntimeError("measurement interrupted")
        self.assertFalse(self.vm.held)
        self.assertFalse(self.vm.polling["paused"])
        for phase in ("before", "after"):
            receipt = json.loads((self.folder / f"project-isolation-{phase}.json").read_bytes())
            self.assertTrue(receipt["passed"])
            self.assertTrue(receipt["single_project_exclusive"])
            self.assertTrue(receipt["polling_paused"])
            self.assertEqual(receipt["ubridge_count"], 1)
            self.assertEqual(receipt["opened_projects"], [TARGET])
            self.assertEqual(receipt["running_containers"], [CID])
        with isolation.run_guard(TARGET, self.folder / "retry"):
            self.assertTrue(self.vm.held)

    def test_foreign_container_on_exit_invalidates_run(self):
        with self.assertRaises(ValueError):
            with isolation.run_guard(TARGET, self.folder):
                self.vm.state["containers"].append({"name": "foreign", "id": "c" * 64})
        receipt = json.loads((self.folder / "project-isolation-after.json").read_bytes())
        self.assertFalse(receipt["passed"])
        self.assertFalse(receipt["single_project_exclusive"])
        self.assertFalse(self.vm.held)
        self.assertFalse(self.vm.polling["paused"])

    def test_project_reopened_after_selection_prevents_measurement(self):
        command = self.vm.command

        def reopen(action, unit=None):
            value = command(action, unit)
            if action == "pause":
                self.vm.state["projects"][1]["status"] = "opened"
            return value

        with patch.object(self.vm, "command", reopen), self.assertRaises(ValueError):
            with isolation.run_guard(TARGET, self.folder):
                self.fail("A failed preflight entered the measurement body")
        before = json.loads((self.folder / "project-isolation-before.json").read_bytes())
        self.assertFalse(before["single_project_exclusive"])
        self.assertEqual(set(before["opened_projects"]), {TARGET, OTHER})
        self.assertFalse(self.vm.held)

    def test_contended_caller_does_not_poll_during_another_run(self):
        competitor = self.folder / "competing-run"
        with isolation.run_guard(TARGET, self.folder):
            with patch.object(isolation, "collect_inventory", side_effect=AssertionError("unexpected poll")):
                with self.assertRaisesRegex(ValueError, "VM lease already held"):
                    with isolation.run_guard(OTHER, competitor):
                        self.fail("overlapping measurement")
        for label in ("before", "after"):
            record = json.loads((competitor / f"project-isolation-{label}.json").read_bytes())
            self.assertFalse(record["single_project_exclusive"])
            self.assertIsNone(record["ubridge_count"])

    def test_preparation_exception_survives_unpaused_postflight(self):
        def fail_to_start():
            raise RuntimeError("runtime launch failed")
        with self.assertRaisesRegex(RuntimeError, "runtime launch failed"):
            with isolation.run_guard(TARGET, self.folder, prepare=fail_to_start):
                self.fail("measurement after failed preparation")
        for phase in ("before", "after"):
            record = json.loads((self.folder / f"project-isolation-{phase}.json").read_bytes())
            self.assertFalse(record["single_project_exclusive"])
        self.assertFalse(self.vm.held)


class PollingLeaseTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux flock")
    def test_measurement_can_start_while_last_console_sample_finishes(self):
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "measurement.lock"
            with path.open("a") as reader, path.open("a") as writer:
                fcntl.flock(reader, fcntl.LOCK_SH)
                with patch.object(gns3_polling.time, "sleep", side_effect=lambda _: fcntl.flock(reader, fcntl.LOCK_UN)) as wait:
                    gns3_polling.acquire_measurement(writer)
                wait.assert_called_once()
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def test_helper_resumes_polling_on_caller_eof(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "paused"
            commands = StringIO('{"action":"pause"}\n')
            with (patch.object(gns3_polling, "PAUSE", marker),
                  patch.object(sys, "stdin", commands), redirect_stdout(StringIO()),
                  patch.object(gns3_polling.signal, "signal"),
                  patch.object(gns3_polling, "inventory", return_value={}),
                  patch.object(gns3_polling, "poll_status", return_value={}),
                  patch.object(gns3_polling, "pause_services", side_effect=lambda units: marker.touch()),
                  patch.object(gns3_polling, "resume_services", side_effect=lambda units: marker.unlink()) as resume):
                gns3_polling.lease_session()
            resume.assert_called_once_with({})
            self.assertFalse(marker.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux flock")
    def test_real_lock_excludes_a_second_caller_and_releases_after_error(self):
        def interrupted():
            with self.assertRaisesRegex(ValueError, "already owns"):
                gns3_polling.main()
            raise RuntimeError("caller terminated")

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(gns3_polling, "RUNTIME", Path(directory)),
              patch.object(sys, "argv", ["gns3_polling.py", "lease"]),
              patch.object(os, "geteuid", return_value=0)):
            with patch.object(gns3_polling, "lease_session", interrupted):
                with self.assertRaisesRegex(RuntimeError, "caller terminated"):
                    gns3_polling.main()
            with patch.object(gns3_polling, "lease_session") as second:
                gns3_polling.main()
                second.assert_called_once_with()


class CalibrationTests(unittest.TestCase):
    def test_postflight_failure_marks_partial_report_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            args = SimpleNamespace(gns="http://127.0.0.1", origin="", panel="", project=TARGET,
                                   out=output, rate_mbps=100, start_devices=True, step2_check=True)
            calls = []

            @contextmanager
            def guard(project_id, path, *, gns3, prepare, qos_panel):
                self.assertEqual((project_id, path, gns3), (TARGET, output, args.gns))
                self.assertEqual(qos_panel, args.panel)
                calls.append("locked")
                prepare()
                (output / "project-isolation-before.json").write_text('{"passed":true}')
                yield
                (output / "project-isolation-after.json").write_text('{"passed":false}')
                raise ValueError("foreign postflight container")

            def start(base, origin, allowed):
                self.assertTrue(allowed)
                calls.append("start")
                return {"kc-01": {}}

            with (patch.object(calibration, "run_guard", guard),
                  patch.object(calibration, "request", return_value={"run": None}),
                  patch.object(calibration, "running_devices", start),
                  patch.object(calibration, "step2_control", side_effect=lambda *a: calls.append("measure"))):
                with self.assertRaisesRegex(ValueError, "foreign postflight container"):
                    calibration.run_calibration(args)
            self.assertEqual(calls, ["locked", "start", "measure"])
            report = json.loads((output / "calibration.json").read_bytes())
            self.assertFalse(report["completed"])
            self.assertEqual(report["project_isolation"]["project-isolation-after.json"], {"passed": False})


if __name__ == "__main__":
    unittest.main()
