"""Verify the dedicated source at sub-capacity loads on the audited cascade."""
import argparse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import struct
import subprocess
import threading
import time

from background_affinity import calibration_cpus, project_thread_window
from background_node import ensure_binary
import live_contract
from matrix_topology import DESCRIPTORS, ports_for
from lab_metrics import resource_summary, vm_sample
from nps_background_calibration import endpoint, snapshot, port_deltas
from nps_cascade_qos import PROJECT, profile_topology, request
from project_isolation import run_guard

_LEGACY_PORTS = ports_for("cascade")
SOURCE_TAP = _LEGACY_PORTS["bg"][1]
KC = _LEGACY_PORTS["kc"][1]
USO = tuple(_LEGACY_PORTS[f"uso{i}"][1] for i in range(1,4))
BINARY = "/usr/local/bin/goose-bg-source"
LEVELS = tuple(live_contract.LEVELS)
ENDPOINT_RX_NOTE = (
    "rx_dropped может расти после передачи копии кадра подписчику AF_PACKET. "
    "Поле uso1_rx_nohandler показывает отдельный счётчик Linux в сетевом пространстве УСО-1. "
    "Потери на тракте проверяются по seq64, сокетам uBridge и доставке GOOSE. "
    "Причину освобождения skb для конкретного EtherType устанавливает отдельная трассировка ядра."
)


def save(path, data):
    with path.open("w", encoding="utf-8") as file:
        json.dump(data, file, indent=2, allow_nan=False)


def clock_pair():
    lo = time.monotonic_ns()
    wall = time.time_ns()
    hi = time.monotonic_ns()
    return {"mono_ns": (lo + hi) // 2, "wall_ns": wall, "span_ns": hi - lo}


def wall_time(mono, left, right):
    # Interpolate guest realtime/monotonic offset across this acquisition.
    a = left["wall_ns"] - left["mono_ns"]
    b = right["wall_ns"] - right["mono_ns"]
    return mono + a + (b - a) * (mono - left["mono_ns"]) // (right["mono_ns"] - left["mono_ns"])


def sample_scheduling(directory, stopped, bg_cgroup, bridge_pids, cpu, observer_cpus):
    # Read scheduler totals from the source cgroup and the known project uBridge
    # threads. Sampling outside the packet loop leaves the C pacing unchanged.
    if observer_cpus is not None:
        os.sched_setaffinity(0, observer_cpus)
        if os.sched_getaffinity(0) != set(observer_cpus):
            raise ValueError("Sampler CPU affinity differs from the measurement profile")
    deadline = time.monotonic()
    with (directory / "vm.jsonl").open("w") as vm, (directory / "task-scheduler.jsonl").open("w") as log:
        while True:
            row = vm_sample()
            print(json.dumps(row), file=vm, flush=True)
            tasks = {}
            source_masks = {}
            for pid in bg_cgroup.read_text().split():
                proc = Path("/proc") / pid
                try:
                    if (proc / "comm").read_text().strip() == "goose-bg-source":
                        tasks[f"source/{pid}"] = (proc / "schedstat").read_text().split()
                        source_masks[pid] = sorted(os.sched_getaffinity(int(pid)))
                except (FileNotFoundError, ProcessLookupError):
                    continue
            for pid in bridge_pids:
                for thread in Path(f"/proc/{pid}/task").iterdir():
                    try:
                        tasks[f"ubridge/{pid}/{thread.name}"] = (thread / "schedstat").read_text().split()
                    except FileNotFoundError:
                        continue
            cpu_line = next(line for line in Path("/proc/stat").read_text().splitlines()
                            if line.startswith(f"cpu{cpu} "))
            print(json.dumps({"mono_ns": row["mono_ns"], "read_end_ns": time.monotonic_ns(),
                              "cpu_ticks": cpu_line, "schedstat": tasks, "source_masks": source_masks}), file=log, flush=True)
            if stopped.is_set():
                break
            deadline += 1
            stopped.wait(max(0, deadline - time.monotonic()))


def source_cgroup(container):
    init = int(subprocess.check_output(["docker", "inspect", "-f", "{{.State.Pid}}", container]))
    entry, = [line[3:] for line in Path(f"/proc/{init}/cgroup").read_text().splitlines() if line.startswith("0::")]
    group = Path("/sys/fs/cgroup") / entry.lstrip("/") / "cgroup.procs"
    if str(init) not in group.read_text().split():
        raise ValueError("Source process missing from the observed cgroup")
    return group


def source_path_counters(container, taps, devices):
    source = ["docker", "exec", container]
    device, = json.loads(subprocess.check_output([*source, "ip", "-j", "-s", "link", "show", "dev", "eth0"]))
    qdiscs = json.loads(subprocess.check_output([*source, "tc", "-s", "-j", "qdisc", "show", "dev", "eth0"]))
    sockets = {}
    for proto in ("udp", "udp6"):
        for line in (Path("/proc/net") / proto).read_text().splitlines()[1:]:
            cols = line.split()
            sockets[cols[9]] = {"protocol": proto, "local": cols[1], "remote": cols[2], "drops": int(cols[-1])}
    owners = {}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if (proc / "comm").read_text().strip() != "ubridge":
                continue
            cwd = os.readlink(proc / "cwd")
            if PROJECT not in cwd:
                continue
            for fd in (proc / "fd").iterdir():
                link = os.readlink(fd)
                if link.startswith("socket:[") and (inode := link[8:-1]) in sockets:
                    owners[inode] = {**sockets[inode], "pid": int(proc.name), "cwd": cwd}
        except (FileNotFoundError, ProcessLookupError):
            continue
    datapath = subprocess.check_output(["ovs-appctl", "dpctl/show", "system@ovs-system"], text=True)
    counters = re.search(r"^\s*lookups:\s+hit:(\d+)\s+missed:(\d+)\s+lost:(\d+)\s*$", datapath, re.M)
    if not counters:
        raise ValueError(f"Missing kernel datapath lookup counters: {datapath}")
    links = json.loads(subprocess.check_output(["ip", "-j", "-s", "link", "show"]))
    working = {row["ifname"]: row for row in links if row["ifname"] in taps}
    if working.keys() != set(taps):
        raise ValueError("Missing working interface in ip -s link")
    endpoints = {"bg-01": device}
    for name in sorted(devices.keys() - endpoints.keys()):
        row, = json.loads(subprocess.check_output(
            ["docker", "exec", devices[name]["container"], "ip", "-s", "-s", "-j", "link", "show", "eth0"]))
        endpoints[name] = row
    uso1_nohandler = int(subprocess.check_output(
        ["docker", "exec", devices["uso-01"]["container"], "cat", "/sys/class/net/eth0/statistics/rx_nohandler"]))
    return {"source_link": device, "source_qdisc": qdiscs, "ubridge_udp": owners,
            "dp_lookups": dict(zip(("hit", "missed", "lost"), map(int, counters.groups()))),
            "dpctl_show": datapath, "ip_links": working, "endpoint_links": endpoints,
            "uso1_rx_nohandler": uso1_nohandler}


def transport_delta(before, after):
    def diff(old, new):
        if new < old:
            raise ValueError("Transport counter reset during run")
        return new - old

    def links(group):
        result = {}
        if before[group].keys() != after[group].keys():
            raise ValueError(f"Link set changed: {group}")
        for name, old in before[group].items():
            new = after[group][name]
            if (old["ifindex"], old["address"]) != (new["ifindex"], new["address"]):
                raise ValueError(f"Link identity changed: {name}")
            a, b = [v.get("stats64") or v["stats"] for v in (old, new)]
            result[name] = {d: {k: diff(a[d][k], b[d][k]) for k in ("bytes", "packets", "dropped", "errors")}
                            for d in ("rx", "tx")}
        return result

    old, new = before["ubridge_udp"], after["ubridge_udp"]
    if old.keys() != new.keys() or not old:
        raise ValueError("Project uBridge socket inventory unavailable or changed")
    sockets = {}
    for inode, a in old.items():
        b = new[inode]
        if any(a[k] != b[k] for k in ("pid", "cwd", "protocol", "local", "remote")):
            raise ValueError("Project uBridge socket identity changed")
        sockets[inode] = {**b, "drops": diff(a["drops"], b["drops"])}
    delta = {"dp_lost": diff(before["dp_lookups"]["lost"], after["dp_lookups"]["lost"]),
             "ubridge_udp": sockets, "ip_links": links("ip_links"), "endpoint_links": links("endpoint_links")}
    if "uso1_rx_nohandler" in before or "uso1_rx_nohandler" in after:
        delta["uso1_rx_nohandler"] = diff(before["uso1_rx_nohandler"], after["uso1_rx_nohandler"])
    return delta


def transport_checks(transport):
    interfaces = transport["ip_links"]
    endpoints = transport["endpoint_links"]
    return {
        "dp_lost_zero": transport["dp_lost"] == 0,
        "ubridge_zero": all(v["drops"] == 0 for v in transport["ubridge_udp"].values()),
        "working_link_drops_zero": all(d["dropped"] == 0 for link in interfaces.values() for d in link.values()),
        "endpoint_tx_drops_zero": all(link["tx"]["dropped"] == 0 for link in endpoints.values()),
        "interface_errors_zero": all(d["errors"] == 0 for group in (interfaces, endpoints)
                                     for link in group.values() for d in link.values()),
    }


def subcapacity_checks(before, after, source, drops, coverage):
    old, = [q for q in before["source_qdisc"] if q.get("root")]
    new, = [q for q in after["source_qdisc"] if q.get("root")]
    if any(old[key] != new[key] for key in ("kind", "handle", "options")):
        raise ValueError("Source qdisc changed during measurement")
    if any(new[key] < old[key] for key in ("drops", "overlimits")):
        raise ValueError("Source qdisc counter reset during measurement")
    return {
        "all_queues_zero_drops": all(not any(row) for row in drops.values()),
        "source_qdisc_zero_drops": new["drops"] == old["drops"],
        "source_qdisc_zero_overlimits": new["overlimits"] == old["overlimits"],
        "source_eagain_zero": source["eagain_retries"] == 0,
        **coverage,
    }


@contextmanager
def record(tap, direction, expression, path, length, *, observer_cpus=None):
    log = path.with_suffix(".stderr")
    with log.open("wb") as error:
        proc = subprocess.Popen(
            ["tcpdump", "-n", "-Q", direction, "-B", "16384", "-s", str(length),
             "--time-stamp-precision=nano", "-i", tap, "-w", str(path), *([expression] if expression else [])],
            stderr=error, env={**os.environ, "LC_ALL": "C"})
        try:
            if observer_cpus is not None:
                os.sched_setaffinity(proc.pid, observer_cpus)
                if os.sched_getaffinity(proc.pid) != set(observer_cpus):
                    raise ValueError(f"{tap}: capture CPU affinity differs from the measurement profile")
            limit = time.monotonic() + 8
            while "listening on" not in log.read_text():
                if proc.poll() is not None or time.monotonic() >= limit:
                    raise ValueError(f"{tap}: {log.read_text()}")
                time.sleep(0.05)
            yield
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
            proc.wait(timeout=10)
    if proc.returncode or "0 packets dropped by kernel" not in log.read_text().splitlines():
        raise ValueError(f"Incomplete capture {tap}: {log.read_text()}")


def packets(path):
    magics = {b"\x4d\x3c\xb2\xa1": ("<", 1), b"\xa1\xb2\x3c\x4d": (">", 1),
              b"\xd4\xc3\xb2\xa1": ("<", 1000), b"\xa1\xb2\xc3\xd4": (">", 1000)}
    with path.open("rb") as file:
        header = file.read(24)
        endian, scale = magics[header[:4]]
        if struct.unpack(endian + "I", header[20:])[0] != 1:
            raise ValueError("Ethernet PCAP required")
        while raw := file.read(16):
            sec, part, cap, length = struct.unpack(endian + "IIII", raw)
            frame = file.read(cap)
            if len(frame) != cap:
                raise ValueError("Truncated PCAP record")
            yield sec * 10**9 + part * scale, length, frame


def background_counts(path, start, end, seconds, src, dst, sent):
    counts = [0] * seconds
    all_bytes = [0] * seconds
    expected = bytes.fromhex((dst + src).replace(":", "") + "8100000088b5") + b"GNS3"
    seen = set()
    total = previous = header_errors = out_of_order = duplicates = out_of_range = 0
    for at, length, data in packets(path):
        window = (at - start) * seconds // (end - start) if start <= at < end else None
        if window is not None:
            all_bytes[window] += length
        tagged = data[12:14] == b"\x81\x00"
        if (data[16:18] if tagged else data[12:14]) != b"\x88\xb5":
            continue
        total += 1
        if length != 1500 or not data.startswith(expected) or len(data) < 38:
            header_errors += 1
            continue
        sequence = int.from_bytes(data[22:30], "big")
        out_of_order += sequence < previous
        duplicates += sequence in seen
        out_of_range += not 1 <= sequence <= sent
        previous = sequence
        seen.add(sequence)
        if window is not None:
            counts[window] += 1
    missing = sent - sum(1 <= seq <= sent for seq in seen)
    membership = bytearray(sent)
    for seq in seen:
        if 1 <= seq <= sent:
            membership[seq - 1] = 1
    return {"complete_frames": total, "last_observed_seq": previous, "header_errors": header_errors,
            "out_of_order": out_of_order, "missing": missing, "duplicates": duplicates, "out_of_range": out_of_range,
            "sequence_set_sha256": hashlib.sha256(membership).hexdigest(),
            "complete_sequence_set": missing == duplicates == out_of_range == 0, "packets_per_second": counts,
            "all_captured_l2_mbps": [n * 8 / 1e6 for n in all_bytes],
            "l2_mbps": [n * 1500 * 8 / 1e6 for n in counts],
            "l1_mbps": [n * 1524 * 8 / 1e6 for n in counts]}


def delivery(directory, start, end):
    def goose(path):
        for t, _, frame in packets(path):
            cursor = 12
            while frame[cursor:cursor + 2] in (b"\x81\x00", b"\x88\xa8"):
                cursor += 4
            if frame[cursor:cursor + 2] == b"\x88\xb8":
                yield t, frame

    def expected_tag(frame):
        return frame[12:18] == b"\x81\x00\x80\x00\x88\xb8"

    outgoing = [(t, frame) for t, frame in goose(directory / "kc.pcap") if start <= t < end]
    tx_unexpected = sum(not expected_tag(frame) for _, frame in outgoing)
    results = {}
    for i, name in enumerate(USO, 1):
        received = defaultdict(deque)
        rx_unexpected = 0
        for t, frame in goose(directory / f"uso{i}.pcap"):
            received[frame].append(t)
            if start <= t < end and not expected_tag(frame):
                rx_unexpected += 1
        latency = []
        for t, frame in outgoing:
            matches = received[frame]
            while matches and matches[0] < t:
                matches.popleft()
            if matches:
                latency.append((matches.popleft() - t) / 1e6)
        latency.sort()
        results[name] = {"tx": len(outgoing), "matched": len(latency), "unmatched": len(outgoing) - len(latency),
                         "tx_unexpected_tag": tx_unexpected, "rx_unexpected_tag": rx_unexpected,
                         "p99_ms": latency[math.ceil(0.99 * len(latency)) - 1] if latency else None,
                         "max_ms": max(latency, default=None)}
    return results


def phase(directory, rate, seconds, devices, taps, masks):
    directory.mkdir()
    bg, uso, kc = (devices[n] for n in ("bg-01", "uso-01", "kc-01"))
    # Linux may expose a VLAN tag as packet metadata to socket BPF, then libpcap
    # reconstructs it in the capture file. Inspect VLAN and EtherType after capture.
    bg_filter = f"ether src {bg['mac']}"
    goose_filter = f"ether src {kc['mac']}"
    with ExitStack() as live:
        for name, direction, tap, expr, size in (
                ("offered", "in", SOURCE_TAP, bg_filter, 40), ("delivered", "out", USO[0], None, 40),
                ("kc", "in", KC, goose_filter, 2048),
                *((f"uso{i}", "out", tap, goose_filter, 2048) for i, tap in enumerate(USO, 1))):
            live.enter_context(record(tap, direction, expr, directory / (name + ".pcap"), size,
                                      observer_cpus=masks["observer_cpus"]))
        path_before = source_path_counters(bg["container"], taps, devices)
        before = snapshot(taps)
        with project_thread_window(directory, PROJECT, devices, masks["project_ubridges"]):
            left = clock_pair()
            stopped = threading.Event()
            bridge_pids = {r["pid"] for r in path_before["ubridge_udp"].values()}
            worker = live.enter_context(ThreadPoolExecutor(max_workers=1))
            sampler = worker.submit(sample_scheduling, directory, stopped, source_cgroup(bg["container"]),
                                    bridge_pids, masks["source_cpu"], masks["observer_cpus"])
            try:
                log = directory / "source.jsonl"
                command = ["docker", "exec", "-i", bg["container"], "taskset", "-c", str(masks["source_cpu"]),
                           BINARY, "live", "cascade", str(rate * 1000), "1500", "0", str(seconds)]
                with log.open("wb") as output, (directory / "source.stderr").open("wb") as errors:
                    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=errors) as generator:
                        if generator.wait(timeout=seconds + 15):
                            raise ValueError((directory / "source.stderr").read_text())
            finally:
                stopped.set()
                sampler.result(timeout=5)
            right = clock_pair()
            time.sleep(1.3)
        after = snapshot(taps)
        path_after = source_path_counters(bg["container"], taps, devices)
    events = [json.loads(row) for row in log.read_text().splitlines()]
    first, last = events[0], events[-1]
    start = wall_time(first["start_mono_ns"], left, right)
    end = wall_time(first["start_mono_ns"] + seconds * 10**9, left, right)
    directions = {n: background_counts(directory / (n + ".pcap"), start, end, seconds, bg["mac"], uso["mac"], last["sent"])
                  for n in ("offered", "delivered")}
    ingress = directions["offered"]
    rates = ingress["l2_mbps"]
    avg = sum(rates) / seconds
    delta = port_deltas(before, after)
    drops = {p: [v["queues"][q]["drops"] for q in range(4)] for p, v in delta.items()}
    goose = delivery(directory, start, end)
    transport = transport_delta(path_before, path_after)
    observed_masks = [mask for line in (directory / "task-scheduler.jsonl").read_text().splitlines()
                      for mask in json.loads(line)["source_masks"].values()]
    checks = {
        "source_cpu_isolated": bool(observed_masks) and all(mask == [masks["source_cpu"]] for mask in observed_masks),
        "complete_seconds": len([r for r in events if r.get("event") == "sample"]) == seconds,
        "start_finish": first["event"] == "started" and last["event"] == "finished",
        "per_second_and_mean": all(abs(value - rate) <= rate * 0.05 for value in [*rates, avg]),
        "headers_and_sequences": all(d["header_errors"] == d["duplicates"] == d["out_of_range"] == 0
                                     for d in directions.values()),
        "goose_active": all(v["tx"] > 0 and v["matched"] > 0 for v in goose.values()),
        "goose_delivery": all(v["tx"] == v["matched"] for v in goose.values()),
        "goose_tag": all(not (v["tx_unexpected_tag"] or v["rx_unexpected_tag"]) for v in goose.values()),
        **transport_checks(transport),
    }
    coverage = {"submitted_observed_on_ingress": ingress["complete_sequence_set"],
                "ingress_and_egress_same_frames": (
                    ingress["sequence_set_sha256"] == directions["delivered"]["sequence_set_sha256"])}
    checks.update(subcapacity_checks(path_before, path_after, last, drops, coverage))
    result = {"rate_mbps": rate, "seconds": seconds, "clocks": [left, right], "measurement_window": [start, end],
              "directions": directions, "ingress_mean_mbps": avg, "egress_mean_mbps": sum(directions["delivered"]["l2_mbps"]) / seconds,
              "goose": goose, "cpu_vm": resource_summary(directory / "vm.jsonl"), "source": last,
              "transport_before": path_before, "transport_after": path_after, "transport_delta": transport,
              "endpoint_rx_dropped": {n: v["rx"]["dropped"] for n, v in transport["endpoint_links"].items()},
              "endpoint_rx_note": ENDPOINT_RX_NOTE,
              "drops": drops, "counters_before": before, "counters_after": after, "checks": checks,
              "sequence_coverage": coverage,
              "passed": all(checks.values())}
    save(directory / "phase.json", result)
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--topology", choices=DESCRIPTORS,
                     help="Select a topology for schema-validated windows. Omitting it retains the historical cascade report.")
    cli.add_argument("--levels", type=int, nargs="+", choices=LEVELS, default=LEVELS)
    cli.add_argument("--seconds", type=int, choices=range(3, 31), default=15)
    cli.add_argument("--repeats", type=int, choices=(1, 2, 3), default=3)
    cli.add_argument("--pin-observers", action="store_true",
                     help="Accepted for compatibility. Calibration always isolates the source vCPU.")
    args = cli.parse_args()
    if args.topology:
        from matrix_runner import execute_series, plan_series
        plan = plan_series(topologies=[args.topology], levels=list(args.levels), repeats=args.repeats, measure_s=args.seconds)
        execute_series(plan,args.out)
        return 0
    if Path("/sys/class/dmi/id/product_uuid").read_text().strip() != "f8726c57-99fc-2f42-a55f-fa07ea5569bf":
        raise ValueError("This runner is bound to the audited VM")
    origin = "http://127.0.0.1:3181"
    base = "http://127.0.0.1/v2/projects/" + PROJECT
    def panel(path):
        return request("http://127.0.0.1:8089/panel/" + PROJECT + path, origin)
    args.out.mkdir(exist_ok=False, parents=True)
    results = []
    with run_guard(PROJECT, args.out) as guard:
        nodes = request(base + "/nodes", origin)
        source_node, = [node for node in nodes if node["name"] == "bg-01"]
        devices = {n["name"]: endpoint(n) for n in nodes if n["node_type"] == "docker"}
        if set(devices) != {"kc-01", "uso-01", "uso-02", "uso-03", "bg-01"}:
            raise ValueError("Expected five distinct project endpoints")
        profile = profile_topology(PROJECT, nodes, panel, 100)
        taps = [tap for bridge in profile.values() for tap in bridge["normalized"]]
        if len(set(taps)) != 7 or SOURCE_TAP not in taps:
            raise ValueError("Expected seven verified managed outputs")
        source_binary, identity = ensure_binary(PROJECT, source_node)
        if source_binary != BINARY:
            raise ValueError("Unexpected source executable")
        with calibration_cpus() as masks:
            save(args.out / "setup.json", {"devices": devices, "affinity": masks, "binary_sha256": identity,
                                           "taps": taps, "profile": profile})
            for rate in args.levels:
                for rep in range(1, args.repeats + 1):
                    name = f"load-{rate:03d}-{rep}"
                    masks["project_ubridges"] = guard.checkpoint(name + "-before")["ubridges"]
                    result = phase(args.out / name, rate, args.seconds, devices, taps, masks)
                    guard.checkpoint(name + "-after")
                    results.append({"name": name, "rate": rate, "mean": result["ingress_mean_mbps"],
                                    "uso1_rx_dropped": result["endpoint_rx_dropped"]["uso-01"],
                                    "uso1_rx_nohandler": result["transport_delta"]["uso1_rx_nohandler"],
                                    "endpoint_rx_note": ENDPOINT_RX_NOTE,
                                    "passed": result["passed"], "checks": result["checks"]})
                    save(args.out / "index.json", results)
                    print(name, result["ingress_mean_mbps"], result["checks"], flush=True)
    return int(any(not row["passed"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
