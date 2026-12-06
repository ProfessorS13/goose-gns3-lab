from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import nps_background_calibration as cal


PORTS = ("kc", "veth", "uso", "other")
CURSOR = {"batch_before": 9, "before": 10.36, "after": 15.65, "batch_after": 17}
NS = 10**9
SOURCE = {"mac": "02:00:00:00:00:01"}
TARGET = {"mac": "02:00:00:00:00:02"}


def fixture():
    receipts = [{"event": "finished", "sent": 1, "bytes": 1500, "start_mono_s": 10,
                 "elapsed_s": 6} for _ in range(4)]
    phase = {"source_events": [{"sent": 4, "bytes": 6000, "workers": receipts}],
             "frame_bytes_no_fcs": 1500, "duration_s": 6}
    for stage, seconds in CURSOR.items():
        stamp = round(seconds * NS)
        phase[stage] = {}
        for i, port in enumerate(PORTS):
            q1 = 4 if stage == "batch_after" and port in ("veth", "uso") else 0
            phase[stage][port] = {
                "ifindex": 10 + i, "mono_ns": stamp, "qdisc_mono_span_ns": [stamp, stamp + 100],
                "qdisc_span_ns": [stamp, stamp + 100], "wall_minus_mono_bounds_ns": [[-5, 5], [-5, 5]],
                "queue_backlog": {j: {"qlen": 0, "backlog": 0} for j in range(4)},
                "counters": {"tx_bytes": 1000, "rx_bytes": 0},
                "queues": {j: {"packets": q1 if j == 1 else 0, "bytes": 0, "drops": 0} for j in range(4)}}
    phase["proof"] = {p: {"window_ns": [round(CURSOR["before"] * NS) + 100, round(CURSOR["after"] * NS)]} for p in PORTS}
    frames = [(8*NS, 90, SOURCE["mac"], TARGET["mac"], 0x88b8, 0, 4)]
    frames.extend((round(s*NS), 1500, SOURCE["mac"], TARGET["mac"], 0x88b5, 0, 3) for s in (10.02, 12, 14, 15.99))
    frames.append((18*NS, 90, SOURCE["mac"], TARGET["mac"], 0x88b8, 0, 4))
    return phase, {p: list(frames) for p in PORTS[:3]}


class Q1EvidenceTests(unittest.TestCase):
    def test_control_points_after_hub_removal_and_in_old_archives(self):
        for near_peer, far_peer in (("OVS-far", "OVS"), ("Hub-transit", "Hub-transit")):
            with self.subTest(near_peer=near_peer):
                topology = {"OVS": {"ports": {"uso": "uso-01", "tap-nps-near": near_peer}},
                            "OVS-far": {"ports": {"kc": "kc-01", "tap-nps-far": far_peer}}}
                self.assertEqual(cal.control_directions(cal.PROJECT, topology),
                                 (["kc", "tap-nps-near"], ["tap-nps-far", "uso"]))

    def test_worker_window_and_conservative_clock_bound(self):
        phase, _ = fixture()
        self.assertTrue(cal.q1_counter_window(phase, 4)["passed"])
        for field in ("after", "batch_before"):
            altered = deepcopy(phase)
            altered[field]["other"]["wall_minus_mono_bounds_ns"][0] = [-10**7, 10**7]
            result = cal.q1_counter_window(altered, 4)
            self.assertEqual(result["wall_offset_change_lower_bound_ns"], 0)
            self.assertGreater(result["wall_offset_change_upper_bound_ns"], 10**6)
            self.assertFalse(result["passed"])

    def test_worker_extent_snapshot_order_and_coverage(self):
        phase, _ = fixture()
        for mutate in (
            lambda p: p["source_events"][0]["workers"][0].update(start_mono_s=10.4),
            lambda p: p["source_events"][0]["workers"][0].update(elapsed_s=5.64),
            lambda p: p["batch_before"]["other"].update(ifindex=99),
            lambda p: p["batch_after"]["veth"].update(qdisc_span_ns=[10*NS, 12*NS]),
            lambda p: p["after"]["kc"].update(qdisc_mono_span_ns=[11*NS, 11*NS + 1]),
        ):
            altered = deepcopy(phase)
            mutate(altered)
            self.assertFalse(cal.q1_counter_window(altered, 4)["passed"])
        phase["source_events"][0]["workers"][2]["bytes"] -= 1
        with self.assertRaises(ValueError):
            cal.q1_counter_window(phase, 4)

    def test_full_batch_requires_every_observation(self):
        phase, packets = fixture()
        def verify(p, frames):
            return cal.verify_q1_batch(p, frames, "kc", ["veth", "uso"], SOURCE, TARGET)["passed"]
        self.assertTrue(verify(phase, packets))
        for mutate in (
            lambda p, f: f["kc"].pop(2),
            lambda p, f: f["uso"].pop(-1),
            lambda p, f: f["uso"].__setitem__(-1, (*f["uso"][-1][:-1], 0)),
            lambda p, f: f["veth"].__setitem__(1, (*f["veth"][1][:-2], 1, 3)),
            lambda p, f: p["batch_after"]["veth"]["queues"][1].update(packets=5),
            lambda p, f: p["batch_after"]["other"]["queues"][3].update(drops=1),
            lambda p, f: p["batch_after"]["uso"]["queue_backlog"][1].update(qlen=1),
        ):
            altered, frames = deepcopy(phase), deepcopy(packets)
            mutate(altered, frames)
            self.assertFalse(verify(altered, frames))

    def test_central_counters_require_real_capture_after_window(self):
        phase, packets = fixture()
        phase.update(target_kbps=30000, pcp=3)
        messages = packets["kc"]
        messages.insert(2, (12*NS, 90, SOURCE["mac"], TARGET["mac"], 0x88b8, 0, 4))
        cfg = {"pcp_to_queue": [3, 2, 1, 1, 0, 0, 0, 0], "default_queue": 3}
        def check(frames):
            return cal.verify_headers(phase, frames, "kc", SOURCE, TARGET, cfg, egress=False)
        self.assertTrue(check(messages)["passed"])
        truncated = check([m for m in messages if m[0] < 15*NS])
        self.assertFalse(truncated["checks"]["capture_spans_counters"])
        self.assertFalse(truncated["passed"])
