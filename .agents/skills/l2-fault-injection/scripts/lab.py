#!/usr/bin/env python3
"""Exercise bounded link impairments in a disposable, isolated veth pair."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from uuid import uuid4


PROFILES = {
    "baseline": (),
    "isolated-loss": ("loss", "state", "5%", "100%", "0%", "0%", "0%"),
    "burst-loss": ("loss", "gemodel", "2%", "50%", "100%", "0%"),
    "duplicate": ("duplicate", "3%"),
    "reorder": ("delay", "20ms", "reorder", "25%", "50%"),
    "jitter": ("delay", "10ms", "2ms"),
    "burst": ("rate", "128kbit", "limit", "4"),
}


def cmd(*args, timeout=10):
    return subprocess.run(args, check=True, capture_output=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def link_stats(namespace, interface):
    info, = json.loads(cmd("ip", "-n", namespace, "-j", "-s", "link", "show", "dev", interface).stdout)
    stats = info.get("stats64") or info["stats"]
    return {direction: {metric: stats[direction][metric] for metric in ("packets", "dropped", "errors")}
            for direction in ("rx", "tx")}


def scenario(args):
    if sys.platform != "linux":
        raise ValueError("Isolated veth execution requires Linux.")
    nonce = uuid4().hex[:10]
    tx_ns, rx_ns = f"goosetx-{nonce}", f"gooserx-{nonce}"
    namespaces = []
    settings = PROFILES[args.profile]
    def interruption(signum, frame):
        raise KeyboardInterrupt()

    previous_signals = {number: signal.signal(number, interruption) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        for namespace in (tx_ns, rx_ns):
            cmd("ip", "netns", "add", namespace)
            namespaces.append(namespace)
        cmd("ip", "link", "add", "goose-tx", "netns", tx_ns, "type", "veth",
            "peer", "name", "goose-rx", "netns", rx_ns)
        for namespace, interface, address in ((tx_ns, "goose-tx", "198.18.0.1/30"),
                                               (rx_ns, "goose-rx", "198.18.0.2/30")):
            cmd("ip", "-n", namespace, "addr", "add", address, "dev", interface)
            cmd("ip", "-n", namespace, "link", "set", "dev", interface, "up")
        if settings:
            seed = ("seed", str(args.seed)) if args.profile != "burst" else ()
            cmd("ip", "netns", "exec", tx_ns, "tc", "qdisc", "replace", "dev", "goose-tx",
                "root", "netem", *settings, *seed)
        def counters():
            return {"tx_end": link_stats(tx_ns, "goose-tx"), "rx_end": link_stats(rx_ns, "goose-rx")}

        before = counters()
        result = {"profile": args.profile, "seed": args.seed if settings and args.profile != "burst" else None,
                  "netem": list(settings), "namespaces": {"tx": tx_ns, "rx": rx_ns},
                  "interfaces": {"tx": "goose-tx", "rx": "goose-rx"}}
        if args.observe_seconds:
            print(json.dumps(result), file=sys.stderr, flush=True)
            time.sleep(args.observe_seconds)
        # Finite benign probe. The optional observation window can be used with
        # the existing lab publishers inside these namespaces.
        preload = ["-l", str(min(args.probes, 24))] if args.profile == "burst" else []
        probe = subprocess.run(["ip", "netns", "exec", tx_ns, "ping", "-n", "-q", "-c", str(args.probes),
                                "-i", "0.05", *preload, "-w", str(4 + args.probes // 10), "198.18.0.2"],
                               capture_output=True, encoding="utf-8", timeout=28)
        after = counters()
        qdisc = json.loads(cmd("ip", "netns", "exec", tx_ns, "tc", "-j", "-s", "qdisc",
                                "show", "dev", "goose-tx").stdout)
        result.update(probe=probe.stdout, probe_returncode=probe.returncode, qdisc=qdisc,
                      interface_delta={endpoint: {direction: {
                          key: after[endpoint][direction][key] - before[endpoint][direction][key]
                          for key in before[endpoint][direction]}
                          for direction in ("tx", "rx")} for endpoint in before})
        if probe.returncode not in (0, 1):
            raise ValueError(probe.stderr.strip() or "The isolated ICMP probe failed to run.")
        if args.profile == "burst":
            result["burst_queue_drops"] = sum(row.get("drops", 0) for row in qdisc if row.get("kind") == "netem")
        return result, ((args.profile == "baseline" and probe.returncode != 0)
                        or (args.profile == "burst" and not result["burst_queue_drops"]))
    finally:
        for number in previous_signals:
            signal.signal(number, signal.SIG_IGN)
        try:
            errors = []
            for namespace in reversed(namespaces):
                try:
                    if cmd("ip", "netns", "pids", namespace).stdout.strip():
                        errors.append(f"{namespace} still has running processes")
                        continue
                    cmd("ip", "netns", "delete", namespace)
                except (OSError, subprocess.SubprocessError) as exc:
                    errors.append(f"{namespace}: {exc}")
            if errors:
                raise ValueError("Cleanup failed for owned namespaces: " + ", ".join(errors))
        finally:
            for number, old in previous_signals.items():
                signal.signal(number, old)


def review(args):
    counts = Counter()
    if args.capture:
        scope = "(goose || eth.type == 0x88b8 || vlan.etype == 0x88b8)"
        cases = {"malformed": "_ws.malformed", "capture-truncated": "frame.cap_len < frame.len",
                 "simulation": "goose.simulation == 1 || goose.reserve1.s_bit == 1", "ndscom": "goose.ndsCom == 1"}
        if args.conf_rev is not None:
            cases["conf-rev"] = f"goose.confRev != {args.conf_rev}"
        if args.entries is not None:
            cases["dataset-count"] = f"goose.numDatSetEntries != {args.entries}"
        if args.appid is not None:
            scope = f"({scope}) && goose.appid == {args.appid}"
        for name, flt in cases.items():
            output = cmd(args.tshark, "-n", "-r", str(args.capture), "-Y", f"{scope} && ({flt})",
                         "-T", "fields", "-e", "frame.number", timeout=120).stdout
            counts[name] = len(output.split())
    if args.log:
        pattern = re.compile(r"^event=SUBSCRIPTION_EXPIRED\s")
        counts["tal-expired"] = sum(bool(pattern.search(line)) for line in args.log.read_text(
            encoding="utf-8", errors="replace").splitlines()
            if args.stream is None or f"stream={args.stream}" in line.split())
    failed = [case for case in args.require_case if not counts[case]]
    return {"observations": dict(counts), "missing_requested_evidence": failed,
            "scope": "read-only capture and subscriber log review"}, bool(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    plan = commands.add_parser("plan", help="List available impairment scenarios without changes")
    plan.set_defaults(run=lambda _: ({"profiles": PROFILES}, False))
    run = commands.add_parser("run", help="Create, exercise and remove a private veth pair")
    run.add_argument("--profile", choices=PROFILES, default="baseline")
    run.add_argument("--seed", type=int, default=741)
    run.add_argument("--probes", type=int, choices=range(1, 201), metavar="N", default=40)
    run.add_argument("--observe-seconds", type=int, choices=range(0, 61), metavar="SECONDS", default=0)
    run.set_defaults(run=scenario)
    inspect = commands.add_parser("review", help="Check negative observations in an existing capture or log")
    inspect.add_argument("--capture", type=Path)
    inspect.add_argument("--log", type=Path)
    inspect.add_argument("--stream")
    inspect.add_argument("--tshark", default="tshark")
    inspect.add_argument("--appid", type=lambda value: int(value, 0))
    inspect.add_argument("--conf-rev", type=int)
    inspect.add_argument("--entries", type=int)
    inspect.add_argument("--require-case", action="append", default=[], choices=(
        "malformed", "capture-truncated", "simulation", "ndscom", "conf-rev", "dataset-count", "tal-expired"))
    inspect.set_defaults(run=review)
    args = parser.parse_args()
    if args.run is review and not (args.capture or args.log):
        parser.error("supply a saved capture or subscriber log")
    if args.run is scenario and not 0 <= args.seed <= (1 << 32) - 1:
        parser.error("seed must be an unsigned 32-bit integer")
    try:
        result, failed = args.run(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(getattr(exc, "stderr", None) or str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
