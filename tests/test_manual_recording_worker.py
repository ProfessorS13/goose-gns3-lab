"""Manual UI route, real worker and immutable library/ZIP outputs, with a simulated stand."""
from contextlib import contextmanager, nullcontext
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import lab_panel
import project_isolation
from lab_ovs import Snapshot
from run_artifact import validate_run
import scenario_lifecycle as lifecycle
import stand_console


class ManualWorkerTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project, self.node = str(uuid4()), str(uuid4())
        self.origin = "http://localhost"
        self.now = 10**9
        self.trace = []
        self.held = False
        self.capture_error = False
        self.panel = Mock()
        self.panel.args = SimpleNamespace(state=state, root=ROOT, project=self.project, bridge="br", gns3="unused")
        self.panel.scenario_dir = state / self.project / "scenarios"
        self.panel.scenario_lock = Lock()
        self.panel.save_scenario = lab_panel.Panel.save_scenario.__get__(self.panel)
        self.panel.stream_catalog.return_value = {"streams": [{"node_id": self.node, "publisher": "kc-01",
                "stream_id": "commands", "dataset": [{"name": "start", "type": "BOOLEAN"}]}]}
        self.panel.controller.return_value = {"status": "opened"}
        self.panel.scenario_bridges.return_value = ["br"]
        self.panel.scenario_ports.return_value = ({"br": Snapshot({}, {}, {}, [], None, {}, "r")}, {"tap-test": "br"})
        self.panel.request.return_value = []
        self.panel.switch_mappings.return_value = {}
        self.panel.artificial_delays.return_value = []
        self.panel.kernel_link.return_value = None
        self.runs = self.panel.scenario_runs = lifecycle.ScenarioRuns(self.panel)
        self.handler = lab_panel.handler(SimpleNamespace(root=ROOT, origin=self.origin), [self.panel])
        self.enterContext(patch.object(self.handler.live_jobs, "lock_state",
                                       side_effect=lambda *_: {"blocked": self.held, "reason": "busy"}))
        self.enterContext(patch.object(project_isolation, "_lease", self.lease))
        self.enterContext(patch.object(project_isolation, "_select"))
        self.enterContext(patch.object(project_isolation, "preflight",
                return_value={"passed": True, "polling": {"paused": True}, "violations": []}))
        self.enterContext(patch.object(lifecycle, "bridge_lock", return_value=nullcontext()))
        self.enterContext(patch.object(lifecycle, "Thread"))
        self.enterContext(patch.object(lifecycle, "urlopen", return_value=BytesIO(b"ready\n")))
        self.enterContext(patch.object(lifecycle.time, "monotonic_ns", lambda: self.now))
        self.enterContext(patch.object(lifecycle.time, "time_ns", lambda: self.now + 1700000000 * 10**9))
        self.enterContext(patch.object(lifecycle, "visual_ports", return_value=None))
        self.enterContext(patch.object(lifecycle, "traffic_stream", return_value=nullcontext(Mock())))
        self.enterContext(patch.object(lifecycle, "remote_run", return_value="0"))
        self.enterContext(patch.object(lifecycle, "clock_snapshot", return_value={"boot_id": "boot"}))
        self.enterContext(patch.object(lifecycle, "export_compact"))
        self.enterContext(patch.object(lifecycle, "require_verified"))
        self.enterContext(patch.object(lifecycle, "read_qos"))
        self.enterContext(patch.object(stand_console, "shared_lease", self.shared))
        self.enterContext(patch.object(self.runs, "capture", self.capture))
        self.enterContext(patch.object(self.runs, "wait_until", self.wait_until))
        self.enterContext(patch.object(self.runs, "wait_capture_tail", self.rx_tail))
        device = {"run": "dev-1-1", "container": "n", "log": "log", "name": "kc-01"}
        devices = {self.node: device}
        self.enterContext(patch.object(lifecycle, "resolve_project", return_value=(self.project, [], devices)))
        self.enterContext(patch.object(lifecycle, "delivery", side_effect=self.delivery))
        for name, result in dict(probes=[self.node], ready=devices, snapshot=devices,
                                 clock_targets={"tap-test": "n"}, snapshot_qos={"revision": "r"},
                                 tap_counters={}, collect={}).items():
            self.enterContext(patch.object(self.runs, name, return_value=result))

    @contextmanager
    def lease(self):
        self.assertFalse(self.held)
        self.held = True
        self.trace.append("lock")
        try:
            yield Mock()
        finally:
            self.trace.append("release")
            self.held = False
            if hasattr(self, "run_id"):
                with ZipFile(self.runs.root / (self.run_id + ".zip")) as archive:
                    self.assertIn("run.json", archive.namelist())
                    self.assertIn("project-isolation-after.json", archive.namelist())

    @contextmanager
    def shared(self):
        if self.held:
            raise stand_console.ConsoleLocked("busy")
        yield

    def post(self, tail, body):
        req = self.handler.__new__(self.handler)
        raw = json.dumps(body).encode()
        req.headers = Message()
        req.headers["Origin"] = self.origin
        req.headers["Content-Type"] = "application/json"
        req.headers["Content-Length"] = str(len(raw))
        req.path, req.command = "/panel/" + self.project + tail, "POST"
        req.rfile, req.reply = BytesIO(raw), Mock()
        req.do_POST()
        return req.reply.call_args.args

    @contextmanager
    def capture(self, folder, *_):
        self.trace.append("capture-start")
        (folder / "capture-clock.jsonl").write_text(json.dumps({"event":"capture_batch","start_ns":self.now})+"\n")
        (folder / "capture.pcapng").write_bytes(b"fixture")
        try:
            yield Mock(poll=lambda: None)
        finally:
            self.trace.append("capture-stop")

    def wait_until(self, deadline, cancelled, capture=None):
        self.assertTrue(self.held)
        self.assertFalse(cancelled.is_set())
        self.trace.append(("settle" if capture else "cooldown", (deadline-self.now)//10**6))
        self.now = deadline

    def rx_tail(self, log, tail, capture, stop):
        self.assertFalse(stop.is_set())
        self.assertTrue(self.held)
        self.trace.append(("rx_tail", (tail["deadline_mono_ns"]-self.now)//10**6))
        if self.capture_error:
            raise ValueError("injected RX capture failure")
        self.now = tail["observed_end_mono_ns"] = tail["deadline_mono_ns"]

    def delivery(self, folder, run, *, selection_ns):
        self.assertTrue(self.held)
        self.trace.append("collect")
        self.assertEqual(selection_ns[1]-selection_ns[0], 350_000_000)
        return {"run": run, "pairs": []}

    def operate(self, _):
        self.assertTrue(self.held)
        self.now += 125_000_000
        self.trace.append("measure")
        def apply(node, stream, changes, event):
            event.update(node="kc-01", stream=stream, changes=[dict(field="start", before=False, after=True)])
            return {"values":[True]}
        self.panel.dataset_command.side_effect = apply
        path = "/node/" + self.node + "/dataset"
        body = {"stream":"commands", "revision":1, "values":[True], "run":self.run_id}
        self.assertEqual(self.post(path, body)[0], 200)
        self.assertEqual(self.post(path, dict(body, run=uuid4().hex))[0], 409)
        self.assertEqual(self.post("/project-qos", {})[0], 409)
        self.now += 225_000_000
        code, result = self.post("/scenario-runs/" + self.run_id + "/stop", {})
        self.assertEqual((code,result["phase"]), (200,"rx_tail"))
        self.assertEqual(self.post(path, body)[0], 409)
        self.panel.dataset_command.assert_called_once()
        return True

    def record(self):
        code, item = self.post("/scenario-runs/manual", {})
        self.assertEqual(code, 200, item)
        self.run_id = item["id"]
        worker = lifecycle.Thread.call_args.kwargs
        with patch.object(self.runs.cancelled, "wait", side_effect=self.operate):
            worker["target"](*worker["args"])
        self.assertFalse(self.held)
        folder = self.runs.root / self.run_id
        status = self.runs.status()
        artifact = json.loads((folder / "run.json").read_bytes())
        validate_run(artifact, folder)
        self.assertEqual(status["artifact_schema_version"], "1.1.0")
        return status, artifact

    def test_routes_worker_dual_artifact_and_ordered_lease_release(self):
        status, artifact = self.record()
        self.assertEqual(self.trace, ["lock","capture-start",("settle",2000),"measure",("rx_tail",1000),
                                     "capture-stop","collect",("cooldown",2000),"release"])
        metadata = artifact["metadata"]
        self.assertEqual((status["status"],metadata["status"],metadata["topology"]), ("completed","completed","generic"))
        self.assertEqual(metadata["window"]["measure_s"], .350)
        self.assertEqual(metadata["actions"]["count"], 1)
        self.assertEqual(self.runs.manual_actions(self.run_id)["actions"][0]["t_ms"], 125)
        base = self.panel.scenario_dir / status["replay_scenario_id"]
        script = (base / "replay.goose").read_text(encoding="utf-8")
        self.assertIn("warmup(2000)\nrx_tail(1000)\ncooldown(2000)\n", script)
        saved = json.loads(base.with_suffix(".json").read_bytes())
        code, checked = self.post("/scenarios/check", {"name":"verified","script":script,"revision":0})
        self.assertEqual(code, 200)
        self.assertEqual(checked["scenario"]["actions"], saved["scenario"]["actions"])
        self.assertEqual(saved["scenario"]["actions"][0]["at_ms"], 125)
        with ZipFile(self.runs.root / (self.run_id + ".zip")) as archive:
            for name in ("replay.goose", "replay.json"):
                self.assertEqual(archive.read(name), (base / name).read_bytes())
            self.assertEqual(json.loads((base / "replay.json").read_bytes()), saved["scenario"])
            self.assertEqual(json.loads(archive.read("run.json")), artifact)

    def test_capture_fault_preserves_failed_run_and_releases_last(self):
        self.capture_error = True
        status, artifact = self.record()
        self.assertEqual((status["status"],artifact["metadata"]["status"]), ("failed","failed"))
        self.assertIn("injected RX capture failure", status["error"])
        self.assertEqual(self.trace[-1], "release")
        self.assertTrue(status["archive"])

    def test_quiet_recording_has_no_fabricated_replay(self):
        def finish(_):
            self.now += 350_000_000
            self.assertEqual(self.post("/scenario-runs/" + self.run_id + "/stop", {})[0], 200)
            return True
        with patch.object(self, "operate", finish):
            status, artifact = self.record()
        self.assertEqual(status["status"], "completed")
        self.assertEqual(artifact["metadata"]["actions"]["count"], 0)
        self.assertIsNone(artifact["metadata"]["replay_scenario"])
        self.assertFalse(self.panel.scenario_dir.exists())

    def test_failing_postflight_callback_releases_measurement_lease(self):
        def fail(error):
            self.assertIsNone(error)
            self.assertTrue(self.held)
            self.assertTrue((folder / "project-isolation-after.json").is_file())
            raise ValueError("archive destination unavailable")
        folder = self.runs.root / "probe"
        with self.assertRaisesRegex(ValueError, "archive destination unavailable"):
            with project_isolation.run_guard(self.project, folder, switch=False, qos_panel=None) as guard:
                guard.on_postflight = fail
        self.assertFalse(self.held)
        self.assertEqual(self.trace, ["lock","release"])
