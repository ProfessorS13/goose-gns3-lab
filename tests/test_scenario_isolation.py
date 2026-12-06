from contextlib import contextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import scenario_lifecycle as lifecycle
from lab_devices import DEVICE_CONF, write_json


class ScenarioIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.owner = None
        self.fail_after = False
        self.guard_calls = []
        self.enterContext(patch.object(lifecycle, "run_guard", self.guard))

    @contextmanager
    def guard(self, project, folder, *, gns3, switch=True, qos_panel=None):
        self.guard_calls.append((project, switch))
        write_json(folder / "project-isolation-before.json", {"owner": self.owner, "project": project})
        if self.owner:
            write_json(folder / "project-isolation-after.json", {"status": "blocked"})
            raise ValueError("VM busy")
        self.owner = project
        try:
            yield SimpleNamespace(qos_bridges=set())
        finally:
            self.owner = None
            write_json(folder / "project-isolation-after.json", {"status": "failed" if self.fail_after else "ok"})
            if self.fail_after:
                raise ValueError("after snapshot failed")

    def make_runs(self):
        project = str(uuid4())
        args = SimpleNamespace(state=self.root, root=self.root, project=project, gns3="http://127.0.0.1",
                               autostart_config=self.root / (project + ".json"), runtime_binary=None)
        panel = Mock(args=args)
        panel.scenario_bridges.return_value = {}
        return lifecycle.ScenarioRuns(panel)

    def archived(self, runs):
        item = runs.status()
        with ZipFile(runs.root / (item["id"] + ".zip")) as package:
            manifest = json.loads(package.read("manifest.json"))
            for name in ("project-isolation-before.json", "project-isolation-after.json"):
                digest = hashlib.sha256(package.read(name)).hexdigest()
                self.assertEqual(next(row["sha256"] for row in manifest["files"] if row["file"] == name), digest)
            return manifest, json.loads(package.read("project-isolation-after.json"))

    def test_selects_before_validation_and_retains_lease_across_worker_handoff(self):
        runs, other = self.make_runs(), self.make_runs()
        scenario = {"scenario": {"name": "case", "actions": []}, "script": ""}
        order = []

        def verify(stage):
            self.assertEqual(self.owner, runs.panel.args.project)
            order.append(stage)

        def measure(item, cancelled, bridges, guard):
            verify("measurement")
            return item, "failed", "device error"

        with patch.object(lifecycle, "Thread") as thread, patch.object(runs, "run", measure):
            runs.begin(scenario, validate=lambda: (verify("validation"), scenario)[1],
                       prepare=lambda: verify("preparation"))
            self.assertEqual(order, ["validation", "preparation"])
            with self.assertRaisesRegex(ValueError, "VM busy"):
                other.begin_manual({})
            other.panel.request.assert_not_called()
            self.assertEqual(self.archived(other)[1]["status"], "blocked")
            worker = thread.call_args.kwargs
            worker["target"](*worker["args"])
        self.assertIsNone(self.owner)
        manifest, after = self.archived(runs)
        self.assertEqual((order[-1], manifest["status"], manifest["error"], after["status"]),
                         ("measurement", "failed", "device error", "ok"))

    def test_postflight_failure_marks_manual_run_failed(self):
        runs = self.make_runs()
        self.fail_after = True
        with (patch.object(lifecycle, "Thread") as thread, patch.object(runs, "probes", return_value=[1]),
              patch.object(runs, "run", side_effect=lambda item, *_: (item, "completed", None))):
            runs.begin_manual({})
            worker = thread.call_args.kwargs
            worker["target"](*worker["args"])
        manifest, after = self.archived(runs)
        self.assertEqual((manifest["status"], manifest["error"], after["status"]),
                         ("failed", "after snapshot failed", "failed"))

    def test_releases_and_archives_preparation_failure(self):
        runs = self.make_runs()
        with patch.object(runs, "probes", return_value=[]), self.assertRaisesRegex(ValueError, "GOOSE"):
            runs.begin_manual({})
        self.assertIsNone(self.owner)
        self.assertEqual(self.archived(runs)[0]["status"], "failed")

    def test_ready_starts_selected_runtime_with_registry_overrides_while_polling_is_paused(self):
        runs = self.make_runs()
        args = runs.panel.args
        node = str(uuid4())
        write_json(args.autostart_config, {"project_id": args.project,
                                           "nodes": {node: {"device": "kc-01", "profile": "base"}}})
        path = args.state / args.project / "devices" / (node + ".json")
        write_json(path, {"device": {"device_id": "kc-01"}, "publications": ["a"], "subscriptions": []})
        nodes = [{"node_type": "docker", "status": "started", "node_id": node, "name": "kc-01"}]
        runs.panel.request.return_value = nodes
        started = []

        def reconcile(base, project, specs, available, binary, *tracking):
            self.assertEqual(project, args.project)
            self.assertEqual(available, nodes)
            self.assertEqual(specs, {node: ("kc-01", DEVICE_CONF, path)})
            started.append(node)

        def resolve(*unused):
            self.assertEqual(started, [node])
            return args.project, [], {node: "ready"}

        with (patch.object(runs, "probes", return_value=[node]),
              patch("gns3_autostart.device_lock", return_value=nullcontext()),
              patch("gns3_autostart.reconcile", side_effect=reconcile),
              patch.object(lifecycle, "resolve_project", side_effect=resolve)):
            self.assertEqual(runs.ready(Event()), {node: "ready"})

    def test_recovery_preserves_original_evidence_and_does_not_switch_foreign_owner(self):
        runs = self.make_runs()
        item = {"id": uuid4().hex, "project": runs.panel.args.project, "mode": "scenario",
                "status": "running", "project_isolation": True}
        folder = runs.root / item["id"]
        write_json(folder / "project-isolation-before.json", {"original": True})
        write_json(runs.latest, {"id": item["id"]})
        self.owner = "other-project"
        with patch.object(runs, "stop_nodes") as stop:
            runs.recover(item)
            stop.assert_not_called()
        self.assertEqual(self.guard_calls, [(runs.panel.args.project, False)])
        self.assertTrue(json.loads((folder / "project-isolation-before.json").read_text())["original"])
        self.assertEqual(self.archived(runs)[1]["status"], "unverified")
