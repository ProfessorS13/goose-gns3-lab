#!/usr/bin/env python3
"""Audit runtime source and quantify external Linux GOOSE timing evidence."""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys


ROOT = next((parent for parent in Path(__file__).resolve().parents
             if (parent / "tools" / "analyze_goose_capture.py").is_file()), None)
RAW_GOOSE = ("ether[12:2] = 0x88b8 or "
             "(ether[12:2] = 0x8100 and ether[16:2] = 0x88b8)")
ENTRIES = {
    "publisher_manager.c": ("publisher_manager_tick", "publisher_replace_dataset", "publisher_manager_deadline"),
    "subscriber_manager.c": ("subscriber_manager_tick", "subscriber_manager_deadline", "listener", "decode_dataset", "same_dataset", "event", "reject"),
    "device_control.c": ("device_control_tick", "apply_due_actions", "apply_request", "timed_request",
                         "prepare_plan", "finish_plan", "device_control_deadline"),
    "device_log.c": ("device_log_rt", "device_log_dataset", "reserve_record", "commit_record",
                     "append_number", "token", "device_log_monotonic_ns", "device_log_ok"),
    "main_runtime.c": ("sleep_until", "wait_for_rx"),
}
CALLS = {
    "dynamic-allocation": r"malloc|calloc|realloc|free|strdup|MmsValue_(?:new\w+|clone|delete)|LinkedList_(?:create|insertAfter|add|destroy\w*)|json_tokener_new\w*|json_object_new\w*",
    "blocking-wait": r"pthread_mutex_lock|pthread_rwlock_\w*lock|pthread_cond_\w*wait|sem_wait|poll|select|sleep|usleep|nanosleep",
    "io-or-synchronous-logging": r"printf|puts|fprintf|fputs|fwrite|fflush|fopen|open|write|fsync|device_logf|device_log_event",
    "managed-runtime-or-ui": r"PyObject_Call\w*|PyGC_\w+|GC_\w+|gtk_\w+|QApplication_\w+",
}


def mask_c(source):
    blocks = r'/\*[\s\S]*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
    return re.sub(blocks, lambda match: re.sub(r"[^\n]", " ", match[0]), source)


def section(source, name):
    start = re.search(r"\b" + name + r"\s*\([^;{}]*\)\s*\{", source)
    if not start:
        raise ValueError(f"Audit entry {name} was not found. Update the entry map.")
    depth = 1
    for token in re.finditer(r"[{}]", source[start.end():]):
        depth += 1 if token[0] == "{" else -1
        if not depth:
            return start.end(), start.end() + token.start()
    raise ValueError(f"Unclosed block: {name}")


def static_audit(args):
    if args.root is None:
        raise ValueError("Provide --root for source audit outside a checkout.")
    root = args.root / "src" / "device"
    findings = []

    def inspect(path, source, bounded, entry):
        first, end = bounded
        body = source[first:end]
        absolute_rx_wait = (entry == "wait_for_rx" and re.search(
            r"timerfd_settime\s*\(\s*wait->fds\[0\]\.fd\s*,\s*TFD_TIMER_ABSTIME\s*,", body))
        for kind, calls in CALLS.items():
            for match in re.finditer(r"\b(" + calls + r")\s*\(", body):
                if match[1] == "poll" and absolute_rx_wait and re.match(
                        r"poll\s*\(\s*wait->fds\s*,\s*wait->count\s*,\s*-1\s*\)", body[match.start():]):
                    continue
                findings.append({"file": path.relative_to(args.root).as_posix(),
                                 "line": source.count("\n", 0, first + match.start()) + 1,
                                 "entry": entry, "kind": kind, "call": match[1]})
        for match in re.finditer(r"\bCLOCK_(?:REALTIME|TAI|REALTIME_COARSE)\b", source[first:end]):
            findings.append({"file": path.relative_to(args.root).as_posix(),
                             "line": source.count("\n", 0, first + match.start()) + 1,
                             "entry": entry, "kind": "wall-clock", "call": match[0]})
        for match in re.finditer(r"\bclock_nanosleep\s*\(([^,]*),([^,]*)", source[first:end]):
            if (match[1].strip(), match[2].strip()) != ("CLOCK_MONOTONIC", "TIMER_ABSTIME"):
                findings.append({"file": path.relative_to(args.root).as_posix(),
                                 "line": source.count("\n", 0, first + match.start()) + 1,
                                 "entry": entry, "kind": "nonabsolute-wait", "call": "clock_nanosleep"})

    for file, names in ENTRIES.items():
        path = root / file
        source = mask_c(path.read_text(encoding="utf-8"))
        for name in names:
            inspect(path, source, section(source, name), name)
    main = root / "main_runtime.c"
    source = mask_c(main.read_text(encoding="utf-8"))
    loop = re.search(r"\bwhile\s*\(\s*running\s*\)", source)
    if not loop or "cleanup:" not in source[loop.start():]:
        raise ValueError("Update the source range for the runtime loop.")
    inspect(main, source, (loop.start(), source.index("cleanup:", loop.start())), "runtime loop")
    return {"findings": findings, "kind": "lexical audit of known local call paths",
            "follow_up": "Recheck transitive paths when code or the libIEC61850 pin changes. "
                         "Verify timing and capture quality on the target with measurements."}, bool(findings)


def summary(values):
    ordered = sorted(values)
    result = {"samples": len(ordered), "max_us": ordered[-1] / 1000 if ordered else None}
    for name, rank in (("p50_us", 500), ("p99_us", 990), ("p99.9_us", 999)):
        result[name] = ordered[(rank * len(ordered) + 999) // 1000 - 1] / 1000 if ordered else None
    result["p99_9_sample_count_at_least_1000"] = len(ordered) >= 1000
    return result


def interface_drop(before, after, name, window):
    if not before and not after:
        return None
    if not before or not after:
        raise ValueError("Supply both interface counter reports.")
    items = [json.loads(path.read_text(encoding="utf-8"))["interface"] for path in (before, after)]
    if any(item["name"] != name or item.get("rx_dropped") is None for item in items):
        raise ValueError("rx_dropped reports must refer to the receiving interface.")
    if (items[0]["ifindex"], items[0]["boot_id"], items[0]["netns"]) != (
            items[1]["ifindex"], items[1]["boot_id"], items[1]["netns"]):
        raise ValueError("Receiving interface identity changed between reports.")
    if items[1]["monotonic_ns"] <= items[0]["monotonic_ns"]:
        raise ValueError("Interface samples are out of order.")
    if not window["window_available"] or not (
            items[0]["wall_after_ns"] <= window["start_ns"] <= window["end_ns"] <= items[1]["wall_before_ns"]):
        raise ValueError("rx_dropped snapshots must bracket the capture on its Linux clock.")
    delta = items[1]["rx_dropped"] - items[0]["rx_dropped"]
    if delta < 0:
        raise ValueError("rx_dropped was reset.")
    return delta


def latency(args):
    if args.root is None:
        raise ValueError("Provide --root to locate the repository's PCAPNG matcher.")
    sys.path.insert(0, str(args.root / "tools"))
    from analyze_goose_capture import measure_stream, observation_window, read_observations

    digest, meta, groups = read_observations(args.capture, [args.tx, args.rx], {args.source_mac.lower()},
                                            include_hash=True, timeout=120)
    window = observation_window(meta[args.tx], meta[args.rx], args.deadline_ms)
    rows, bad, thresholds_failed = [], not window["window_available"], False
    for stream, frames in sorted(groups.items()):
        if not frames.get(args.tx):
            continue
        evidence = []
        measured = measure_stream(frames, args.tx, args.rx, window, args.deadline_ms, evidence=evidence)
        if measured is None:
            continue
        reasons = list(measured["quality_reasons"])
        if not args.same_linux_clock:
            reasons.append("clock_not_confirmed")
        if measured["ambiguous_source_frames"]:
            reasons.append("ambiguous_tx")
        good = not reasons
        delays, jitter = [], []
        order = Counter(tx for _, tx, _ in evidence)
        previous = None
        if good:
            for _, tx, rx in sorted(evidence, key=lambda item: item[1]):
                if rx is None or order[tx] != 1:
                    previous = None
                    if rx is None:
                        continue
                delay = rx - tx
                delays.append(delay)
                if previous is not None:
                    jitter.append(abs(delay - previous))
                previous = delay if order[tx] == 1 else None
        bad |= not good or not delays
        on_time = measured["observed"] if good else None
        eligible = measured["eligible"]
        fraction = on_time / eligible if on_time is not None and eligible else None
        if args.min_on_time_fraction is not None:
            thresholds_failed |= fraction is None or fraction < args.min_on_time_fraction
        rows.append({"stream": stream[3], "eligible": eligible, "on_time": on_time, "on_time_fraction": fraction,
                     "late": measured["receiver_after_deadline"] if good else None,
                     "no_receive_evidence": measured["receiver_unseen"] if good else None, "quality_ok": good,
                     "quality_reasons": reasons, "ambiguous_tx": measured["ambiguous_source_frames"],
                     "delay": summary(delays), "absolute_jitter": summary(jitter)})
    dropped = interface_drop(args.rx_before, args.rx_after, args.rx, window)
    evidence_ok = not bad and dropped == 0 and bool(rows)
    return {"sha256": digest, "clock_scope": "single Linux clock affirmed" if args.same_linux_clock else "unverified",
            "tx": args.tx, "rx": args.rx, "deadline_ms": args.deadline_ms, "load": args.load_label,
            "rx_dropped_delta": dropped, "window": window, "interfaces": meta,
            "evidence_ok": evidence_ok, "min_on_time_fraction": args.min_on_time_fraction,
            "thresholds_met": not thresholds_failed if args.min_on_time_fraction is not None else None,
            "streams": rows}, not evidence_ok or thresholds_failed


def intervals(args):
    fields = ("frame.time_epoch", "frame.interface_id", "eth.src", "goose.gocbRef", "goose.appid",
              "goose.t", "goose.stNum", "goose.sqNum", "goose.timeAllowedtoLive")
    flt = "goose && !_ws.malformed && frame.cap_len == frame.len"
    output = subprocess.run([args.tshark, "-n", "-r", str(args.capture), "-Y", flt, "-T", "fields",
                             "-E", "occurrence=f", *(part for field in fields for part in ("-e", field))],
                            check=True, capture_output=True, encoding="utf-8", timeout=120).stdout
    epochs = defaultdict(dict)
    for line in output.splitlines():
        at, interface, mac, cb, appid, utc, st, sq, tal = line.split("\t")
        if (mac != args.source_mac.lower() or (args.interface_id is not None and interface != args.interface_id)
                or (args.gocb_ref is not None and cb != args.gocb_ref)
                or (args.appid is not None and int(appid, 0) != args.appid)):
            continue
        stage, index = epochs[(interface, cb, appid, utc, st)], int(sq)
        stage[index] = (int(Decimal(at) * 10**9), int(tal)) if index not in stage else None
    streams = {key[:3] for key in epochs}
    if len(streams) > 1:
        raise ValueError("Use --gocb-ref, --appid or --interface-id to select exactly one publisher stream.")
    specified = [int(item) for item in args.intervals_ms.split(",")]
    if not specified or any(value <= 0 for value in specified):
        raise ValueError("The expected intervals must be positive milliseconds.")
    per_stage = [[] for _ in specified]
    missing, violations, complete_epochs = 0, 0, 0
    for frames in epochs.values():
        complete_epochs += all(frames.get(i) for i in range(len(specified) + 1))
        for i, expected in enumerate(specified):
            first, second = frames.get(i), frames.get(i + 1)
            if not first or not second:
                missing += 1
                continue
            interval = second[0] - first[0]
            deviation = interval - expected * 1_000_000
            if interval < 0 or interval >= first[1] * 1_000_000 or abs(deviation) > args.tolerance_us * 1000:
                violations += 1
            per_stage[i].append(interval)
    return {"streams": sorted(streams), "epochs": len(epochs), "complete_epochs": complete_epochs,
            "unobserved_or_ambiguous_steps": missing, "violations": violations,
            "stages": [{"step": f"T{i} -> T{i + 1}", "expected_ms": expected,
                        "observed": summary(per_stage[i])} for i, expected in enumerate(specified)]}, (
                violations > 0 or not complete_epochs)


def capture(args):
    if sys.platform != "linux":
        raise ValueError("Live capture requires Linux.")
    details = json.loads(subprocess.check_output(["ip", "-j", "-d", "link", "show", "dev", args.interface]))
    link = details[0].get("linkinfo", {}) if len(details) == 1 else {}
    if (link.get("info_kind") not in {"veth", "tun", "openvswitch"}
            or (link["info_kind"] == "tun" and link.get("info_data", {}).get("type") != "tap")):
        raise ValueError("Select a lab veth, TAP or OVS virtual interface.")
    command = [args.tcpdump, "-i", args.interface, "-Q", args.direction, "-j", "host",
               "--time-stamp-precision=nano", "-p", "-n", "-s", "0", "-U", "-c", str(args.packets),
               "-w", "-", RAW_GOOSE]
    workers = None
    with args.output.open("xb") as target:
        try:
            if args.cpu_workers:
                workers = subprocess.Popen(["stress-ng", "--cpu", str(args.cpu_workers), "--timeout",
                                            f"{args.seconds}s", "--quiet"], stdout=subprocess.DEVNULL)
            with subprocess.Popen(command, stdout=target, stderr=subprocess.PIPE, start_new_session=True) as wire:
                try:
                    _, counters = wire.communicate(timeout=args.seconds)
                except subprocess.TimeoutExpired:
                    wire.send_signal(signal.SIGINT)
                    try:
                        _, counters = wire.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        wire.kill()
                        wire.communicate()
                        raise ValueError("Capture failed to stop cleanly.") from None
        finally:
            if workers and workers.poll() is None:
                workers.terminate()
                try:
                    workers.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    workers.kill()
                    workers.wait()
    text = counters.decode("utf-8", "replace")
    dropped = re.search(r"(\d+) packets? dropped by kernel", text)
    count = re.search(r"(\d+) packets? captured", text)
    return {"capture": str(args.output), "timestamp": "libpcap host, nanosecond representation",
            "interface": args.interface, "direction": args.direction, "cpu_workers": args.cpu_workers,
            "load": args.load_label, "tcpdump_counters": text}, (
                wire.returncode != 0 or not dropped or int(dropped[1]) != 0 or not count or int(count[1]) == 0
                or (workers is not None and workers.returncode not in (0, -signal.SIGTERM)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    static = commands.add_parser("static", help="Find suspicious operations on known C call paths")
    static.add_argument("--root", type=Path, default=ROOT)
    static.set_defaults(run=static_audit)
    metrics = commands.add_parser("latency", help="Compute one-way latency from paired PCAPNG TAP observations")
    metrics.add_argument("capture", type=Path)
    metrics.add_argument("--root", type=Path, default=ROOT, help="GOOSE Lab checkout with tools/analyze_goose_capture.py")
    for end in ("--tx", "--rx", "--source-mac"):
        metrics.add_argument(end, required=True)
    metrics.add_argument("--same-linux-clock", action="store_true")
    metrics.add_argument("--deadline-ms", type=int, default=100)
    metrics.add_argument("--min-on-time-fraction", type=float, help="Optional predeclared delivery threshold from 0 to 1")
    metrics.add_argument("--rx-before", type=Path)
    metrics.add_argument("--rx-after", type=Path)
    metrics.add_argument("--load-label", default="unspecified")
    metrics.set_defaults(run=latency)
    curve = commands.add_parser("intervals", help="Check retransmission intervals from a TX capture")
    curve.add_argument("capture", type=Path)
    curve.add_argument("--source-mac", required=True)
    curve.add_argument("--tshark", default="tshark")
    curve.add_argument("--interface-id")
    curve.add_argument("--gocb-ref", help="Exact GoCBRef when the publisher has several streams")
    curve.add_argument("--appid", type=lambda value: int(value, 0))
    curve.add_argument("--intervals-ms", required=True, help="Comma-separated gaps T0->T1,T1->T2,...")
    curve.add_argument("--tolerance-us", required=True, type=int)
    curve.set_defaults(run=intervals)
    live = commands.add_parser("capture", help="Bounded host-timestamped tcpdump on a virtual interface")
    live.add_argument("--interface", required=True)
    live.add_argument("--direction", choices=("in", "out"), required=True)
    live.add_argument("--output", required=True, type=Path)
    live.add_argument("--tcpdump", default="tcpdump")
    live.add_argument("--seconds", type=int, choices=range(1, 61), metavar="SECONDS", default=10)
    live.add_argument("--packets", type=int, choices=range(1, 100_001), metavar="N", default=25_000)
    live.add_argument("--cpu-workers", type=int, choices=range(0, 5), default=0)
    live.add_argument("--load-label", default="external load not specified")
    live.set_defaults(run=capture)
    args = parser.parse_args()
    if hasattr(args, "source_mac") and not re.fullmatch(r"(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}", args.source_mac):
        parser.error("expected an Ethernet source MAC")
    if getattr(args, "tx", "tx") == getattr(args, "rx", "rx") or getattr(args, "tolerance_us", 0) < 0:
        parser.error("use different TAPs and nonnegative tolerance")
    fraction = getattr(args, "min_on_time_fraction", None)
    if getattr(args, "deadline_ms", 1) <= 0 or (fraction is not None and not 0 <= fraction <= 1):
        parser.error("deadline and on-time threshold are out of range")
    try:
        result, failed = args.run(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
