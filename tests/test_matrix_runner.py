import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import live_contract as live
import matrix_runner as runner
import matrix_runtime as runtime
import matrix_window as window
from matrix_topology import DESCRIPTORS, ports_for
from run_artifact import evidence, render_run
from test_run_artifact import BINARY, DEVICE, END, KC, NS, START, fixture, goose, trace


def audit_with_changed_eth0(node, live_mac, topology="star"):
    """Run real preflight against five synthetic netns/GNS3 identities, without a running VM."""
    project, _, bridges = DESCRIPTORS[topology]
    registry = {}
    addresses = {}
    for index, name in enumerate((*runtime.DEVICE_NAMES, "bg-01"), 1):
        cid = f"{index:064x}"
        address = f"02:42:00:00:00:{index:02x}"
        registry[name] = dict(
            name=name, node_type="docker", status="started", node_id=f"00000000-0000-4000-8000-{index:012x}",
            properties={"container_id": cid, "mac_address": address},
        )
        addresses[cid] = live_mac if name == node else address
    nodes = list(registry.values()) + [dict(node_type="cloud", name=name) for name in bridges]
    containers = [{"name": f"GNS3.{name}.{project}", "id": n["properties"]["container_id"]}
                  for name, n in registry.items()]

    def ip(*args, **kwargs):
        binary, operation, cid, *command = args
        if (binary, operation, command) != ("docker", "exec", ["ip", "-j", "link", "show", "dev", "eth0"]):
            raise AssertionError(f"Unexpected preflight command {args}")
        if addresses[cid] is None:
            raise subprocess.CalledProcessError(1, args, stderr="eth0 not found")
        return json.dumps([{"ifname": "eth0", "link_type": "ether", "address": addresses[cid]}])

    with (
        patch.object(runtime, "guest_uuid", return_value=str(runtime.DEV)),
        patch.object(runtime, "panel_lock", return_value=dict(status_known=True, blocked=False)),
        patch.object(runtime.isolation, "_api", side_effect=[[dict(project_id=project, status="opened")], nodes]),
        patch.object(runtime.isolation, "_containers", return_value=containers),
        patch.object(runtime, "run", side_effect=ip),
        patch.object(runtime, "read_matrix", side_effect=AssertionError("Incomplete MAC audit passed")),
    ):
        return runtime.preflight(topology, guarded=True)


class FakeRuntime:
    """No network or shell. All simulated project operations require one owned lease."""

    def __init__(self):
        self.opened = "cascade"
        self.owner = None
        self.actions = []
        self.fail = None

    @contextlib.contextmanager
    def lease(self):
        if self.owner:
            raise AssertionError("Nested lease")
        self.owner = object()
        try:
            yield self.owner
        finally:
            self.owner = None

    def admit(self, lease, initial):
        assert self.owner is lease and self.opened == initial

    @contextlib.contextmanager
    def guard(self, name, folder, lease):
        assert lease is self.owner and self.owner is not None
        self.actions.append(("guard", name))
        self.opened = name
        folder.mkdir(exist_ok=True)
        for label in ("before", "after"):
            runner.write_json(folder / f"project-isolation-{label}.json", {"topology": name})
        yield

    def require_ready(self, name):
        assert self.opened == name and self.owner
        return dict(project_id=DESCRIPTORS[name][0], passed=True)

    def console_lock(self, name):
        assert name == self.opened and self.owner is None
        return dict(measurement_active=False, blocked=False)

    def measure(self, win, timing, folder, ready, cancelled, notify):
        assert self.owner and self.opened == win["topology"]
        if self.opened == self.fail:
            raise TimeoutError("Mock sampling deadline")
        self.actions.append(("source" if win["generator_invoked"] else "passive", self.opened))
        result = fixture(folder, self.opened, win["percent"])
        return {k: v for k, v in result.items() if k not in ("outcomes", "final_ac5_readback")}


class CaptureFailures(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.processes = {}
        self.early_exit = False
        self.enterContext(patch.object(window.os, "geteuid", return_value=0, create=True))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=self.start_capture))

    def start_capture(self, cmd, *, stdout, stderr, env):
        label = Path(stdout.name).stem
        proc = Mock(args=cmd, returncode=None)
        proc.poll.side_effect = lambda: proc.returncode
        def finish(_sig):
            proc.returncode = 0
            stderr.write(b"0 packets dropped by kernel\n")
            stderr.flush()

        proc.send_signal.side_effect = finish
        self.processes[label] = proc
        stderr.write(b"tcpdump: listening on fixture\n")
        if label == "kc":
            stdout.write(b"capture header")
            stdout.flush()
            stderr.write(b"fixture capture diagnostic\n")
            if self.early_exit:
                proc.returncode = 23
        stderr.flush()
        return proc

    def captures(self):
        macs = {"kc-01":"02:00:00:00:00:01", "bg-01":"02:00:00:00:00:02"}
        return window.captures(ports_for("cascade"), self.folder, macs)

    def test_dead_tcpdump_with_ready_marker_aborts_before_measurement(self):
        self.early_exit = True
        with self.assertLogs("command_output", level="ERROR"), self.assertRaises(subprocess.CalledProcessError) as raised:
            with self.captures():
                self.fail("A dead capture must not admit the measurement")
        self.assertEqual(raised.exception.returncode, 23)
        self.assertIn("fixture capture diagnostic", str(raised.exception))
        self.assertIn("kc.pcap", str(raised.exception))
        self.assertEqual((self.folder / "kc.pcap").read_bytes(), b"capture header")

    def test_failed_capture_is_logged_if_measurement_also_fails(self):
        with self.assertLogs("command_output", level="ERROR") as logged:
            with self.assertRaisesRegex(ValueError, "source failed"), self.captures():
                self.processes["kc"].returncode = 23
                raise ValueError("source failed")
        self.assertIn("fixture capture diagnostic", "\n".join(logged.output))
        self.assertIn("kc.pcap", "\n".join(logged.output))
        self.assertEqual(self.processes["canary"].returncode, 0)

    def test_netns_address_selects_tcpdump_source_and_canary_has_no_mac_filter(self):
        live_mac = "02:00:00:00:00:37"
        report = audit_with_changed_eth0("kc-01", live_mac)
        self.assertFalse(report["passed"])
        row = report["mac_audit"]["kc-01"]
        self.assertNotEqual(row["registry_mac"], live_mac)
        self.assertEqual((row["live_mac"], row["mac_filter_source"]), (live_mac, "container_netns"))
        roles = ports_for("star")
        with window.captures(roles, self.folder, report["macs"]):
            for role in ("kc", "uso1", "uso2", "uso3", "canary"):
                cmd = self.processes[role].args
                self.assertEqual(cmd[-1], "ether proto 0x88b8" if role == "canary" else f"ether src {live_mac}")
                self.assertEqual(cmd[cmd.index("-i") + 1], roles["kc" if role == "canary" else role][1])
                self.assertEqual(cmd[cmd.index("-Q") + 1], "in" if role in ("kc", "canary") else "out")
        self.assertEqual(self.processes["canary"].returncode, 0)


class PairedMatrix(unittest.TestCase):
    def test_each_mac_mismatch_or_missing_netns_archives_failure_before_window(self):
        plan = runner.plan_series(topologies=["star"], levels=[30], repeats=1)
        for node in (*runtime.DEVICE_NAMES, "bg-01"):
            for address in ("02:00:00:00:00:37", None):
                with self.subTest(node=node, netns=address):
                    folder = self.folder / (node + ("-mismatch" if address else "-missing"))
                    report = audit_with_changed_eth0(node, address)
                    self.assertFalse(report["passed"])
                    self.assertEqual(set(report["mac_audit"]), {*runtime.DEVICE_NAMES, "bg-01"})
                    row = report["mac_audit"][node]
                    self.assertIsNotNone(row["registry_mac"])
                    self.assertNotEqual(row["registry_mac"], address)
                    self.assertEqual(row["live_mac"], address)
                    source = "container_netns" if address else "gns3_registry_fallback"
                    self.assertEqual(row["mac_filter_source"], source)
                    self.assertEqual(report["macs"][node], address or row["registry_mac"])
                    real_ready = self.runtime.require_ready

                    def require(name):
                        if name == "star":
                            return runtime.Runtime.require_ready(name)
                        return real_ready(name)

                    with (
                        patch.object(runtime, "preflight", return_value=report),
                        patch.object(self.runtime, "require_ready", side_effect=require),
                        patch.object(self.runtime, "measure", side_effect=AssertionError("Measurement started")) as measure,
                        self.assertRaises(runtime.PreflightFailure),
                    ):
                        runner.execute_series(plan, folder, runtime=self.runtime)
                    measure.assert_not_called()
                    receipt = json.loads((folder/"01-star-30"/"preflight-failed.json").read_bytes())
                    self.assertEqual(receipt["mac_audit"][node], row)
                    self.assertEqual(receipt["phase"], "prepare")
                    self.assertIn(node, receipt["error"])
                    index = json.loads((folder/"matrix-index.json").read_bytes())
                    self.assertEqual((index["status"], index["windows"]), ("failed", []))
                    self.assertTrue((folder/index["restoration"]["path"]).is_file())
                    self.assertIsNone(self.runtime.owner)

    def test_child_failure_preserves_exit_code_and_both_streams_in_log_and_receipt(self):
        program = "import sys; print('port lookup'); print('no such port', file=sys.stderr); sys.exit(2)"
        with self.assertLogs("command_output", level="ERROR") as log:
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                runtime.run(sys.executable, "-c", program)
        error = raised.exception
        self.assertEqual(error.returncode, 2)
        self.assertEqual(error.stdout.strip(), "port lookup")
        self.assertEqual(error.stderr.strip(), "no such port")
        for message in (str(error), log.output[0]):
            self.assertIn("stdout: port lookup", message)
            self.assertIn("stderr: no such port", message)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.runtime = FakeRuntime()

    def test_default_dry_run_and_budget(self):
        with (
            patch("subprocess.Popen", side_effect=AssertionError("not offline")),
            patch.object(sys, "argv", ["matrix", "--dry-run"]),
        ):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                runner.main()
        lines = out.getvalue().splitlines()
        self.assertIn("windows=30 switches=30", lines[-2])
        self.assertIn("windows_s=1140 switches_s=600 total_s=1740", lines[-1])
        plan = runner.plan_series(topologies=["star", "cascade"])
        self.assertEqual(len(plan["windows"]), 30)
        for i in range(0, 30, 2):
            a, b = plan["windows"][i : i + 2]
            self.assertEqual((a["topology"], b["topology"]), ("cascade", "star"))
            self.assertEqual((a["percent"], a["pair"], a["repeat"]), (b["percent"], b["pair"], b["repeat"]))
            self.assertEqual(a["frame_bytes"], live.MATRIX_FRAME_BYTES)
            self.assertEqual(a["rate_kbps"], live.matrix_rate_kbps(a["percent"]))
            self.assertEqual(a["generator_invoked"], a["percent"] > 0)

    def test_invalid_load_or_edited_frame_rejected_before_lease(self):
        for bad in (96, 110, -5, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                runner.plan_series(levels=[bad])
        p = runner.plan_series()
        p["windows"][0]["frame_bytes"] = 64
        with patch.object(self.runtime, "lease", side_effect=AssertionError), self.assertRaises(ValueError):
            runner.execute_series(p, self.folder, runtime=self.runtime)
        self.assertFalse((self.folder / "matrix-index.json").exists())

    def test_all_window_receipts_share_lease_and_restore(self):
        plan = runner.plan_series(levels=[0, 30], repeats=1, measure_s=2)
        index = runner.execute_series(plan, self.folder, runtime=self.runtime)
        self.assertEqual(
            self.runtime.actions,
            [
                ("guard", "cascade"),
                ("passive", "cascade"),
                ("guard", "star"),
                ("passive", "star"),
                ("guard", "cascade"),
                ("source", "cascade"),
                ("guard", "star"),
                ("source", "star"),
                ("guard", "cascade"),
            ],
        )
        self.assertFalse(self.runtime.owner)
        self.assertEqual(index["status"], "warn")
        self.assertEqual(len(index["windows"]), 4)
        for win in index["windows"]:
            rec = json.loads((self.folder / win["artifact"]["path"]).read_bytes())
            self.assertEqual(len(rec), 8)
            self.assertEqual(rec["background"]["generator_invoked"], bool(win["percent"]))
        self.assertFalse(
            json.loads((self.folder / index["final_ac5_readback"]["path"]).read_bytes())["console_lock"][
                "blocked"
            ]
        )

    def test_star_timeout_restores_cascade_with_same_lease(self):
        self.runtime.fail = "star"
        plan = runner.plan_series(levels=[0], repeats=1, measure_s=2)
        with self.assertRaises(TimeoutError):
            runner.execute_series(plan, self.folder, runtime=self.runtime)
        index = json.loads((self.folder / "matrix-index.json").read_bytes())
        self.assertEqual(index["status"], "failed")
        self.assertEqual(self.runtime.opened, "cascade")
        self.assertIsNone(self.runtime.owner)
        self.assertTrue((self.folder / index["restoration"]["path"]).is_file())

    def test_cancellation_restores_cascade_from_stationary_star(self):
        plan = runner.plan_series(topologies=["star"], levels=[0], repeats=1, measure_s=2, stationary=True)
        self.assertEqual(plan["switches"], 1)
        self.runtime.opened = "star"
        with (
            patch.object(self.runtime, "measure", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            runner.execute_series(plan, self.folder, runtime=self.runtime)
        self.assertEqual(self.runtime.opened, "cascade")
        idx = json.loads((self.folder / "matrix-index.json").read_bytes())
        self.assertEqual(idx["status"], "cancelled")
        self.assertIsNone(self.runtime.owner)

    def test_closed_project_preflight_never_takes_lease_or_opens_project(self):
        with (
            patch.object(runtime, "guest_uuid", return_value=str(runtime.DEV)),
            patch.object(runtime, "panel_lock", return_value=dict(status_known=True, blocked=False)),
            patch.object(runtime.isolation, "_lease", side_effect=AssertionError("read-only")),
            patch.object(
                runtime.isolation,
                "_api",
                return_value=[dict(project_id=DESCRIPTORS["cascade"][0], status="opened")],
            ) as api,
        ):
            row = runtime.preflight("star")
            api.assert_called_once_with(runtime.isolation.DEFAULT_GNS3, "")
        self.assertFalse(row["passed"])
        self.assertEqual(row["opened_projects"], [DESCRIPTORS["cascade"][0]])

    def test_readback_uses_kernel_class_and_qdisc_options_without_counters(self):
        role = {"kc": ("br0", "tap0")}
        q = [
            dict(
                kind="htb",
                root=True,
                options={"direct_packets_stat": 5},
                bytes=11,
                packets=1,
                drops=0,
                overlimits=4,
            )
        ]
        q.extend(
            dict(
                kind="bfifo",
                parent="10:" + str(i + 1),
                options={"limit": 8192},
                bytes=50,
                packets=2,
                drops=0,
                overlimits=0,
            )
            for i in range(4)
        )
        with (
            patch.object(window, "run", side_effect=[json.dumps(q), "[]"]),
            patch("pathlib.Path.read_text", return_value="12"),
        ):
            a = window.queue_snapshot(role)
        q[2].update(packets=3, overlimits=1)
        with (
            patch.object(window, "run", side_effect=[json.dumps(q), "[]"]),
            patch("pathlib.Path.read_text", return_value="12"),
        ):
            b = window.queue_snapshot(role)
        self.assertEqual(a["qdisc_config_hash"], b["qdisc_config_hash"])
        self.assertEqual(window.deltas(a, b)["kc"]["bands"]["Q1"]["overlimits"], 1)
        q[2]["options"]["limit"] += 1
        with (
            patch.object(window, "run", side_effect=[json.dumps(q), "[]"]),
            patch("pathlib.Path.read_text", return_value="12"),
        ):
            c = window.queue_snapshot(role)
        with self.assertRaises(ValueError):
            window.deltas(a, c)

    def test_baseline_requires_passive_evidence_both_sides_and_both_witnesses(self):
        for alias in ("star", "cascade"):
            self.assertEqual(len(ports_for(alias)), 5 if alias == "star" else 7)
        bounds = {}
        for role in ("offered", "delivered", "witness2", "witness3"):
            trace(self.folder, role, [])
            bounds[role] = {"capture_drops": 0}
        ready = {"macs": {"bg-01": "02:42:00:00:00:01", "uso-01": "02:42:00:00:00:02"}}
        result, witnesses = window.background(
            self.folder, dict(generator_invoked=False, rate_kbps=0), 2, 0, 2 * 10**9, ready, bounds
        )
        for side in ("offered", "delivered"):
            self.assertEqual(result[side]["l2_bytes"], 0)
            self.assertEqual(result[side]["frames"], 0)
        self.assertFalse(result["generator_invoked"])
        self.assertEqual([w["matching_bg_frames"] for w in witnesses], [0, 0])

    def test_telemetry_bins_actual_fields_and_rejections(self):
        ready = {"containers": {f"uso-0{i}": str(i) for i in range(1, 4)}}
        init = {"log": "/fixture.log", "sample": {"offset": 100, "latest": {}}}

        def fetch(cid, *args):
            if not args:
                return init
            return dict(
                offset=120,
                mono_ns=1002000000,
                mismatch_times={"kc01.commands": [999, 1001, 2000] if args[-1] == 100 else []},
                latest={
                    s: dict(rx_ms=999, tal_ms=3000, sqNum=10, stNum=2, status="active")
                    for s in runtime.STREAMS
                },
            )

        with patch.object(window, "probe", side_effect=fetch), patch.object(window, "wait_until"):
            sampler = window.Telemetry(ready)
            sampler.observe(1000000000, 1, threading.Event())
            series = sampler.finish(self.folder)["pairs"]
        self.assertEqual(len(series), 6)
        for key, row in series.items():
            self.assertEqual(row["timeline"][0]["age_ms"], 3)
            self.assertEqual(row["timeline"][0]["sqNum"], 10)
            self.assertEqual(row["confrev_mismatches"], int(key.endswith("commands")))

    def acquire_passive_fixture(self, *, changed_source=None, clock_samples=None):
        project = DESCRIPTORS["star"][0]
        macs = {name: f"02:42:00:00:00:{i:02x}" for i, name in enumerate((*runtime.DEVICE_NAMES, "bg-01"), 1)}
        macs["uso-01"] = window.TARGETS[project][2]
        ready = dict(
            project_id=project,
            elf_sha256=BINARY,
            device_elf_sha256=DEVICE,
            kc01_sha256=KC["star"],
            macs=macs,
            mac_audit={n: dict(registry_mac=mac, live_mac=mac, mac_filter_source="container_netns")
                       for n, mac in macs.items()},
        )
        doc = fixture(self.folder, "star", 0)
        if changed_source:
            frame = goose("kc01.commands", 1)
            changed_frame = frame[:6] + bytes.fromhex(changed_source.replace(":", "")) + frame[12:]
            # Only the two frames in [START, END) contribute to canary_frames and source MACs.
            packets = [(START-1, frame), (START, changed_frame), (END-1, changed_frame), (END, frame)]
            trace(self.folder, "canary", packets)
            for role in ("kc", "uso1", "uso2", "uso3"):
                trace(self.folder, role, [])
            proof = evidence(self.folder/"kc.stderr", self.folder)
            doc["metadata"].update(inventory=proof, isolation_before=proof, isolation_after=proof)
            doc["telemetry"]["evidence"] = doc["final_ac5_readback"]["summary"] = proof
        else:
            for suffix in ("pcap", "stderr"):
                shutil.copyfile(self.folder/f"kc.{suffix}", self.folder/f"canary.{suffix}")
        plan = runner.plan_series(topologies=["star"], levels=[0], repeats=1, measure_s=2, stationary=True)
        queue = dict(ports=doc["queues"]["ports"], qdisc_config_hash="b" * 64)
        row = dict(
            expected_egress_verified=False, expected_egress_role="uso1", ofports={"uso1": 3}, observed=[]
        )
        bounds = dict.fromkeys(
            ("kc", "uso1", "uso2", "uso3", "canary"),
            dict(start_mono_ns=str(START - NS), end_mono_ns=str(END + 2 * NS), capture_drops=0),
        )
        for role in ("offered", "delivered", "witness2", "witness3"):
            trace(self.folder, role, [])
            bounds[role] = {"capture_drops": 0}
        orig_read_text = Path.read_text

        def io_read(path, *args, **kw):
            if path.name == "boot_id":
                return "00000000-0000-4000-8000-000000000001"
            return orig_read_text(path, *args, **kw)

        times = clock_samples if clock_samples is not None else [
            dict(mono_ns=x, wall_ns=x, span_ns=42) for x in (START - NS, END + 2 * NS)]
        phases = []
        with (
            patch.object(window, "protected", side_effect=AssertionError("OVS write")),
            patch.object(window, "source_window", side_effect=AssertionError("Source called for zero")),
            patch.object(window, "fdb_state", return_value={"br-star": row}),
            patch.object(window, "captures", return_value=contextlib.nullcontext(bounds)),
            patch.object(window, "queue_snapshot", return_value=queue),
            patch.object(window, "git_head", return_value="c" * 40),
            patch.object(window, "Telemetry") as telem,
            patch.object(window, "wait_until"),
            patch.object(window.time, "monotonic_ns", return_value=START),
            patch.object(window, "clock_pair", side_effect=times),
            patch.object(Path, "read_text", io_read),
        ):
            telem.return_value.clocks = []
            telem.return_value.finish.return_value = doc["telemetry"]
            result = window.acquire(
                plan["windows"][0], plan["timing"], self.folder, ready, threading.Event(), phases.append
            )
        self.assertEqual(phases, ["settle", "measure", "rx-tail", "queues", "cooldown"])
        self.assertEqual(result["metadata"]["mac_audit"], ready["mac_audit"])
        result["metadata"] = dict(doc["metadata"], **result["metadata"])
        return render_run(**result, final_ac5_readback=doc["final_ac5_readback"])

    def test_acquire_zero_reads_six_wire_pairs_without_invoking_source_or_adding_routes(self):
        result = self.acquire_passive_fixture()
        self.assertFalse(result["background"]["generator_invoked"])
        for side in ("offered", "delivered"):
            self.assertEqual(result["background"][side]["frames"], 0)
        pairs = result["goose_transport"]["pairs"]
        self.assertEqual(len(pairs), 6)
        self.assertTrue(all(row["matched"] == 4 and row["lost"] == 0 for row in pairs.values()))
        self.assertEqual(result["metadata"]["canary_frames"], 8)
        self.assertEqual(result["metadata"]["canary_source_macs"], ["02:42:00:00:00:01"])

    def test_best_of_k_recovers_from_one_pause_and_records_clock_evidence(self):
        begin, end = START - NS, END + 2 * NS
        samples = [dict(mono_ns=t, wall_ns=t, span_ns=span)
                   for t, span in [(begin - 1, 173_662), (begin, 25_000), (end, 42)]]
        run = self.acquire_passive_fixture(clock_samples=samples)
        clock = run["goose_transport"]["clock"]
        self.assertTrue(clock["suitable_for_latency"])
        self.assertEqual([b["span_ns"] for b in clock["offset_brackets"]], [25_000, 42])
        self.assertTrue(all(set(b) == {"mono_ns", "realtime_ns", "span_ns"} for b in clock["offset_brackets"]))
        evidence = json.loads((self.folder / "clocks.json").read_bytes())
        self.assertEqual([(b["retries"], b["raw_max_bracket_ns"]) for b in evidence["offset_brackets"]],
                         [(1, 173_662), (0, 42)])

    def test_best_of_k_chooses_minimum_after_five_slow_pairs(self):
        spans = [170_000, 42_000, 32_000, 41_999, 55_000]
        pairs = [dict(span_ns=span, mono_ns=i, wall_ns=i+100) for i, span in enumerate(spans)]
        with patch.object(window, "clock_pair", side_effect=pairs) as raw:
            sample = window.sample_clock()
        self.assertEqual(raw.call_count, 5)
        self.assertEqual(sample, dict(pairs[2], retries=4, raw_max_bracket_ns=170_000))

    def test_clock_admission_accepts_equality_and_rejects_one_nanosecond_over(self):
        begin, end = START - NS, END + 2 * NS
        for span, offset, expected in [(100_000, 1_000_000, True), (100_001, 0, False),
                                       (42, 1_000_001, False)]:
            with self.subTest(span=span, offset_range=offset):
                attempts = [dict(mono_ns=begin, wall_ns=begin, span_ns=span)] * (5 if span > 25_000 else 1)
                attempts.append(dict(mono_ns=end, wall_ns=end+offset, span_ns=42))
                run = self.acquire_passive_fixture(clock_samples=attempts)
                self.assertEqual(run["goose_transport"]["clock"]["suitable_for_latency"], expected)

    def test_canary_explains_empty_filtered_tx_without_admitting_the_window(self):
        changed = "76:c2:d2:15:7e:36"
        result = self.acquire_passive_fixture(changed_source=changed)
        self.assertEqual(result["metadata"]["canary_frames"], 2)
        self.assertEqual(result["metadata"]["canary_source_macs"], [changed])
        self.assertTrue(all(pair["tx"] == 0 for pair in result["goose_transport"]["pairs"].values()))
        rules = {rule["id"]: rule for rule in result["outcomes"]["rules"]}
        self.assertEqual(result["outcomes"]["overall"], "fail")
        self.assertEqual(rules["canary_frames"]["status"], "pass")
        self.assertEqual((rules["complete_pairs"]["status"], rules["complete_pairs"]["value"]), ("fail", 0))
        diagnostic = rules["complete_pairs"]["reason"]
        self.assertIn("MAC filter 02:42:00:00:00:01 not seen", diagnostic)
        self.assertIn(changed, diagnostic)


class FixtureRoute(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.configure_route("cascade")

    def configure_route(self, topology):
        self.roles = ports_for(topology)
        self.win = {"topology": topology, "generator_invoked": True}
        project = DESCRIPTORS[topology][0]
        self.target = window.TARGETS[project][2]
        self.ready = dict(project_id=project, macs={"uso-01": self.target})
        self.rows = {bridge: None for bridge, _ in self.roles.values()}
        self.ports = {tap: i for i, (_, tap) in enumerate(self.roles.values(), 1)}
        self.bridges = sorted(self.rows)
        self.calls = []
        self.block = None

    def ovs(self, exe, cmd, *args):
        if cmd == "get":
            _, tap, _ = args
            return str(self.ports[tap])
        bridge = args[0]
        self.assertIn(bridge, self.rows)
        if cmd == "fdb/show":
            output = "port VLAN MAC Age\n LOCAL 0 da:c4:ab:d2:39:49 289\n 3 0 02:42:fc:d6:1c:00 0\n"
            row = self.rows[bridge]
            return output + (f"{row[0]} 0 {self.target} {row[1]}\n" if row else "")
        self.calls.append([cmd, *args])
        self.assertEqual(args[-2:], ("0", self.target))
        if cmd == "fdb/add":
            if self.block == bridge:
                raise ValueError("add failed")
            self.assertIn((bridge, args[1]), self.roles.values())
            self.rows[bridge] = (str(self.ports[args[1]]), "static")
        else:
            self.assertEqual(cmd, "fdb/del")
            self.assertEqual(self.rows[bridge][1], "static")
            self.rows[bridge] = None

    def scope(self):
        return window.fixture_route(self.win, self.ready, self.folder, self.roles)

    def test_passive_window_preserves_dynamic_and_absent_entries(self):
        pre_bridge, pre_tap = self.roles["uso1"]
        preexisting = (str(self.ports[pre_tap]), "8")
        self.rows[pre_bridge] = preexisting
        self.win["generator_invoked"] = False
        initial = self.rows.copy()
        with patch.object(window, "protected", side_effect=self.ovs):
            with self.scope():
                self.assertEqual(self.rows, initial)
        self.assertEqual(self.rows, initial)
        self.assertEqual(self.calls, [])
        restored = json.loads((self.folder / "fdb-restored.json").read_bytes())
        self.assertEqual(restored["errors"], [])
        self.assertEqual(restored["removed"], [])

    def check_existing_route(self, source_role, age, *, replace):
        self.configure_route("star")
        bridge, egress = self.roles["uso1"]
        port = self.ports[egress]
        self.rows[bridge] = (str(self.ports[self.roles[source_role][1]]), age)
        expected = (str(port), "static")
        add = ("/usr/bin/ovs-appctl", "fdb/add", bridge, egress, "0", self.target)
        with patch.object(window, "protected", side_effect=self.ovs) as ovs:
            with self.scope():
                self.assertEqual(self.rows[bridge], expected)
                commands = [call.args for call in ovs.call_args_list]
                self.assertEqual(commands.count(add), int(replace))
                if replace:
                    self.assertEqual(commands[commands.index(add) + 1], ("/usr/bin/ovs-appctl", "fdb/show", bridge))
        restored = json.loads((self.folder / "fdb-restored.json").read_bytes())
        self.assertEqual(restored["errors"], [])
        self.assertEqual(restored["added"], {bridge: port} if replace else {})
        self.assertEqual(restored["removed"], [bridge] if replace else [])
        self.assertEqual(self.rows[bridge], None if replace else expected)
        if not replace:
            self.assertEqual(self.calls, [])

    def test_dynamic_receiver_is_pinned_until_release(self):
        for role in ("uso1", "uso2"):
            with self.subTest(role=role):
                self.check_existing_route(role, "289", replace=True)

    def test_correct_static_receiver_is_borrowed_and_preserved(self):
        self.check_existing_route("uso1", "static", replace=False)

    def test_wrong_static_receiver_is_moved_verified_and_released(self):
        self.check_existing_route("uso2", "static", replace=True)

    def test_normal_two_bridge_route_and_passive_baseline(self):
        for invoked in (False, True):
            self.win["generator_invoked"] = invoked
            with patch.object(window, "protected", side_effect=self.ovs), self.scope():
                self.assertEqual(all(self.rows.values()), invoked)
            self.assertFalse(any(self.rows.values()))
            self.assertEqual(len(self.calls), 4 if invoked else 0)

    def test_exact_fdb_add_names_and_numeric_readback_on_both_topologies(self):
        hops = {
            "cascade": [("br-g0cb5c3a12e", "tap-0cb5c3a12e0"), ("br-s5e9197f58d", "tap-nps-far")],
            "star": [("br-g868d722a", "tap-868d722a0")],
        }
        for topology, expected in hops.items():
            with self.subTest(topology=topology):
                self.configure_route(topology)
                with patch.object(window, "protected", side_effect=self.ovs) as ovs, self.scope():
                    for bridge, name in expected:
                        self.assertEqual(self.rows[bridge], (str(self.ports[name]), "static"))
                commands = [c.args for c in ovs.call_args_list]
                adds = [i for i, c in enumerate(commands) if c[1] == "fdb/add"]
                self.assertEqual(
                    [commands[i] for i in adds],
                    [("/usr/bin/ovs-appctl", "fdb/add", br, name, "0", self.target) for br, name in expected],
                )
                for i, (br, _) in zip(adds, expected):
                    self.assertEqual(commands[i + 1], ("/usr/bin/ovs-appctl", "fdb/show", br))

    def test_successful_noop_rejects_before_source_and_releases_confirmed_write(self):
        first, second = self.bridges

        def noop(exe, cmd, *args):
            if cmd == "fdb/add" and args[0] == second:
                return ""
            return self.ovs(exe, cmd, *args)

        with (
            patch.object(window, "protected", side_effect=noop),
            self.assertRaisesRegex(ValueError, "static receiver route not confirmed"),
            self.scope(),
        ):
            self.fail("source must not start")
        restored = json.loads((self.folder / "fdb-restored.json").read_bytes())
        self.assertEqual(list(restored["added"]), [first])
        self.assertEqual(restored["removed"], [first])
        self.assertEqual(restored["errors"], [])
        self.assertFalse(any(self.rows.values()))

    def test_unavailable_first_readback_releases_verified_static_write(self):
        first = self.bridges[0]
        fail_once = True

        def transient_failure(exe, cmd, *args):
            nonlocal fail_once
            if cmd == "fdb/show" and args[0] == first and self.rows[first] and fail_once:
                fail_once = False
                raise ValueError("readback unavailable")
            return self.ovs(exe, cmd, *args)

        with (
            patch.object(window, "protected", side_effect=transient_failure),
            self.assertRaisesRegex(ValueError, "readback unavailable"),
            self.scope(),
        ):
            self.fail("source must not start")
        restored = json.loads((self.folder / "fdb-restored.json").read_bytes())
        self.assertEqual(list(restored["added"]), [first])
        self.assertEqual(restored["removed"], [first])
        self.assertFalse(any(self.rows.values()))

    def test_second_add_failure_releases_first(self):
        self.block = self.bridges[1]
        with (
            patch.object(window, "protected", side_effect=self.ovs),
            self.assertRaisesRegex(ValueError, "add failed"),
            self.scope(),
        ):
            self.fail("source must not start")
        self.assertFalse(any(self.rows.values()))
        self.assertEqual([c[0] for c in self.calls], ["fdb/add", "fdb/add", "fdb/del"])

    def test_ambiguous_receiver_and_unexpected_target_block_all_writes(self):
        def duplicate_target(exe, cmd, *args):
            output = self.ovs(exe, cmd, *args)
            if cmd == "fdb/show" and args[0] == self.bridges[-1]:
                output += f" 3 0 {self.target} 19\n 4 0 {self.target} static\n"
            return output

        with (
            patch.object(window, "protected", side_effect=duplicate_target),
            self.assertRaisesRegex(ValueError, "ambiguous"),
            self.scope(),
        ):
            self.fail("source must not start")
        self.ready["macs"]["uso-01"] = "02:00:00:00:00:02"
        with (
            patch.object(window, "protected", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "Unexpected"),
            self.scope(),
        ):
            self.fail("source must not start")
        self.assertEqual(self.calls, [])

    def test_changed_entry_is_preserved_and_other_bridge_is_cleaned(self):
        first, changed = self.bridges
        with (
            patch.object(window, "protected", side_effect=self.ovs),
            self.assertRaisesRegex(ValueError, "preserved"),
            self.scope(),
        ):
            self.rows[changed] = ("29", "0")
        self.assertEqual(self.rows[changed], ("29", "0"))
        self.assertIsNone(self.rows[first])
        self.assertEqual([c[1] for c in self.calls if c[0] == "fdb/del"], [first])
