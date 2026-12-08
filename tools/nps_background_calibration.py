"""Run the historical, bounded Step 2 classification control on the two audited topologies."""
import argparse
from contextlib import contextmanager, ExitStack
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import shlex
import struct
import subprocess
import tempfile
import time
from uuid import UUID

from lab_devices import write_json
from command_output import checked_output
from lab_metrics import vm_sample
from nps_cascade_qos import PCP, PROJECT, STAR, profile_topology, request
from project_isolation import run_guard
from scenario_traffic import SOURCE


# The step-2 Q1 control starts several copies of the original sender in kc-01.
# Each worker keeps SOURCE's own pacing, packet construction and final receipt.
Q1_COORDINATOR = """
import json
from pathlib import Path
import select
import subprocess
import sys
import time

source, workers, factor, interface, src, dst, nominal, length, pcp, duration = sys.argv[1:]
workers, duration = int(workers), int(duration)
if ({'30000': 4, '60000': 8}.get(nominal) != workers or pcp != '3' or interface != 'eth0'
        or length != '1500' or not 4 <= duration <= 10 or not 0.7 <= float(factor) <= 1.5):
    raise ValueError('Only the two bounded Q1 controls are supported')
rate = str(round(int(nominal) * float(factor) / workers))
procs = []
receipts = []
try:
    for _ in range(workers):
        argv = [sys.executable, '-c', source, interface, src, dst, rate, length, pcp, str(duration + 8)]
        procs.append(subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
    starts = [json.loads(p.stdout.readline()) for p in procs]
    if any(row['event'] != 'started' for row in starts):
        raise ValueError('Incomplete startup')
    earliest = min(row['monotonic_s'] for row in starts)
    latest = max(row['monotonic_s'] for row in starts)
    if latest - earliest > 3 or time.monotonic() - latest > 0.25:
        raise ValueError('Common generator window was not established')
    print(json.dumps({'event': 'started', 'monotonic_s': latest, 'frame_bytes': int(length),
                      'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                      'timens_offsets': Path('/proc/self/timens_offsets').read_text().split()}), flush=True)
    aborted = select.select([sys.stdin], [], [], max(0, latest + duration - time.monotonic()))[0]
finally:
    for p in procs:
        p.stdin.close()
    for p in procs:
        try:
            p.wait(timeout=4)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        lines = p.stdout.readlines()
        receipts.append(json.loads(lines[-1]) if lines and p.returncode == 0 else {})
if aborted or any(row.get('event') != 'finished' for row in receipts):
    raise ValueError('Incomplete Q1 worker receipts')
for begin, receipt in zip(starts, receipts):
    receipt['start_mono_s'] = begin['monotonic_s']
if any(r['start_mono_s'] + r['elapsed_s'] < latest + duration - 0.01 for r in receipts):
    raise ValueError('A worker stopped before the end of the common window')
print(json.dumps({'event': 'finished', 'workers': receipts, 'offered_per_worker_kbps': int(rate),
                  'sent': sum(r['sent'] for r in receipts), 'bytes': sum(r['bytes'] for r in receipts),
                  'elapsed_s': time.monotonic() - earliest,
                  'process_cpu_s': sum(r['process_cpu_s'] for r in receipts)}), flush=True)
"""


def command(*words):
    return checked_output(words, text=True, timeout=30)


def endpoint(node):
    cid = node["properties"]["container_id"]
    container, = json.loads(command("docker", "inspect", cid))
    if node["status"] != "started" or not cid or container["Id"] != cid or not container["State"]["Running"]:
        raise ValueError(f"{node['name']}: GNS3 and Docker must identify the same running container")
    nic, = json.loads(command("docker", "exec", cid, "ip", "-j", "link", "show", "dev", "eth0"))
    return {"node_id": node["node_id"], "container": cid, "image": container["Image"], "mac": nic["address"]}


def running_devices(base, origin, start_devices, *, include_background=False):
    import background_node
    names = {"kc-01", "uso-01", "uso-02", "uso-03"}
    project = base.rsplit("/", 1)[-1]
    wanted = names | {background_node.NAME} if include_background else names
    def inventory():
        nodes = {node["name"]: node for node in request(base + "/nodes", origin) if node["node_type"] == "docker"}
        if background_node.NAME in nodes:
            background_node.verify_node(project, nodes[background_node.NAME])
            if not include_background:
                nodes.pop(background_node.NAME)
        return nodes

    nodes = inventory()
    if set(nodes) != wanted:
        raise ValueError(f"expected {sorted(wanted)}, found {list(nodes)}")
    if start_devices and any(node["status"] != "started" for node in nodes.values()):
        request(base + "/nodes/start", origin, {})
    deadline = time.monotonic() + 75
    while True:
        nodes = inventory()
        ready = {}
        for name, node in nodes.items():
            if node["status"] == "started" and node["properties"].get("container_id"):
                if name == background_node.NAME:
                    ready[name] = node
                    continue
                cid = node["properties"]["container_id"]
                jobs = command("docker", "top", cid, "-eo", "pid,args").splitlines()[1:]
                if any(len(line.split()) >= 2 and Path(line.split()[1]).name in {"goose-device", "goose-device-live.2"}
                       and "--config" in line.split()[2:] for line in jobs):
                    ready[name] = node
        if ready.keys() == wanted:
            return ready
        if time.monotonic() >= deadline:
            raise ValueError(f"GOOSE runtime readiness incomplete: {sorted(wanted - ready.keys())}")
        time.sleep(1)


def snapshot(taps):
    observed = {}
    for tap in taps:
        before_mono = time.monotonic_ns()
        start = time.time_ns()
        start_mono = time.monotonic_ns()
        qdiscs = json.loads(command("tc", "-s", "-j", "qdisc", "show", "dev", tap))
        end_mono = time.monotonic_ns()
        end = time.time_ns()
        after_mono = time.monotonic_ns()
        leaves = {int(q["parent"].split(":")[1], 16) - 1: q for q in qdiscs
                  if q["kind"] == "bfifo" and q.get("parent", "").startswith("10:")}
        queues = {i: {k: q[k] for k in ("bytes", "packets", "drops")} for i, q in leaves.items()}
        if set(queues) != set(range(4)):
            raise ValueError(f"{tap}: four BFIFO counters required")
        base = Path("/sys/class/net") / tap
        counters = {field: int((base / "statistics" / field).read_text()) for field in
                    ("tx_bytes", "tx_packets", "tx_dropped", "rx_bytes", "rx_packets", "rx_dropped")}
        observed[tap] = {"queues": queues, "qdisc_span_ns": [start, end], "counters": counters,
                         "queue_backlog": {i: {k: q[k] for k in ("backlog", "qlen")} for i, q in leaves.items()},
                         "qdisc_mono_span_ns": [before_mono, after_mono],
                         "wall_minus_mono_bounds_ns": [[start-start_mono, start-before_mono],
                                                       [end-after_mono, end-end_mono]],
                         "mono_ns": time.monotonic_ns(), "ifindex": int((base / "ifindex").read_text())}
    return observed


def port_deltas(before, after):
    result = {}
    for tap, b in before.items():
        a = after[tap]
        if a["ifindex"] != b["ifindex"]:
            raise ValueError(f"{tap}: TAP recreated during calibration")
        seconds = (a["mono_ns"] - b["mono_ns"]) / 1e9
        delta = {k: a["counters"][k] - v for k, v in b["counters"].items()}
        queues = {band: {k: a["queues"][band][k] - value for k, value in data.items()}
                  for band, data in b["queues"].items()}
        if min(delta.values()) < 0 or any(min(band.values()) < 0 for band in queues.values()):
            raise ValueError(f"{tap}: counters reset")
        result[tap] = {"tx_mbps": delta["tx_bytes"] * 8 / seconds / 1e6,
                       "rx_mbps": delta["rx_bytes"] * 8 / seconds / 1e6,
                       "seconds": seconds, "counters": delta, "queues": queues}
    return result


@contextmanager
def capture(taps, folder, *, ingress=(), buffered=False):
    with ExitStack() as stack:
        pcaps = []
        logs = []
        for tap in taps:
            path = folder / (tap + ".pcap")
            log = path.with_suffix(".stderr")
            stderr = stack.enter_context(log.open("wb"))
            buffering = ["-B", "8192", "-U"] if buffered else ["--immediate-mode", "-U"]
            direction = "in" if tap in ingress else "out"
            proc = subprocess.Popen(["tcpdump", "-n", "-Q", direction, *buffering, "--time-stamp-precision=nano",
                                     "-s", "96", "-i", tap, "-w", str(path)], stderr=stderr,
                                    env={**os.environ, "LC_ALL": "C"})
            def stop(p=proc):
                if p.poll() is None:
                    p.send_signal(signal.SIGINT)
                    p.wait(timeout=10)
            stack.callback(stop)
            deadline = time.monotonic() + 8
            while b"listening on" not in log.read_bytes():
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise ValueError(f"{tap}: {log.read_text()}")
                time.sleep(0.05)
            pcaps.append(path)
            logs.append(log)
        yield dict(zip(taps, pcaps))
    for log in logs:
        if "0 packets dropped by kernel" not in log.read_text().splitlines():
            raise ValueError(f"capture incomplete: {log.read_text()}")


def read_packets(path):
    with path.open("rb") as stream:
        header = stream.read(24)
        endian, multiplier = {bytes.fromhex(k): v for k, v in
            (("4d3cb2a1", ("<", 1)), ("a1b23c4d", (">", 1)), ("d4c3b2a1", ("<", 1000)),
             ("a1b2c3d4", (">", 1000)))}[header[:4]]
        if struct.unpack(endian + "I", header[20:24])[0] != 1:
            raise ValueError(f"{path}: Ethernet capture required")
        while raw := stream.read(16):
            seconds, fraction, captured, _ = struct.unpack(endian + "IIII", raw)
            frame = stream.read(captured)
            if len(frame) != captured or len(frame) < 14:
                raise ValueError(f"{path}: incomplete Ethernet header")
            etype = int.from_bytes(frame[12:14], "big")
            pcp = None
            vid = None
            if etype == 0x8100:
                tci = int.from_bytes(frame[14:16], "big")
                pcp, vid = tci >> 13, tci & 0x0fff
                etype = int.from_bytes(frame[16:18], "big")
            yield seconds * 10**9 + fraction * multiplier, etype, pcp, vid


def named_capture(files, output):
    """Keep mergecap's timestamps and packet blocks; add the egress TAP names to its IDBs."""
    data = subprocess.check_output(["mergecap", "-I", "none", "-F", "pcapng", "-w", "-",
                                    *(str(p) for p in files.values())], timeout=30)
    if data[8:12] != struct.pack("<I", 0x1a2b3c4d):
        raise ValueError("unexpected capture byte order")
    offset = 0
    names = iter(files)
    with output.open("xb") as target:
        while offset < len(data):
            kind, length = struct.unpack_from("<II", data, offset)
            raw = data[offset:offset + length]
            if length < 12 or len(raw) != length or struct.unpack("<I", raw[-4:])[0] != length:
                raise ValueError("malformed capture block")
            if kind == 1:
                name = next(names).encode("ascii")
                if raw[-8:-4] != bytes(4):
                    raise ValueError("unexpected interface options")
                option = struct.pack("<HH", 2, len(name)) + name + bytes(-len(name) % 4)
                size = length + len(option)
                raw = struct.pack("<II", kind, size) + raw[8:-8] + option + bytes(4) + struct.pack("<I", size)
            target.write(raw)
            offset += length
    if next(names, None) is not None:
        raise ValueError("missing capture interface")


def classify(phase, by_port):
    proofs = {}
    for tap, packets in by_port.items():
        lower = [0] * 4
        upper = [0] * 4
        goose4 = background = unexpected = 0
        b0, b1 = phase["before"][tap]["qdisc_span_ns"]
        a0, a1 = phase["after"][tap]["qdisc_span_ns"]
        for stamp, etype, pcp, vid in packets:
            if not b0 <= stamp <= a1:
                continue
            band = PCP[pcp] if pcp is not None else 1
            upper[band] += 1
            if b1 <= stamp < a0:
                lower[band] += 1
                if etype == 0x88b8 and (vid, pcp) == (0, 4):
                    goose4 += 1
                if etype == 0x88b5:
                    background += 1
                    unexpected += (vid, pcp) != (0, phase["pcp"])
        observed = [phase["ports"][tap]["queues"][band]["packets"] for band in range(4)]
        phase_load_ok = background > 0 if phase["target_kbps"] else background == 0
        proofs[tap] = {"captured_min": lower, "captured_max": upper, "queue_packets": observed,
                       "goose_pcp4": goose4, "background": background, "background_tag_mismatch": unexpected,
                       "passed": bool(phase_load_ok and goose4 and not unexpected and
                                      all(lo <= n <= hi for lo, n, hi in zip(lower, observed, upper)))}
    return proofs


def measure(source, target, taps, rate, pcp, seconds, *, q1_workers=1, drive_factor=1.0):
    if (rate, pcp) not in {(0, 4), (1000, 4), (1000, 0), (30000, 3), (60000, 3)} or not 4 <= seconds <= 10:
        raise ValueError("This historical sender is restricted to the approved short Step 2 classification control.")
    def sample():
        usage = vm_sample()
        usage["tap_bytes"] = {}
        for tap in taps:
            stats = Path("/sys/class/net") / tap / "statistics"
            usage["tap_bytes"][tap] = {key: int((stats / key).read_text()) for key in ("tx_bytes", "rx_bytes")}
        return usage

    with ExitStack() as stack:
        sender = None
        start = time.monotonic()
        if rate:
            program = [SOURCE] if q1_workers == 1 else [Q1_COORDINATOR, SOURCE, str(q1_workers), str(drive_factor)]
            argv = ["docker", "exec", "-i", source["container"], "python3", "-c", *program, "eth0", source["mac"],
                    target["mac"], str(rate), "1500", str(pcp), str(seconds)]
            sender = stack.enter_context(subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                           text=True))
            stack.callback(sender.stdin.close)
            ready = json.loads(sender.stdout.readline())
            if ready["event"] != "started":
                raise ValueError("background source did not start")
            if q1_workers > 1 and (ready["boot_id"] != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                                   or ready["timens_offsets"] != Path("/proc/self/timens_offsets").read_text().split()):
                raise ValueError("Sender and tc timestamps are in different clock domains")
            start = ready["monotonic_s"]
        time.sleep(max(0, start + 0.35 - time.monotonic()))
        before = snapshot(taps)
        samples = [sample()]
        for second in range(1, seconds):
            time.sleep(max(0, start + second - time.monotonic()))
            samples.append(sample())
        time.sleep(max(0, start + seconds - 0.35 - time.monotonic()))
        after = snapshot(taps)
        samples.append(sample())
        events = [json.loads(line) for line in sender.stdout] if sender else []
        if sender and (sender.wait(timeout=8) or not events or events[-1]["event"] != "finished"):
            raise ValueError("background sender failed")
        final = events[-1] if events else {}
        submitted = final["bytes"] * 8 / final["elapsed_s"] / 1e6 if final else 0
        a, b = samples[0], samples[-1]
        ticks = b["cpu_ticks"] - a["cpu_ticks"]
        return {"target_kbps": rate, "pcp": pcp, "duration_s": seconds,
                "sender_ready": ready if rate else None,
                "frame_bytes_no_fcs": 1500, "source_submitted_mbps": submitted, "source_events": events,
                "source_cpu_core_pct": 100 * final["process_cpu_s"] / final["elapsed_s"] if final else 0,
                "before": before, "after": after, "ports": port_deltas(before, after),
                "vm_busy_pct": 100 * (b["busy_ticks"] - a["busy_ticks"]) / ticks,
                "vm_steal_pct": 100 * (b["steal_ticks"] - a["steal_ticks"]) / ticks, "vm_samples": samples}


def packet_headers(capture_path):
    """Decode the delivered PCAPNG; the 96-byte snaplen covers Ethernet and the VLAN tag."""
    fields = ("frame.interface_name", "frame.time_epoch", "frame.len", "eth.src", "eth.dst",
              "eth.type", "vlan.etype", "vlan.id", "vlan.priority")
    output = subprocess.check_output(["tshark", "-n", "-r", str(capture_path), "-T", "fields",
                                      "-E", "occurrence=f", *(arg for f in fields for arg in ("-e", f))],
                                     text=True, timeout=90)
    observed = {}
    for line in output.splitlines():
        tap, epoch, length, src, dst, outer, inner, vid, pcp = line.split("\t")
        # Untagged LLC/control frames may lack an Ethernet II type; count them via the default rule.
        etype = int(inner or outer or "0", 0)
        priority = int(pcp) if outer.lower() == "0x8100" and pcp else None
        tag = int(vid) if priority is not None else None
        observed.setdefault(tap, []).append((int(Decimal(epoch) * 10**9), int(length), src.lower(),
                                             dst.lower(), etype, tag, priority))
    return observed


def verify_headers(phase, packets, tap, source, target, config, *, egress):
    lo, lo_end = phase["before"][tap]["qdisc_span_ns"]
    hi_start, hi = phase["after"][tap]["qdisc_span_ns"]
    if hi_start <= lo_end:
        raise ValueError(f"{tap}: no stable counting interval")
    inner, outer = [0] * 4, [0] * 4
    expected_pcp = phase["pcp"]
    goose = background = byte_count = incorrect_goose = incorrect_background = 0
    for at, length, src, dst, etype, vid, pcp in packets:
        if not lo <= at <= hi:
            continue
        band = config["default_queue"] if pcp is None else config["pcp_to_queue"][pcp]
        outer[band] += 1
        if not lo_end <= at < hi_start:
            continue
        inner[band] += 1
        if etype == 0x88b8 and src == source["mac"]:
            goose += 1
            incorrect_goose += (vid, pcp) != (0, 4)
        if etype == 0x88b5:
            background += 1
            byte_count += length
            incorrect_background += ((vid, pcp) != (0, expected_pcp) or src != source["mac"] or
                                     dst != target["mac"] or length != phase["frame_bytes_no_fcs"])
    extent = [min((p[0] for p in packets), default=None), max((p[0] for p in packets), default=None)]
    result = {"role": "egress" if egress else "ingress", "window_ns": [lo_end, hi_start], "capture_extent_ns": extent,
              "pcap_min_by_queue": inner, "pcap_max_by_queue": outer, "goose_from_kc": goose,
              "goose_tag_mismatch": incorrect_goose, "background": background,
              "background_header_mismatch": incorrect_background, "background_original_bytes": byte_count,
              "background_mbps": byte_count * 8000 / (hi_start - lo_end)}
    checks = {"capture_spans_counters": extent[0] is not None and extent[0] <= lo <= hi <= extent[1],
              "background_present": bool(background) if phase["target_kbps"] else background == 0,
              "background_header_matches": not incorrect_background,
              "kc_goose_vid0_pcp4": bool(goose) and not incorrect_goose}
    if egress:
        queues = phase["ports"][tap]["queues"]
        counts = [queues[i]["packets"] for i in range(4)]
        result.update(queue_packets=counts, queue_drops=[queues[i]["drops"] for i in range(4)])
        checks["classification_matches"] = all(a <= n <= b for a, n, b in zip(inner, counts, outer))
        checks["q0_zero_drops"] = queues[0]["drops"] == 0
    result.update(checks=checks, passed=all(checks.values()))
    return result


def q1_counter_window(phase, workers):
    final = phase["source_events"][-1]
    receipts = final["workers"]
    if (len(receipts) != workers or any(r["event"] != "finished" or r["sent"] <= 0 or r["elapsed_s"] <= 0
                                       or r["bytes"] != r["sent"] * phase["frame_bytes_no_fcs"] for r in receipts)
            or final["sent"] != sum(r["sent"] for r in receipts) or final["bytes"] != sum(r["bytes"] for r in receipts)):
        raise ValueError("Incomplete Q1 worker evidence")
    common = [max(round(r["start_mono_s"] * 1e9) for r in receipts),
              min(round((r["start_mono_s"] + r["elapsed_s"]) * 1e9) for r in receipts)]
    stages = ("batch_before", "before", "after", "batch_after")
    if not phase["before"] or any(phase[s].keys() != phase["before"].keys() for s in stages):
        raise ValueError("Incomplete Q1 counter snapshots")
    samples = [row for s in stages for row in phase[s].values()]
    measured = [min(r["qdisc_mono_span_ns"][0] for r in phase["before"].values()),
                max(r["qdisc_mono_span_ns"][1] for r in phase["after"].values())]
    offsets = [bounds for r in samples for bounds in r["wall_minus_mono_bounds_ns"]]
    drift_min = max(0, max(lo for lo, _ in offsets) - min(hi for _, hi in offsets))
    drift_max = max(hi for _, hi in offsets) - min(lo for lo, _ in offsets)
    ordered = all(lo <= hi for lo, hi in offsets)
    durations = []
    for tap, before in phase["before"].items():
        rows = [phase[s][tap] for s in stages]
        ordered &= len({row["ifindex"] for row in rows}) == 1
        for clock in ("qdisc_mono_span_ns", "qdisc_span_ns"):
            spans = [row[clock] for row in rows]
            ordered &= all(lo <= hi for lo, hi in spans)
            ordered &= all(earlier[1] < later[0] for earlier, later in zip(spans, spans[1:]))
            durations.append(phase["after"][tap][clock][0] - before[clock][1])
    # Sampling starts 350 ms after the common start and ends 350 ms before the deadline.
    min_duration = round(0.9 * (phase["duration_s"] - 0.7) * 1e9)
    return {"workers_common_mono_ns": common, "all_tc_reads_mono_ns": measured,
            "shortest_inner_ns": min(durations), "minimum_inner_ns": min_duration,
            "wall_offset_change_lower_bound_ns": drift_min, "wall_offset_change_upper_bound_ns": drift_max,
            "wall_offset_tolerance_ns": 1_000_000,
            "passed": ordered and common[0] < measured[0] < measured[1] < common[1]
                      and min(durations) >= min_duration and drift_max <= 1_000_000}


def drain_q1(all_ports, egress, before, sent):
    time.sleep(0.5)
    deadline = time.monotonic() + 2
    while True:
        after = snapshot(all_ports)
        if all(after[t]["queues"][1]["packets"] - before[t]["queues"][1]["packets"] >= sent
               and after[t]["queue_backlog"][1] == {"qlen": 0, "backlog": 0} for t in egress):
            return after
        if time.monotonic() >= deadline:
            return after
        time.sleep(0.2)


def verify_q1_batch(phase, packets, src, egress, source, target):
    sent = phase["source_events"][-1]["sent"]
    before, after = phase["batch_before"], phase["batch_after"]
    delta = port_deltas(before, after)
    ports = {}
    for tap in [src, *egress]:
        mac_frames = [p for p in packets[tap] if p[4] == 0x88b5]
        inner = [before[tap]["qdisc_span_ns"][1], after[tap]["qdisc_span_ns"][0]]
        first = min((p[0] for p in mac_frames), default=None)
        last = max((p[0] for p in mac_frames), default=None)
        goose = [p[0] for p in packets[tap] if p[4:] == (0x88b8, 0, 4) and p[2] == source["mac"]]
        first_goose, last_goose = min(goose, default=None), max(goose, default=None)
        central = phase["proof"][tap]["window_ns"]
        valid_header = all((p[1], p[2], p[3], p[5], p[6]) == (1500, source["mac"], target["mac"], 0, 3)
                           for p in mac_frames)
        checks = {"matches_sender_count": len(mac_frames) == sent > 0, "headers_match": valid_header,
                  "batch_brackets_all_frames": first is not None and inner[0] <= first <= last < inner[1],
                  "capture_spans_batch": first_goose is not None and
                                         first_goose < before[tap]["qdisc_span_ns"][0] and
                                         last_goose > after[tap]["qdisc_span_ns"][1],
                  "stream_spans_rate_window": first is not None and first < central[0] < central[1] < last}
        port = {"pcp3_frames": len(mac_frames), "first_ns": first, "last_ns": last, "counter_window_ns": inner,
                "first_goose_ns": first_goose, "last_goose_ns": last_goose}
        if tap in egress:
            port["q1"] = delta[tap]["queues"][1]
            checks["q1_matches_pcap"] = port["q1"]["packets"] == len(mac_frames)
            checks["q1_drained"] = (before[tap]["queue_backlog"][1] == after[tap]["queue_backlog"][1]
                                    == {"qlen": 0, "backlog": 0})
        ports[tap] = {**port, "checks": checks, "passed": all(checks.values())}
    drops = {tap: [d["queues"][i]["drops"] for i in range(4)] for tap, d in delta.items()}
    return {"sent": sent, "ports": ports, "drops_by_port": drops,
            "passed": all(p["passed"] for p in ports.values()) and all(not any(row) for row in drops.values())}


def check_step2_phase(phase, packets, stats, interfaces, egress, all_ports, source, target, cfg, workers):
    src = interfaces[0]
    if set(packets) != set(interfaces) or set(stats) != set(interfaces):
        raise ValueError(f"{phase['capture']}: interface set differs from {interfaces}")
    if any("0 packets dropped by kernel" not in stats[name] for name in interfaces):
        raise ValueError(f"{phase['capture']}: missing lossless tcpdump completion")
    for bound in ("before", "after"):
        if set(phase[bound]) != set(all_ports):
            raise ValueError(f"Incomplete {bound} counter set")
    phase["ports"] = port_deltas(phase["before"], phase["after"])
    proof = {name: verify_headers(phase, packets[name], name, source, target, cfg, egress=workers == 1 and name in egress)
             for name in interfaces}
    for name in proof:
        proof[name]["role"] = "egress" if name in egress else "ingress"
    q0 = {name: phase["ports"][name]["queues"][0]["drops"] for name in all_ports}
    result = {"proof": proof, "q0_drops_all_ports": q0,
              "passed": all(p["passed"] for p in proof.values()) and not any(q0.values())}
    if workers == 1:
        return result
    phase["proof"] = proof
    actual = proof[src]["background_mbps"]
    target_mbps = phase["target_kbps"] / 1000
    batch = verify_q1_batch(phase, packets, src, egress, source, target)
    window = q1_counter_window(phase, workers)
    accounting = result["passed"] and window["passed"] and batch["passed"]
    within_target = abs(actual - target_mbps) <= target_mbps * 0.05
    result.update(input_mbps=actual, input_target_fraction=actual / target_mbps, input_within_5pct=within_target,
                  batch=batch, q1_output={name: batch["ports"][name]["q1"] for name in egress},
                  drops_by_port=batch["drops_by_port"], clock_window=window,
                  accounting_passed=accounting, passed=accounting and within_target)
    return result


def control_directions(project, qos):
    def tap(switch, peer):
        found, = [name for name, value in qos[switch]["ports"].items() if value == peer]
        return found
    src = tap("OVS-far" if project == PROJECT else "OVS", "kc-01")
    dst = tap("OVS", "uso-01")
    ingress, egress = [src], [dst]
    if project == PROJECT:
        # Older archives identify both ends through the decorative GNS3 hub.
        legacy = "Hub-transit" in qos["OVS"]["ports"].values()
        ingress.append(tap("OVS", "Hub-transit" if legacy else "OVS-far"))
        egress.insert(0, tap("OVS-far", "Hub-transit" if legacy else "OVS"))
    return ingress, egress


def step2_control(args, base, panel, require_idle, devices, report):
    from ovs_profiles import nps_egress_profile
    project = str(args.project)
    nodes = request(base + "/nodes", args.origin)
    qos = profile_topology(project, nodes, panel, args.rate_mbps)
    source, target = (endpoint(devices[n]) for n in ("kc-01", "uso-01"))
    ingress, egress = control_directions(project, qos)
    src = ingress[0]
    points = [*ingress, *egress]
    all_ports = [t for bridge in qos.values() for t in bridge["ports"]]
    cfg = nps_egress_profile(src)
    report.update(method="normalized-100m-step2/v1", source=source, target=target,
                  direction={"ingress": ingress, "egress": egress}, rate_basis="MAC frame bytes excluding FCS",
                  qos_before=qos, classification=[], q1_load=[], q1_sender="parallel-existing-source/v1")

    def collect(label, interfaces, settings, *, filename=None, workers=1, factor=1.0):
        phases = []
        filename = filename or label + ".pcapng"
        with tempfile.TemporaryDirectory(dir=args.out) as temp:
            with capture(interfaces, Path(temp), ingress=ingress, buffered=True) as files:
                # Common-clock capture is ready before the first counter sample.
                time.sleep(1.2)
                for kbps, pcp in settings:
                    require_idle()
                    batch_before = snapshot(all_ports) if workers > 1 else None
                    phase = measure(source, target, all_ports, kbps, pcp, args.seconds,
                                    q1_workers=workers, drive_factor=factor)
                    if batch_before is not None:
                        phase["batch_before"] = batch_before
                        phase["batch_after"] = drain_q1(all_ports, egress, batch_before, phase["source_events"][-1]["sent"])
                    phase.update(capture=filename, workers=workers, requested_rate_factor=factor)
                    phases.append(phase)
                    report[label].append(phase)
                    write_json(args.out / "calibration.json", report)
                time.sleep(2.2)
            path = args.out / filename
            named_capture(files, path)
            stats = {tap: file.with_suffix(".stderr").read_text().splitlines() for tap, file in files.items()}
        packets = packet_headers(path)
        for phase in phases:
            phase["capture_statistics"] = stats
            phase.update(check_step2_phase(phase, packets, stats, interfaces, egress, all_ports,
                                           source, target, cfg, workers))
        write_json(args.out / "calibration.json", report)
        return phases

    collect("classification", points, [(0, 4), (1000, 4), (1000, 0)])
    if all(p["passed"] for p in report["classification"]):
        for rate, workers in ((30000, 4), (60000, 8)):
            factor = 1.0
            for attempt in (1, 2):
                phase, = collect("q1_load", [src, *egress], [(rate, 3)], workers=workers, factor=factor,
                                 filename=f"q1-{rate // 1000}-{attempt}.pcapng")
                if phase["passed"] or not phase["accounting_passed"] or phase["input_mbps"] <= 0:
                    break
                factor = min(1.5, max(0.7, factor * rate / 1000 / phase["input_mbps"]))
    require_idle()
    report["qos_after"] = profile_topology(project, request(base + "/nodes", args.origin), panel, args.rate_mbps)
    accepted = {p["target_kbps"] for p in report["q1_load"] if p["passed"]}
    report["passed"] = accepted == {30000, 60000} and all(p["passed"] for p in report["classification"])
    if not report["passed"]:
        raise ValueError("Classification, input load or queue drops failed; see calibration.json and PCAPNG.")


def require_step2(args):
    if not getattr(args, "step2_check", False) or getattr(args, "levels", None):
        raise ValueError("Для калибровки выделенного C-источника на каскаде выполните\n"
                         f"python3 tools/nps_live_source_calibration.py --out {shlex.quote(str(args.out))} "
                         "--levels 0 30 60 85 95 --seconds 15 --repeats 3\n"
                         "Для повторного короткого контроля классификации Шага 2 укажите --step2-check без --levels.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--project", type=UUID, default=UUID(PROJECT))
    parser.add_argument("--gns", default="http://127.0.0.1")
    parser.add_argument("--panel", default="http://127.0.0.1:8089")
    parser.add_argument("--origin", default="http://127.0.0.1:3181")
    parser.add_argument("--rate-mbps", type=int, choices=(10, 100), default=100)
    parser.add_argument("--seconds", type=int, choices=range(4, 11), default=5)
    parser.add_argument("--start-devices", action="store_true", help="Start stopped nodes in the selected GNS3 project")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--step2-check", action="store_true", help="100 Mbit/s normalized PCP A/B and actual Q1 at 30/60%%")
    mode.add_argument("--classification-only", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--capacity-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--levels", type=int, nargs="+", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        require_step2(args)
    except ValueError as exc:
        parser.error(str(exc))
    identity = UUID(Path("/sys/class/dmi/id/product_uuid").read_text().strip())
    dev_vm = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")
    if dev_vm not in (identity, UUID(bytes_le=identity.bytes)):
        raise ValueError("calibration requires GNS3 VM GOOSE Dev")
    run_calibration(args)


def run_calibration(args):
    require_step2(args)
    if str(args.project) not in (PROJECT, STAR):
        raise ValueError("This calibration is bound to the audited NPS topology.")
    if args.rate_mbps != 100:
        raise ValueError("The normalized step-2 control requires the 100 Mbit/s profile.")
    base = args.gns + "/v2/projects/" + str(args.project)
    def panel(path):
        return request(f"{args.panel}/panel/{args.project}{path}", args.origin)

    def require_idle():
        run = panel("/scenario-runs")["run"]
        if run and run["status"] not in {"completed", "failed", "cancelled"}:
            raise ValueError(f"{run['id']}: a panel run is active")

    devices = {}
    def prepare_devices():
        require_idle()
        devices.update(running_devices(base, args.origin, args.start_devices))

    args.out.mkdir(exist_ok=False)
    report = {"project": str(args.project), "rate_mbps": args.rate_mbps, "completed": False}
    try:
        with run_guard(str(args.project), args.out, gns3=args.gns, prepare=prepare_devices, qos_panel=args.panel):
            step2_control(args, base, panel, require_idle, devices, report)
        report["completed"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        report["project_isolation"] = {
            path.name: json.loads(path.read_bytes())
            for path in sorted(args.out.glob("project-isolation-*.json"))}
        write_json(args.out / "calibration.json", report)


if __name__ == "__main__":
    main()
