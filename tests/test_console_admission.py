"""Offline checks for server-side write admission and live readback snapshots."""
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import background_node as bg
import lab_metrics
import lab_panel
import project_qos
from scenario_lifecycle import ScenarioRuns
import stand_console


class ConsoleAdmissionTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.panel = Mock()
        self.panel.args = SimpleNamespace(project=bg.CASCADE, state=state)
        self.runs = self.panel.scenario_runs = ScenarioRuns(self.panel)
        self.origin = "http://localhost"
        self.handler = lab_panel.handler(SimpleNamespace(root=ROOT, origin=self.origin), [self.panel])

    def request(self, method, path, body=None):
        request = self.handler.__new__(self.handler)
        request.headers = Message()
        data = json.dumps(body).encode() if body is not None else b""
        request.headers["Content-Type"] = "application/json"
        request.headers["Content-Length"] = str(len(data))
        request.headers["Origin"] = self.origin
        request.path = "/panel/" + bg.CASCADE + path
        request.command = method
        request.rfile = BytesIO(data)
        request.reply = Mock()
        getattr(request, "do_" + method)()
        return request.reply.call_args.args

    def test_settings_routes_without_query_require_measurement_lease(self):
        with patch.object(stand_console, "shared_lease", side_effect=stand_console.ConsoleLocked("busy")):
            for path in ("/project-qos", "/common-qos", "/node/" + str(uuid4()) + "/ovs",
                         "/node/" + str(uuid4()) + "/topology", "/scenarios"):
                for suffix in ("", "?stand=1", "?stand=0"):
                    with self.subTest(path=path, suffix=suffix):
                        self.assertEqual(self.request("POST", path + suffix, {})[0], 409)
        self.panel.configure_ovs.assert_not_called()
        self.panel.change_node.assert_not_called()
        if sys.platform.startswith("linux"):
            import fcntl
            lease = self.panel.args.state / "measurement.lock"
            with lease.open("wb") as fd, patch.object(stand_console, "LEASE", lease):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for path in ("/project-qos", "/node/" + str(uuid4()) + "/ovs"):
                    self.assertEqual(self.request("POST", path, {})[0], 409)

    def test_only_own_running_manual_recording_can_edit_dataset_under_exclusive_lease(self):
        run, node = uuid4().hex, str(uuid4())
        folder = self.runs.root / run
        folder.mkdir(parents=True)
        status = {"id": run, "mode":"manual", "status":"running", "project": bg.CASCADE, "capture_start_ns":1}
        self.runs.status = Mock(return_value=status)
        self.runs.manual_runtimes = {node:{"run":"device-instance"}}
        self.panel.dataset_command.return_value = {"values":[True]}
        def submit(ident):
            return self.request("POST","/node/"+node+"/dataset",
                                {"stream":"cmd","run":ident,"revision":0,"values":[True]})[0]
        with patch.object(stand_console,"shared_lease",side_effect=stand_console.ConsoleLocked("busy")) as lease:
            self.assertEqual(submit(run), 200)
            lease.assert_not_called()
            for foreign in ("", uuid4().hex):
                self.assertEqual(submit(foreign), 409)
            status["project"] = bg.STAR
            self.assertEqual(submit(run),409)
            status.update(project=bg.CASCADE,mode="scenario")
            self.assertEqual(submit(run),409)
            self.panel.dataset_command.assert_called_once()

        self.panel.identify.return_value = {"name":"device","status":"started"}
        self.panel.device_config.return_value = {
            "device":{"device_id":"device"}, "experiment":{"experiment_id":"test"},
            "publications":[{"stream_id":"cmd","dataset":[{"name":"signal","type":"BOOLEAN"}]}]}
        changes = {"run":run,"revision":0,"values":[True],"stream":"cmd"}
        event = {"_expected_runtimes":self.runs.manual_runtimes}
        with patch.object(lab_panel,"discover_container",return_value="cid"), patch.object(
                lab_panel,"remote_run",side_effect=["inventory","restarted-device"]):
            observed = lab_panel.Panel.dataset_command(self.panel,node,"cmd",changes,event)
        self.assertIn("error", observed)
        self.panel.runtime_command.assert_not_called()

    def test_summary_never_collects_tc_and_carries_only_matching_timestamped_readback(self):
        sample = {"revision":"observed", "intent":project_qos.default_intent(), "ports":[]}
        with patch.object(project_qos, "get", return_value=sample) as collector:
            status, data = self.request("GET", "/project-qos?mode=summary")
            self.assertEqual(status,200)
            self.assertIsNone(data["readback"])
            self.assertIsNone(data["revision"])
            collector.assert_not_called()
            status, full = self.request("GET", "/project-qos?mode=full")
            self.assertEqual(status,200)
            self.assertTrue(full["readback_at"])
            status, data = self.request("GET", "/project-qos?mode=summary")
            self.assertEqual(data["readback"], full)
            self.assertEqual(data["revision"], "observed")
            collector.assert_called_once()
            changed = dict(project_qos.default_intent(), profile_id="nps-10")
            with patch.object(project_qos,"intent_for",return_value=changed):
                self.assertIsNone(self.request("GET", "/project-qos?mode=summary")[1]["readback"])
            collector.assert_called_once()

    def test_lock_status_and_each_admission_check_observe_the_current_owner(self):
        jobs=self.handler.live_jobs
        with patch.object(stand_console,"exclusive_owner",side_effect=[False,1234,False,1235]) as observe:
            free=self.request("GET","/console-lock")[1]
            busy=self.request("GET","/console-lock")[1]
            self.assertNotEqual(free["generation"],busy["generation"])
            self.assertEqual(busy["owner"],1234)
            self.assertTrue(busy["blocked"])
            with jobs.admission_check(self.panel):
                pass
            with self.assertRaises(stand_console.ConsoleLocked), jobs.admission_check(self.panel):
                pass
            self.assertEqual(observe.call_count,4)

    def test_cache_ttl_and_parallel_readers_do_not_hold_the_cache_lock_during_refresh(self):
        clock=[0]
        cache=stand_console.SnapshotCache(clock=lambda:clock[0])
        key=("project","qos")
        read=Mock(return_value=1)
        self.assertEqual(cache.read(key,read),1)
        clock[0]=1.4
        self.assertEqual(cache.read(key,read),1)
        read.assert_called_once()
        clock[0]=1.6
        started,release=Event(),Event()
        def refresh():
            started.set()
            release.wait(5)
            return 2
        worker=Thread(target=cache.read,args=(key,refresh))
        worker.start()
        self.assertTrue(started.wait(2))
        try:
            self.assertEqual(cache.read(key,read),1)
            self.assertEqual(cache.read(("other","qos"),lambda:42),42)
            cache.forget_project("project")
        finally:
            release.set()
            worker.join(3)
        self.assertIsNone(cache.peek(key))
        self.assertEqual(cache.peek(("other","qos")),42)

    def test_link_and_rolling_port_samples_report_l1_l2_and_average_size(self):
        s=lab_metrics.PortLoadWindow()
        s.add(0,1,0,0)
        s.add(100_000_000,1,1500,1)
        row=s.rates()["100ms"]
        self.assertEqual((row["bps"],row["tx_l2_bps"],row["avg_frame_bytes"]),(121920,120000,1500))
        h=lab_metrics.TapHistory()
        def stats(b,n):
            return {k:{"bytes":b,"packets":n,"dropped":0} for k in ("rx","tx")}
        h.add(1,1,stats(0,0),100000000)
        h.add(2,1,stats(1500,1),100000000)
        e=h.latest["egress"]
        self.assertEqual((e["tx_bps"],e["tx_l2_bps"],e["avg_frame_bytes"]),(12192,12000,1500))
        self.assertEqual(e["utilization_pct"],12192*100/100000000)
        h.add(3,1,stats(1500,1),100000000)
        self.assertIsNone(h.latest["egress"]["avg_frame_bytes"])
