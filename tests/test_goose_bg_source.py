import json
import os
from contextlib import nullcontext
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import background_node as bg
import nps_background_calibration as historical
import scenario_traffic
from scenario_traffic import TARGETS, fixture_sender, validate_traffic


class FixtureRouting(unittest.TestCase):
    def test_historical_cli_cannot_start_a_capacity_run(self):
        for mode, levels in ((False, None), (False, [0, 110]), (True, [125])):
            with self.assertRaisesRegex(ValueError, "nps_live_source_calibration.py"):
                historical.run_calibration(SimpleNamespace(step2_check=mode, levels=levels, out=Path("evidence")))
        for kbps, pcp in ((110000, 0), (125000, 3), (85000, 0)):
            with self.assertRaisesRegex(ValueError, "historical sender"):
                historical.measure(None, None, [], kbps, pcp, 6)

    def test_saved_scenario_routes_to_separate_source(self):
        requested = dict(source="kc-01", target="uso-01", rate_kbps=30000, frame_bytes=1500, pcp=0)
        for project in TARGETS:
            actual = validate_traffic(requested, project=project)
            self.assertEqual((actual["source"], actual["requested_source"]), (bg.NAME, "kc-01"))
            self.assertEqual(actual, validate_traffic(actual, project=project))
            self.assertEqual(validate_traffic({k: v for k, v in requested.items() if k != "frame_bytes"},
                                              project=project)["frame_bytes"], 1500)
            for change in ({"source": "uso-02"}, {"target": "kc-01"}, {"pcp": 4}, {"rate_kbps": 96000},
                           {"frame_bytes": 60, "rate_kbps": 95000}):
                with self.assertRaises(ValueError):
                    validate_traffic({**requested, **change}, project=project)
            with self.assertRaises(ValueError):
                validate_traffic({k: v for k, v in requested.items() if k != "pcp"}, project=project)
        self.assertEqual(validate_traffic(requested, project="other"), requested)

    def test_normal_panel_records_affinity_and_actual_source(self):
        project = bg.STAR
        requested = dict(source="kc-01", target="uso-01", rate_kbps=30000, pcp=0)
        devices = {"kc": {"name": "kc-01", "container": "kc-container"},
                   TARGETS[project][1]: {"name": "uso-01", "container": "uso-container"}}
        placement = {"source_cpu": 3, "publisher_masks": {"888": [0, 1, 2]},
                     "publisher_original_masks": {"888": [0, 1, 2, 3]}}
        command = ["docker", "exec", "-i", "bg-container", "/fixed", "live", "star", "30000", "1500", "0", "120"]
        with tempfile.TemporaryDirectory() as d, patch.object(scenario_traffic, "fixture_sender",
                return_value=(command[:], {"binary_sha256": "digest"})), patch.object(scenario_traffic,
                "reserve_source_cpu", return_value=nullcontext(placement)) as affinity, patch.object(scenario_traffic,
                "journal_stream", return_value=nullcontext(lambda: None)) as journal:
            with scenario_traffic.traffic_stream(Path(d), requested, devices, {"tap": "kc-container"}, None, project=project):
                pass
            archived = json.loads((Path(d)/"traffic.json").read_bytes())
            self.assertEqual((archived["requested_source"], archived["source"], archived["affinity"]),
                             ("kc-01", bg.NAME, placement))
            self.assertEqual(journal.call_args.args[1], [*command[:4], "taskset", "-c", "3", *command[4:]])
            affinity.assert_called_once_with("kc-container")

    def test_sender_requires_confirmed_target_and_full_path(self):
        for project, (alias, target_id, mac, tap) in TARGETS.items():
            source_id = bg.node_id(project)
            src = {"node_id": source_id, "properties": {"container_id": "source"}}
            target = {"node_id": target_id, "name": "uso-01", "node_type": "docker", "status": "started",
                      "properties": {"container_id": "target"}}
            links = [{"tap": name, "nodes": [{"node_id": node}]} for name, node in
                     [(tap, target_id), (bg.PORTS[project][2], source_id)]]
            verified = {"verified": True, "effective": {k: {"value": 100000000} for k in ("rate_bps","ceil_bps")}}
            ports = {name: verified for name in (tap, bg.PORTS[project][2], "tap-nps-far", "tap-nps-near")}
            def invoke():
                return fixture_sender(project, [src, target], links, ports, {"container": "target", "mac": mac},
                                      0, 1500, 0, 15)
            with patch.object(bg, "ensure_binary", return_value=("/fixed", "checksum")):
                cmd, meta = invoke()
                self.assertEqual(cmd, ["docker", "exec", "-i", "source", "/fixed", "live", alias, "0", "1500","0","15"])
                self.assertEqual(meta["target_mac"], mac)
                links[0]["suspend"] = True
                with self.assertRaises(ValueError):
                    invoke()
                links[0]["suspend"] = False
                ports.pop(tap)
                with self.assertRaises(ValueError):
                    invoke()


@unittest.skipUnless(sys.platform.startswith("linux") and
                     (os.environ.get("GOOSE_BG_TEST_BINARY") or shutil.which("cc")),
                     "Compile or supply the Linux fixture binary")
class LocalDatagramFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.binary = os.environ.get("GOOSE_BG_TEST_BINARY")
        if not cls.binary:
            cls.binary = str(Path(cls.temp.name) / "goose-bg-source")
            subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                            str(ROOT / "tools/goose_bg_source.c"), "-o", cls.binary], check=True)

    def test_two_complete_seconds_zero_and_positive(self):
        for rate in (0, 1000):
            with self.subTest(rate=rate):
                sender, rx = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
                with sender, rx, subprocess.Popen([self.binary, "local", str(sender.fileno()), str(rate), "1500", "0","2"],
                        pass_fds=(sender.fileno(),), stdout=subprocess.PIPE, text=True) as proc:
                    started = json.loads(proc.stdout.readline())
                    rx.settimeout(0.05)
                    timestamps = []
                    while True:
                        try:
                            data = rx.recv(2048)
                        except TimeoutError:
                            if proc.poll() is not None:
                                break
                            continue
                        self.assertEqual(data[:22], bytes.fromhex("0200000003020200000003018100000088b5") + b"GNS3")
                        seq, stamp = struct.unpack_from("!QQ", data, 22)
                        self.assertEqual(seq, len(timestamps) + 1)
                        timestamps.append(stamp)
                    samples = [json.loads(line) for line in proc.stdout]
                    final = samples.pop()
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(final["reason"], "deadline")
                self.assertEqual(final["sent"], len(timestamps))
                self.assertEqual([s["bin_index"] for s in samples], [1, 2])
                for i, sample in enumerate(samples):
                    begin = started["start_mono_ns"] + i * 10**9
                    count = sum(begin <= ts < begin + 10**9 for ts in timestamps)
                    self.assertEqual((sample["packets"], sample["l2_bytes"], sample["l1_bytes"]),
                                     (count, count*1500, count*1524))
                    self.assertIsNotNone(sample["process_cpu_s"])
                    self.assertLessEqual(abs(sample["l2_mbps"] - rate/1000), max(0.02, rate/1000*0.05))

    def test_wrong_fd_and_invalid_live_rates(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as fd:
            proc = subprocess.run([self.binary, "local", str(fd.fileno()), "0", "1500", "0", "1"],
                                  pass_fds=(fd.fileno(),), capture_output=True)
            self.assertNotEqual(proc.returncode, 0)
        for args in (["95001", "1500", "0"], ["95000", "60", "0"], ["1", "1500", "4"]):
            proc = subprocess.run([self.binary, "live", "star", *args, "1"], capture_output=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn(b"eth0", proc.stderr)

    @unittest.skipUnless(shutil.which("cc"), "Linux fixture linker required for the socket guard")
    def test_cascade_rejects_invalid_live_arguments_before_any_socket(self):
        guarded_binary = Path(self.temp.name) / "reject-before-socket"
        # A regression reaching socket() exits with a distinct status and cannot open a socket.
        trap = """#include <stdio.h>
#include <stdlib.h>
int __wrap_socket(int domain, int type, int protocol) {
    fprintf(stderr, "unexpected socket(%d,%d,%d)\\n", domain, type, protocol);
    exit(99);
}
"""
        subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(ROOT / "tools/goose_bg_source.c"), "-x", "c", "-", "-Wl,--wrap=socket",
                        "-o", str(guarded_binary)], input=trap, text=True, check=True)
        policy_error = "Live control requires PCP 0 and less than 100 Mbit/s including L1 overhead"
        for rate, size, pcp, error in ((95001, 1500, 0, "Argument outside the finite fixture range"),
                                       (95000, 60, 0, policy_error), (50000, 1500, 4, policy_error)):
            with self.subTest(rate=rate, size=size, pcp=pcp):
                result = subprocess.run([guarded_binary, "live", "cascade", str(rate), str(size), str(pcp), "5"],
                                        timeout=2, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(), error)
                self.assertEqual(result.stdout, "")

    def test_high_rates_on_local_socketpair(self):
        size, seconds = 1500, 2
        header = bytes.fromhex("0200000003020200000003018100000088b5") + b"GNS3"
        for rate in (110000, 125000):
            with self.subTest(rate_kbps=rate):
                tx, rx = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
                with tx, rx, subprocess.Popen([self.binary, "local", str(tx.fileno()), str(rate), str(size),
                                               "0", str(seconds)], pass_fds=(tx.fileno(),),
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                    rx.settimeout(0.05)
                    count = 0
                    deadline = time.monotonic() + seconds + 3
                    try:
                        while time.monotonic() < deadline:
                            try:
                                frame = rx.recv(size + 1)
                            except TimeoutError:
                                if proc.poll() is not None:
                                    break
                                continue
                            self.assertEqual(len(frame), size)
                            self.assertEqual(frame[:22], header)
                            count += 1
                            self.assertEqual(struct.unpack_from("!Q", frame, 22)[0], count)
                        else:
                            self.fail("Local sender did not finish its observation window")
                        output, error = proc.communicate(timeout=1)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                self.assertEqual(proc.returncode, 0, error)
                records = [json.loads(line) for line in output.splitlines()]
                self.assertEqual([r["event"] for r in records], ["started", *["sample"] * seconds, "finished"])
                started, *samples, finished = records
                self.assertEqual((started["rate_kbps"], started["frame_bytes"], started["pcp"]), (rate, size, 0))
                self.assertEqual(finished["reason"], "deadline")
                self.assertEqual((finished["sent"], finished["bytes"]), (count, count * size))
                self.assertEqual(sum(s["packets"] for s in samples), count)
                window_ns = samples[-1]["bin_end_mono_ns"] - started["start_mono_ns"]
                self.assertEqual(window_ns, seconds * 10**9)
                mean_kbps = count * size * 8 * 10**6 / window_ns
                self.assertLessEqual(abs(mean_kbps - rate), rate * 0.02)
                print(f"AF_UNIX {rate} kbit/s: {mean_kbps:.3f} kbit/s in {seconds}s; "
                      f"{count}/{count} ordered frames with VID 0 / PCP 0 / EtherType 0x88b5")
