"""Event phase contracts and an offline execution through the normal scenario worker."""
from contextlib import contextmanager, nullcontext
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import scenario_lifecycle as lifecycle
from lab_ovs import Snapshot
from matrix_runner import plan_series
from run_scenario import load_scenario, scenario_script, scenario_window, script_document
from scenario_delivery import event_tx_start


ACTION = 'at(50, "kc-01", "commands", [true])\n'


class EventPhases(unittest.TestCase):
    def test_roundtrip_legacy_independent_defaults_and_millisecond_precision(self):
        old = script_document("events", ACTION)
        self.assertNotIn("window", old)
        self.assertEqual(scenario_script(old), ACTION)
        self.assertEqual(scenario_window(old), {"settle_s": 2, "rx_tail_s": 1, "cooldown_s": 2})
        stationary = plan_series()["timing"]
        self.assertEqual((stationary["settle_s"], stationary["rx_tail_s"]), (5, 1))
        script = "warmup(123)\nrx_tail(234)\ncooldown(0)\n" + ACTION
        document = script_document("events", script)
        self.assertEqual(scenario_window(document), {"settle_s": .123, "rx_tail_s": .234, "cooldown_s": 0})
        self.assertEqual(scenario_script(document), script)
        for value in (old, document):
            name, actions = load_scenario(json.dumps(value), allow_names=True)
            self.assertEqual((name, actions[0].at_ms), ("events", 50))

    def test_reject_duplicate_directives_and_invalid_json_values(self):
        for script in ("warmup(0)\nwarmup(1)", "rx_tail(1.5)", "cooldown(-1)", "warmup(600001)"):
            with self.subTest(script=script), self.assertRaises(ValueError):
                script_document("events", script + "\n" + ACTION)
        for window in ({"settle_s": True}, {"rx_tail_s": .0001}, {"cooldown_s": -1}, {"cooldown_ms": 2000}):
            with self.subTest(window=window), self.assertRaises(ValueError):
                load_scenario(json.dumps(dict(script_document("events", ACTION), window=window)), allow_names=True)

    def test_panel_check_save_and_recheck_preserve_window_in_both_source_formats(self):
        from lab_panel import Panel
        panel = object.__new__(Panel)
        panel.scenario_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        panel.scenario_lock = Lock()
        panel.stream_catalog = Mock(return_value={"streams": [{"node_id": str(uuid4()), "publisher": "kc-01",
                "stream_id": "commands", "dataset": [{"name": "start", "type": "BOOLEAN"}]}]})
        script = "warmup(123)\nrx_tail(234)\ncooldown(345)\n" + ACTION
        document = script_document("events", script)
        self.assertEqual(panel.scenarios()["window_defaults"], scenario_window({}))
        for kind, content in (("goose", script), ("json", json.dumps(document))):
            with self.subTest(format=kind):
                body = dict(name="events", source={"format":kind, "content":content}, revision=0)
                self.assertEqual(panel.save_scenario(body, check=True)["scenario"], document)
                stored = panel.save_scenario(body)
                self.assertEqual(panel.checked_scenario(stored["id"], stored["revision"])["scenario"], document)

    def test_worker_orders_event_phases_around_capture_and_collection(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runs = lifecycle.ScenarioRuns(Mock(args=SimpleNamespace(state=folder, project=str(uuid4()),
                                               root=ROOT, bridge="br", gns3="unused")))
        item = {"id": uuid4().hex, "mode": "scenario", "deadlines": {},
                "window": {"settle_s": .123, "measure_s": .05, "rx_tail_s": .234, "cooldown_s": .345}}
        folder = runs.root / item["id"]
        folder.mkdir(parents=True)
        (folder / "scenario.json").write_text(json.dumps(script_document("events", ACTION)))
        # All times below are VM monotonic nanoseconds. Advancing the clock is local to this test.
        now = 1_000_000_000
        origin = 2_000_000_000
        last_event = origin + 50_000_000
        trace = []
        def wait(seconds):
            nonlocal now
            now += round(seconds * 1e9)

        cancelled = Mock()
        cancelled.is_set.return_value = False
        cancelled.wait.side_effect = wait
        self.enterContext(patch.object(lifecycle.time, "monotonic_ns", lambda: now))
        capture = Mock()
        capture.poll.return_value = None

        @contextmanager
        def capturing(*_):
            trace.append(("capture-start", now))
            yield capture
            trace.append(("capture-stop", now))
            (folder / "capture-clock.jsonl").write_text(json.dumps(
                {"event": "capture_finished", "start_ns": 10, "end_ns": now + 10}) + "\n")

        def stage(opts, **kwargs):
            self.assertEqual(opts.lead_ms, 15_123)
            opts.journal.write_text(json.dumps({"event": "plan_ready", "id": "p", "offsets_ns": {"n": 0},
                                                "actions": {"n": [{"stream": "commands", "deadline_ns": last_event}]}}))
            return "p", origin, {}

        def tail(clock, data, process, control):
            self.assertIs(process, capture)
            self.assertEqual(data["deadline_mono_ns"] - now, 234_000_000)
            wait(.234)
            data["observed_end_mono_ns"] = now

        def observe(item, status, **changes):
            if "phase" in changes:
                trace.append((changes["phase"], now))
            return dict(item, status=status, **changes)

        timing = {"status": "complete", "groups": [{"host_deadline_ns": last_event, "steps": [
            {"step": 1, "node": "n", "status": "applied", "apply_lateness_ns": [0, 0]}]}]}
        device = {"run": "dev-1-1", "container": "n", "log": "log", "name": "kc-01"}
        runs.panel.controller.return_value = {"status": "opened"}
        runs.panel.scenario_bridges.return_value = ["br"]
        runs.panel.scenario_ports.return_value = ({"br": Snapshot({}, {}, {}, [], None, {}, "r")}, {})
        runs.panel.request.return_value = []
        runs.panel.switch_mappings.return_value = {}
        runs.panel.artificial_delays.return_value = []
        runs.panel.kernel_link.return_value = None
        processes = Mock(returncode=0)
        processes.poll.return_value = 0
        def finished():
            nonlocal now
            now = last_event
            return json.dumps({"status": "completed", "verified": True, "last_applied": [now, 1],
                               "last_decision": [now, 1]}), ""
        processes.communicate.side_effect = finished
        for name, result in dict(ready={}, snapshot={"n": device}, publication_targets=("",{}), clock_targets={},
                                 snapshot_qos={"revision":"r"}, boundary_counters={}, tap_counters={},
                                 collect={"n": ""}, stop_nodes=None).items():
            self.enterContext(patch.object(runs, name, return_value=result))
        for name, callback in dict(capture=capturing, update=observe, wait_capture_tail=tail,
                                   stop_active_traffic=lambda *_: {"active_end_mono_ns": now,
                                                                 "active_end_ns": now}).items():
            self.enterContext(patch.object(runs, name, callback))
        self.enterContext(patch.object(lifecycle, "Thread"))
        self.enterContext(patch.object(lifecycle, "urlopen", return_value=io.BytesIO(b"ready\n")))
        self.enterContext(patch.object(lifecycle, "traffic_stream", return_value=nullcontext(Mock())))
        self.enterContext(patch.object(lifecycle, "visual_ports", return_value=None))
        self.enterContext(patch.object(lifecycle, "stage", stage))
        self.enterContext(patch.object(lifecycle, "clock_snapshot", return_value={"boot_id": "boot"}))
        self.enterContext(patch.object(lifecycle, "resolve_project", return_value=("project", [], {"n": device})))
        self.enterContext(patch.object(lifecycle.subprocess, "Popen", return_value=processes))
        self.enterContext(patch.object(lifecycle, "analyze", return_value=timing))
        self.enterContext(patch.object(lifecycle, "deadline_verdict", return_value={"status": "verified"}))
        self.enterContext(patch.object(lifecycle, "mandatory_checks", return_value={"status": "passed"}))
        _, status, error = runs.run(item, cancelled, ["br"], Mock())
        self.assertEqual((status, error), ("completed", None))
        times = dict(trace)
        self.assertEqual([p for p, _ in trace], ["capture-start", "armed", "settle", "measure", "quiescing",
                                                "rx_tail", "capture-stop", "cooldown"])
        self.assertEqual(times["measure"] - times["settle"], 123_000_000)
        self.assertEqual(times["capture-stop"] - times["rx_tail"], 234_000_000)
        self.assertEqual(now - times["cooldown"], 345_000_000)
        archived = json.loads((folder / "traffic-phases.json").read_bytes())
        self.assertEqual(archived["measure_end_mono_ns"] - archived["measure_start_mono_ns"], 50_000_000)
        self.assertEqual(archived["drain_duration_lower_bound_ns"], 234_000_000)

    def test_analyzer_excludes_arming_and_warmup_for_new_recordings(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "clock-before.json").write_text('{"monotonic_offset_ns":0}')
        phases = {"measure_start_mono_ns": 500, "measure_end_mono_ns": 570, "active_end_mono_ns": 600}
        batch = dict(event="capture_batch", start_before_wall_ns=400, start_mono_ns=404, start_ns=1402,
                     end_mono_ns=604, end_ns=1602)
        self.assertEqual(event_tx_start(root, phases, [{"timens_offsets": ["monotonic 0 0"]}, batch]), 1498)
