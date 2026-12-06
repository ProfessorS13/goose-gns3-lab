"""Overload control with synthetic markers in a disposable, disconnected Linux network namespace."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import time
import traceback


IN, OUT, BRIDGE = "tap-qin", "tap-qout", "qbridge"
CASES = {"110a": (110_000, 4), "125a": (125_000, 4), "125b": (125_000, 0)}
SECOND = 1_000_000_000
PERIOD = 5_000_000
BG_BYTES, MARKER_SIZES = 1500, (130, 653)
PROJECT = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
DEST = bytes.fromhex("020000000302")
MARKER_MAC = bytes.fromhex("0200000003a1")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args):
    return subprocess.check_output(args, text=True, timeout=8)


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def nsinfo():
    return {name: os.readlink("/proc/self/ns/" + name) for name in ("net", "mnt")}


def ifnames():
    return {row["ifname"] for row in json.loads(command("ip", "-j", "link", "show"))}


def routes():
    return {v: json.loads(command("ip", "-" + v, "-j", "route", "show", "table", "all")) for v in ("4", "6")}


def hsum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_empty_namespace(parent):
    here = nsinfo()
    for kind, ns in here.items():
        require(ns != parent[kind] and ns != os.readlink("/proc/1/ns/" + kind),
                "Private mount and network namespaces are required")
    require(ifnames() == {"lo"}, "Fresh namespace must contain only lo")
    require(not any(routes().values()), "Fresh namespace already has routes")
    # /sys belongs to its mount-time network namespace. The outer namespace is untouched.
    command("mount", "-t", "sysfs", "-o", "ro,nosuid,nodev,noexec", "sysfs", "/sys")
    require({p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}, "Wrong sysfs network view")
    conf = Path("/proc/sys/net/ipv6/conf/default/disable_ipv6")
    if conf.exists():
        conf.write_text("1")
    return here


def private_tap(name, stack):
    import fcntl
    require(name in (IN, OUT), "Unknown fixture interface")
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    stack.callback(os.close, fd)
    # IFF_TAP | IFF_NO_PI | IFF_TUN_EXCL; the ioctl may only create a new TAP.
    configured = fcntl.ioctl(fd, 0x400454CA, struct.pack("16sH22x", name.encode(), 0x9002))
    require(configured[:16].rstrip(b"\0").decode() == name, "TAP identity changed")
    return fd


def setup_shape(stack):
    import fcntl
    from ovs_profiles import nps_egress_profile
    from ovs_tc import config_for, managed_features, read_state, set_offload, tree_commands, tree_diff
    infd, outfd = (private_tap(name, stack) for name in (IN, OUT))
    # Keep private TAP send memory looser than the 128-KiB leaf, including per-skb overhead.
    # The leaf qdisc must determine drop decisions in this experiment.
    def sndbuf():
        return struct.unpack("i", fcntl.ioctl(infd, 0x800454D3, bytes(4)))[0]  # TUNGETSNDBUF
    old_sndbuf = sndbuf()
    if old_sndbuf < 4 * (1 << 20):
        fcntl.ioctl(infd, 0x400454D4, struct.pack("i", 4 * (1 << 20)))  # TUNSETSNDBUF
    effective_sndbuf = sndbuf()
    require(effective_sndbuf >= 4 * (1 << 20), "Private input TAP send memory too small for queue geometry")
    command("ip", "link", "add", BRIDGE, "type", "bridge", "stp_state", "0", "mcast_snooping", "0")
    for tap in (IN, OUT):
        command("ip", "link", "set", "dev", tap, "master", BRIDGE)
        command("ip", "link", "set", "dev", tap, "up")
    command("ip", "link", "set", "dev", BRIDGE, "up")
    command("bridge", "fdb", "replace", "02:00:00:00:03:02", "dev", OUT, "master", "static")
    for tap in (IN, OUT):
        command("bridge", "link", "set", "dev", tap, "learning", "off")
    require(ifnames() == {"lo", IN, OUT, BRIDGE} and not any(routes().values()), "Fixture acquired an outside link or route")
    config = config_for(nps_egress_profile(OUT))
    features = managed_features(config)
    for tap in (IN, OUT):
        set_offload(tap, dict.fromkeys(features, False))
    for words in tree_commands(OUT, config):
        command("tc", *words[:2], "dev", OUT, *words[2:])
    def verified_state():
        state = read_state(OUT, features)
        require(tree_diff(config, state) == [], "Applied kernel profile differs from the lab")
        return state
    return infd, outfd, config, verified_state, {"original": old_sndbuf, "effective": effective_sndbuf}


@contextmanager
def capture(path, tap):
    log = path / (tap + ".tcpdump.log")
    with log.open("wb") as stream:
        process = subprocess.Popen(
            ["tcpdump", "-Z", "root", "-p", "-Q", "in" if tap == IN else "out", "-n", "-U",
             "--immediate-mode", "--time-stamp-precision=nano", "-s", "96", "-B", "4096", "-i", tap,
             "-w", str(path / (tap + ".pcap")), "ether", "src", "02:00:00:00:03:a1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stream, env={**os.environ, "LC_ALL": "C"})
        try:
            end = time.monotonic() + 5
            while time.monotonic() < end and process.poll() is None:
                if "listening on" in log.read_text():
                    break
                time.sleep(0.01)
            require(process.poll() is None and "listening on" in log.read_text(), "Capture failed: " + log.read_text())
            yield
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def fields(frame, tag_required):
    require(frame[:6] == DEST, "Unexpected destination in private fixture")
    tag = frame[12:14] == b"\x81\x00"
    require(tag or not tag_required, "Missing input priority tag")
    payload = 18 if tag else 14
    require(frame[payload-2:payload] == b"\x88\xb5", "Unexpected synthetic EtherType")
    return struct.unpack_from("!4sQQ", frame, payload)


def host_cpu():
    counters = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    row = next(r for r in Path("/proc/pressure/cpu").read_text().splitlines() if r.startswith("some "))
    return {"at_ns": time.monotonic_ns(), "jiffies": counters, "psi_some": row,
            "psi_some_us": int(re.search(r"total=(\d+)", row)[1])}


def netstats():
    return {name: {key: int((Path("/sys/class/net") / name / "statistics" / key).read_text())
                   for key in ("rx_bytes", "rx_packets", "tx_bytes", "tx_packets", "rx_dropped", "tx_dropped")}
            for name in (IN, OUT)}


def run_frames(path, binary, infd, outfd, rate, pcp, duration):
    copier = Path(__file__).resolve().with_name("closed-pair-copy")
    source_path = path / "source.jsonl"
    rx, tx = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with rx, tx, ExitStack() as files:
        err = files.enter_context((path / "source.stderr").open("wb"))
        output = files.enter_context(source_path.open("wb"))
        executable = files.enter_context(binary.open("rb"))
        rx.setblocking(False)
        default_socket_bytes = tx.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        tx.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
        effective_socket_bytes = tx.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        allowed = sorted(os.sched_getaffinity(0))
        require(len(allowed) >= 4, "The fixture requires four distinct vCPUs")
        marker_cpu, source_cpu, input_cpu, output_cpu = allowed[-4:]
        cpu_before = host_cpu()
        proc = subprocess.Popen(["taskset", "--cpu-list", str(source_cpu), f"/proc/self/fd/{executable.fileno()}",
                                 "local", str(tx.fileno()), str(rate), str(BG_BYTES), "0", str(duration)],
                                user=65534, group=65534, extra_groups=[],
                                pass_fds=(tx.fileno(), executable.fileno()), stdin=subprocess.DEVNULL, stdout=output, stderr=err)
        try:
            deadline = time.monotonic() + 3
            first = ""
            while time.monotonic() < deadline and proc.poll() is None:
                first = source_path.read_text().partition("\n")[0]
                if first:
                    break
                time.sleep(.001)
            require(first, "Missing source startup: " + (path / "source.stderr").read_text())
            info = json.loads(first)
            start = info["start_mono_ns"]
            require(os.sched_getaffinity(proc.pid) == {source_cpu}, "Source has not acquired its dedicated vCPU")
            copy = subprocess.run([str(copier), str(rx.fileno()), str(infd), str(outfd), str(start), str(duration), str(pcp),
                                   str(input_cpu), str(output_cpu), str(marker_cpu)],
                                  pass_fds=(rx.fileno(), infd, outfd), capture_output=True, timeout=duration + 3)
            (path / "receiver.stderr").write_bytes(copy.stderr)
            require(copy.returncode == 0, "Closed receiver: " + copy.stderr.decode(errors="replace"))
            data = json.loads(copy.stdout)
            require((data["marker_timer_cpu"], data["receiver_input_cpu"], data["receiver_output_cpu"]) ==
                    (marker_cpu, input_cpu, output_cpu), "Receiver affinity check differs from the requested CPUs")
            require(sum(data["handoff_bin_packets"]) == data["bg_input_packets"], "Incomplete handoff timing counts")
            events = [json.loads(row) for row in source_path.read_text().splitlines()]
            require(proc.wait(timeout=2) == 0 and events[-1]["sent"] == data["bg_input_packets"]
                    and events[-1]["reason"] == "deadline", "Source/socketpair count or deadline disagreement")
            samples = [e for e in events if e["event"] == "sample"]
            require([e["packets"] for e in samples] == data["source_timestamp_packets_per_second"] and
                    [e["bin_index"] for e in samples] == list(range(1, duration+1)), "Source JSON and frame timestamps disagree")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        cpu_after = host_cpu()
    data.update(start_mono_ns=start, duration_s=duration, target_kbps=rate, marker_pcp=pcp,
                marker_period_ns=PERIOD, marker_bytes_per_sequence=list(MARKER_SIZES), bg_bytes=BG_BYTES,
                source_cpu=source_cpu, allowed_cpus=allowed,
                source_start=info, source_end=events[-1], host_before=cpu_before, host_after=cpu_after,
                socketpair_sndbuf_bytes={"original": default_socket_bytes, "effective": effective_socket_bytes},
                receiver_binary_sha256=hsum(copier))
    return data


def read_markers(path, tap, pcp, sizes=None, slots=None):
    log = (path / (tap + ".tcpdump.log")).read_text()
    require(re.search(r"^0 packets dropped by kernel$", log, re.M), "Capture dropped packets or lacks drop statistics")
    found = {}
    with (path / (tap + ".pcap")).open("rb") as f:
        header = f.read(24)
        endians = {bytes.fromhex("4d3cb2a1"): "<", bytes.fromhex("a1b23c4d"): ">"}
        byte_order = endians.get(header[:4])
        require(byte_order and len(header) == 24 and struct.unpack_from(byte_order + "I", header, 20)[0] == 1,
                "Expected Ethernet PCAP with nanosecond timestamps")
        while raw := f.read(16):
            seconds, nanos, caplen, wirelen = struct.unpack(byte_order + "IIII", raw)
            require(38 <= caplen <= 96 and caplen <= wirelen and nanos < SECOND, "Bad marker record header")
            packet = f.read(caplen)
            require(len(packet) == caplen and packet[6:12] == MARKER_MAC, "Partial or unexpected capture record")
            tag = packet[12:14] == b"\x81\x00"
            if tag:
                require(int.from_bytes(packet[14:16], "big") == pcp << 13, "Wrong marker VID or PCP")
            magic, seq, embedded = fields(packet, tap == IN)
            require(magic == b"QMRK" and seq not in found, "Duplicate or unknown marker")
            if sizes:
                # When a kernel path stripped a VLAN tag, the captured Ethernet frame is four bytes shorter.
                require(wirelen + (0 if tag else 4) == sizes[(seq-1) % len(sizes)], "Unexpected captured marker length")
            if slots is not None:
                payload = 18 if tag else 14
                slots[seq] = struct.unpack_from("!Q", packet, payload + 20)[0]
            found[seq] = (seconds * SECOND + nanos, embedded)
    return found


def analyse(directory):
    read = lambda name: json.loads((directory / name).read_bytes())
    m = read("measure.json")
    before, after = read("tc-before.json"), read("tc-after.json")
    leaf = lambda state: {q["handle"]: q for q in state["qdiscs"] if q["kind"] == "bfifo"}
    d = {f"Q{i}": {key: leaf(after)[f"2{i+1}:"][key] - leaf(before)[f"2{i+1}:"][key]
                     for key in ("bytes", "packets", "drops")} for i in range(4)}
    for q in leaf(after).values():
        require(q["qlen"] == 0 and q["backlog"] == 0, "Queue did not drain before final counters")
    sizes = m.get("marker_bytes_per_sequence")
    input_slots = {} if "marker_scheduled_slots" in m else None
    output_slots = {} if input_slots is not None else None
    initial = read_markers(directory, IN, m["marker_pcp"], sizes, input_slots)
    final = read_markers(directory, OUT, m["marker_pcp"], sizes, output_slots)
    received = m["marker_out_sequence"]
    require(set(initial) == set(range(1, m["marker_in"] + 1)), "Ingress capture and marker sender disagree")
    require(set(final) <= set(initial) and sorted(final) == sorted(received), "Output capture and TAP reader disagree")
    delays = []
    for seq, (output_time, embedded) in final.items():
        input_time, original = initial[seq]
        require(embedded == original and output_time >= input_time, "Clock inversion or mismatched marker")
        delays.append((output_time - input_time) / 1e6)
    require(delays, "No matched marker")
    delays.sort()
    def percentile(p):
        return delays[math.ceil(p * len(delays)) - 1]
    duration = m["duration_s"]
    rate = m["target_kbps"]
    rates = [x * m["bg_bytes"] * 8 / 1000 for x in m["ingress_packets_per_second"]]
    require(len(rates) == duration, "Incomplete per-second input evidence")
    output = [size * 8 / 1000 for size in m["output_bytes_per_second"]]
    output_l1 = [(size + n * 24) * 8 / 1000 for size, n in zip(m["output_bytes_per_second"],
                                                                 m["output_packets_per_second"])]
    host0, host1 = m["host_before"], m["host_after"]
    jiffies = [y - x for x, y in zip(host0["jiffies"], host1["jiffies"])]
    elapsed_ns = host1["at_ns"] - host0["at_ns"]
    marker_loss = sorted(initial.keys() - final.keys())
    in_pkts = m["bg_input_packets"] + m["marker_in"]
    out_pkts = m["bg_output_packets"] + len(received)
    sums = {field: sum(q[field] for q in d.values()) for field in ("packets", "drops")}
    require(sums == {"packets": out_pkts, "drops": in_pkts - out_pkts}, "tc and both TAPs disagree")
    net_before, net_after = read("net-before.json"), read("net-after.json")
    require(net_after[IN]["rx_packets"] - net_before[IN]["rx_packets"] == in_pkts and
            net_after[OUT]["tx_packets"] - net_before[OUT]["tx_packets"] == out_pkts,
            "Private TAP sysfs packets disagree with measurements")
    require(d["Q0"]["packets"] == (len(final) if m["marker_pcp"] == 4 else 0), "Wrong marker classification")
    require(d["Q1"]["packets"] == d["Q2"]["packets"] == 0, "Unexpected packets in Q1 or Q2")
    checks = {"input_mean_within_5pct": abs(sum(rates) / duration / rate - 1) <= 0.05,
              "each_input_second_within_5pct": all(abs(r / rate - 1) <= 0.05 for r in rates),
              "only_q3_drops": d["Q3"]["drops"] > 0 and all(d[q]["drops"] == 0 for q in ("Q0", "Q1", "Q2")),
              "q0_markers_all_delivered": not marker_loss if m["marker_pcp"] == 4 else None}
    result = {"case": directory.name, "duration_s": duration, "input_target_kbps": rate,
            "input_mean_kbps": sum(rates) / duration, "input_kbps_per_full_second": rates,
            "background_ingress_outside_window": m["ingress_after_window"] + m["ingress_before_window"],
            "output_frame_bytes_basis": "as read from private TAP, excludes FCS",
            "output_mean_kbps": sum(output) / duration, "output_kbps_per_full_second": output,
            "output_l1_est_mean_kbps": sum(output_l1) / duration,
            "queue_deltas": d, "marker_pcp": m["marker_pcp"], "markers_sent": len(initial),
            "markers_received": len(final), "marker_loss": len(marker_loss), "missing_marker_sequence": marker_loss,
            "marker_slots_skipped": m["marker_slots_skipped"],
            "matched_latency_ms": {"p50": percentile(.5), "p99": percentile(.99), "max": delays[-1]},
            "source_cpu_pct_one_vcpu": 100 * m["source_end"]["process_cpu_s"] / m["source_end"]["elapsed_s"],
            "vm_cpu_busy_pct": 100 * (sum(jiffies) - jiffies[3] - jiffies[4]) / sum(jiffies),
            "vm_cpu_psi_some_pct": (host1["psi_some_us"] - host0["psi_some_us"]) * 100000 / elapsed_ns,
            "cpu_observation_s": elapsed_ns / SECOND, "checks": checks,
            "passed": all(value is not False for value in checks.values())}
    if sizes:
        result["markers_by_frame_bytes"] = {}
        for i, size in enumerate(sizes):
            seqs = [seq for seq in initial if (seq-1) % len(sizes) == i]
            matched = sorted((final[seq][0] - initial[seq][0]) / 1e6 for seq in seqs if seq in final)
            result["markers_by_frame_bytes"][str(size)] = {"sent": len(seqs), "received": len(matched),
                "loss": len(seqs)-len(matched), "p99_ms": matched[math.ceil(0.99*len(matched))-1] if matched else None,
                "max_ms": max(matched) if matched else None}
    if input_slots is not None:
        sequences = sorted(initial)
        planned = (duration * SECOND - 1) // m["marker_period_ns"]
        require(m["marker_scheduled_slots"] == planned and planned - len(sequences) == m["marker_slots_skipped"],
                "Marker schedule/ingress count disagreement")
        require(all(output_slots[n] == input_slots[n] for n in final), "Marker slot changed during delivery")
        slots = [input_slots[n] for n in sequences]
        require(slots == sorted(set(slots)) and 1 <= slots[0] <= slots[-1] <= planned,
                "Duplicate or out-of-range scheduled marker slot")
        lateness = sorted(initial[n][1] - m["start_mono_ns"] - input_slots[n]*m["marker_period_ns"] for n in sequences)
        require(lateness[0] >= 0 and lateness[-1] < m["marker_period_ns"], "Embedded clock outside marker slot")
        gaps = sorted((initial[b][0]-initial[a][0])/1e6 for a,b in zip(sequences, sequences[1:]))
        require(gaps and gaps[0] >= 0, "Insufficient or unordered marker ingress timestamps")
        result["marker_schedule"] = {
            "planned_slots": planned, "skipped": planned-len(sequences), "timer_cpu": m["marker_timer_cpu"],
            "prewrite_lateness_p99_ms": lateness[math.ceil(.99*len(lateness))-1]/1e6,
            "tap_interval_p50_ms": gaps[math.ceil(.5*len(gaps))-1],
            "tap_interval_p99_ms": gaps[math.ceil(.99*len(gaps))-1], "tap_interval_max_ms": gaps[-1]}
        result["background_handoff"] = {key: m[key] for key in ("handoff_bin_upper_ns", "handoff_bin_packets",
              "handoff_max_ns", "tap_write_max_ns_one_in_64", "tap_write_samples")}
    return result


def run_child(args, parent):
    # Imports resolve from the repository. Isolated Python installs can use the installed lab directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.append("/opt/gns3-lab-panel/tools")
    current = check_empty_namespace(parent)
    rate, pcp = CASES[args.case]
    with ExitStack() as stack:
        infd, outfd, config, tc, tap_memory = setup_shape(stack)
        observed_source = hsum(args.binary)
        require(observed_source == args.source_sha256, "Source executable changed since verification")
        save(args.out / "isolation.json", {"parent": parent, "private": current, "interfaces": sorted(ifnames()),
             "routes": routes(), "capture_timestamp": "CLOCK_REALTIME via libpcap nanosecond software timestamps",
             "source_binary_sha256": observed_source, "fixture_sha256": hsum(Path(__file__)),
             "links": json.loads(command("ip", "-j", "-d", "link", "show")), "kernel_profile": config,
             "input_tap_socket_sndbuf_bytes": tap_memory})
        save(args.out / "tc-before.json", tc())
        save(args.out / "net-before.json", netstats())
        with capture(args.out, IN), capture(args.out, OUT):
            data = run_frames(args.out, args.binary, infd, outfd, rate, pcp, 2 if args.smoke else 15)
            save(args.out / "measure.json", data)
            time.sleep(0.6)
        save(args.out / "tc-after.json", tc())
        save(args.out / "net-after.json", netstats())
        require(ifnames() == {"lo", IN, OUT, BRIDGE} and not any(routes().values()), "Fixture changed during run")
    result = analyse(args.out)
    save(args.out / "summary.json", result)
    print(json.dumps({k: v for k, v in result.items() if not isinstance(v, list)}), flush=True)
    return 0 if result["passed"] else 1


def private_worker(args, parent):
    """Launched only by the lease holder, in a fresh interpreter with no inherited guard descriptors."""
    os.setsid()
    with (args.out.parent / (args.out.name + ".stdout")).open("wb") as out, \
            (args.out.parent / (args.out.name + ".stderr")).open("wb") as err:
        os.dup2(out.fileno(), 1)
        os.dup2(err.fileno(), 2)
        try:
            if hasattr(os, "unshare"):
                os.unshare(os.CLONE_NEWNET | os.CLONE_NEWNS)
            else:
                # Python <3.12; the ABI constants are from Linux sched.h.
                import ctypes
                libc = ctypes.CDLL(None, use_errno=True)
                if libc.unshare(0x40000000 | 0x00020000):
                    code = ctypes.get_errno()
                    raise OSError(code, os.strerror(code))
            command("mount", "--make-rprivate", "/")
            return_code = run_child(args, parent)
        except Exception:
            traceback.print_exc()
            return_code = 2
        sys.exit(return_code)


def one_trial(args):
    args.out.mkdir(mode=0o700)
    worker = multiprocessing.get_context("spawn").Process(target=private_worker, args=(args, nsinfo()))
    worker.start()
    try:
        worker.join(timeout=45)
        require(worker.exitcode is not None, "Closed fixture exceeded its time limit")
        return worker.exitcode
    finally:
        if worker.is_alive():
            if os.getpgid(worker.pid) == worker.pid:
                os.killpg(worker.pid, signal.SIGTERM)
            else:
                worker.terminate()
            worker.join(timeout=3)
            if worker.is_alive():
                worker.kill()
                worker.join()
        worker.close()


def require_quiet_devices(snapshot, evidence):
    require(snapshot["single_project_exclusive"] and snapshot["polling_paused"] and
            snapshot["opened_projects"] == [PROJECT], "Parked cascade is required")
    target, = [p for p in snapshot["projects"] if p["project_id"] == PROJECT]
    states = {n["name"]: n["status"] for n in target["nodes"] if n["node_type"] == "docker"}
    expected = dict.fromkeys(("kc-01", "uso-01", "uso-02", "uso-03"), "stopped")
    expected["bg-01"] = "started"
    require(states == expected and [c["name"] for c in snapshot["containers"]] == ["GNS3.bg-01." + PROJECT],
            "The four GOOSE nodes must be stopped and only bg-01 running for the disconnected control")
    output = command("docker", "top", snapshot["containers"][0]["id"], "-eo", "pid,comm,args")
    evidence.write_text(output)
    require("sleep infinity" in output and not any(name in output for name in
            ("goose-bg-source", "goose-device", "scenario_traffic.py")), "bg-01 is not idle")


def run_measurements(args):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.append("/opt/gns3-lab-panel/tools")
    from project_isolation import run_guard
    require(os.geteuid() == 0, "A fresh Linux network and mount namespace requires root")
    require(re.fullmatch(r"[a-fA-F0-9]{64}", args.source_sha256), "Supply the approved SHA-256 from the C build receipt")
    args.source_sha256 = args.source_sha256.lower()
    args.binary = args.binary.resolve(strict=True)
    require(hsum(args.binary) == args.source_sha256, "Source binary differs from the approved SHA-256")
    args.out = args.out.resolve()
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    plans = [(r, case) for r in range(1, 4) for case in CASES] if args.action == "series" else [(1, args.case)]
    results = []
    with run_guard(PROJECT, args.out, switch=False) as guard:
        require_quiet_devices(json.loads((args.out / "project-isolation-before.json").read_bytes()),
                              args.out / "bg-before.txt")
        for repeat, case in plans:
            path = args.out / f"{case}-{repeat}"
            trial = argparse.Namespace(out=path, binary=args.binary, source_sha256=args.source_sha256,
                                       case=case, smoke=args.action == "smoke")
            exit_code = one_trial(trial)
            row = {"case": case, "repeat": repeat, "exit": exit_code, "end_utc_ns": time.time_ns()}
            if (path / "summary.json").is_file():
                row["result"] = json.loads((path / "summary.json").read_bytes())
            results.append(row)
            save(args.out / "series.json", results)
            print(f"{path.name} exit={exit_code}", flush=True)
            require("result" in row and exit_code == int(not row["result"]["passed"]),
                    "Incomplete trial; see " + str(path.with_suffix(".stderr")))
        require_quiet_devices(guard.checkpoint("closed-pair-finish"), args.out / "bg-after.txt")
    return int(any(row["exit"] for row in results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("series", "trial", "smoke"):
        sub = actions.add_parser(action)
        sub.add_argument("--binary", type=Path, default=Path(__file__).resolve().parents[1] / "runtime/goose-bg-source")
        sub.add_argument("--source-sha256", required=True, help="Expected SHA-256 from the approved source build")
        sub.add_argument("--out", type=Path, required=True, help="New evidence directory")
        if action != "series":
            sub.add_argument("--case", choices=CASES, required=True)
    actions.add_parser("analyse").add_argument("directory", type=Path, help="Existing evidence for one trial")
    args = parser.parse_args()
    if args.action == "analyse":
        print(json.dumps(analyse(args.directory), indent=2))
        return 0
    return run_measurements(args)


if __name__ == "__main__":
    sys.exit(main())
