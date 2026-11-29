#!/usr/bin/env python3
"""Read Linux GOOSE capture and scheduling prerequisites for a running process."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


CAPABILITIES = {"CAP_NET_ADMIN": 12, "CAP_NET_RAW": 13, "CAP_SYS_NICE": 23}
FEATURES = ("rx-vlan-offload", "tx-vlan-offload", "rx-vlan-stag-hw-parse",
            "tx-vlan-stag-hw-insert", "rx-vlan-filter", "generic-receive-offload",
            "large-receive-offload", "generic-segmentation-offload")


def command(*args):
    try:
        result = subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", timeout=8)
        return (result.stdout, None) if not result.returncode else (None, result.stderr.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)


def preflight(args):
    import resource

    proc = Path("/proc") / str(args.pid)
    if os.readlink(proc / "ns/net") != os.readlink("/proc/self/ns/net"):
        raise ValueError("Enter the target Linux network namespace before reading its interface.")
    fields = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines() if ":" in line)
    effective = int(fields["CapEff"].strip(), 16)
    caps = {name: bool(effective & (1 << bit)) for name, bit in CAPABILITIES.items()}
    cpus = sorted(os.sched_getaffinity(args.pid))
    scheduler = os.sched_getscheduler(args.pid)
    priority = os.sched_getparam(args.pid).sched_priority
    try:
        rtprio, _ = resource.prlimit(args.pid, resource.RLIMIT_RTPRIO)
    except OSError:
        rtprio = None
    fifo = scheduler & ~getattr(os, "SCHED_RESET_ON_FORK", 0) == os.SCHED_FIFO and priority >= args.rtprio
    can_request_fifo = caps["CAP_SYS_NICE"] or rtprio == resource.RLIM_INFINITY or (
        rtprio is not None and rtprio >= args.rtprio)
    sysctl = {}
    for key in ("rmem_max", "rmem_default"):
        path = Path("/proc/sys/net/core", key)
        sysctl[key] = int(path.read_text()) if path.is_file() else None
    wall_before_ns = time.time_ns()
    raw, problem = command("ip", "-j", "-s", "-d", "link", "show", "dev", args.interface)
    wall_after_ns = time.time_ns()
    mono_after_ns = time.monotonic_ns()
    if problem is not None:
        raise ValueError(problem or "ip did not return interface information.")
    rows = json.loads(raw)
    if len(rows) != 1:
        raise ValueError("Expected one interface.")
    item = rows[0]
    raw_features, error = command("ethtool", "-k", args.interface)
    settings = dict(re.findall(r"^\s*([a-z0-9_-]+):\s+(on|off)\b", raw_features or "", re.M))
    flags = item.get("flags", [])
    stats = (item.get("stats64") or item.get("stats") or {}).get("rx", {})
    interface = {"name": item["ifname"], "kind": item.get("linkinfo", {}).get("info_kind"),
                 "ifindex": item["ifindex"], "netns": os.readlink(proc / "ns/net"),
                 "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                 "monotonic_ns": mono_after_ns, "wall_before_ns": wall_before_ns, "wall_after_ns": wall_after_ns,
                 "rx_dropped": stats.get("dropped"),
                 "rx_errors": stats.get("errors"), "mtu": item["mtu"], "user_flags": flags,
                 "promiscuity": item.get("promiscuity"), "multicast_member_filter": "MULTICAST" in flags,
                 "offload": {feature: settings.get(feature) for feature in FEATURES}, "ethtool_error": error}
    checks = {"cap_net_raw": caps["CAP_NET_RAW"], "interface_up": "UP" in flags,
              "rx_dropped_readable": interface["rx_dropped"] is not None}
    if args.net_admin:
        checks["cap_net_admin"] = caps["CAP_NET_ADMIN"]
    if args.multicast:
        checks["multicast_flag"] = "MULTICAST" in flags
    if args.promiscuous:
        checks["promiscuous"] = bool(item.get("promiscuity") or "PROMISC" in flags)
    if args.vlan_no_offload:
        checks["c_tag_rx_and_tx_offload_disabled"] = all(settings.get(feature) == "off" for feature in FEATURES[:2])
        checks["s_tag_offload_not_enabled"] = all(settings.get(feature) != "on" for feature in FEATURES[2:4])
    if args.rmem_min is not None:
        checks["rmem_max"] = sysctl["rmem_max"] is not None and sysctl["rmem_max"] >= args.rmem_min
    if args.require_fifo:
        checks["fifo_active"] = fifo
    if args.cpu is not None:
        checks["cpu_pinned"] = cpus == [args.cpu]
    timestamp_path = Path("/sys/devices/system/clocksource/clocksource0/current_clocksource")
    result = {"pid": args.pid, "capabilities": caps, "checks": checks, "interface": interface, "buffers": sysctl,
              "clocksource": timestamp_path.read_text().strip() if timestamp_path.is_file() else None,
              "cpu_affinity": cpus, "scheduler": scheduler, "priority": priority, "rtprio_soft": rtprio,
              "fifo_active_at_requested_priority": fifo, "fifo_eligible_by_cap_or_rlimit": can_request_fifo,
              "ready": all(checks.values())}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--pid", type=int, default=os.getpid(), help="Runtime PID in this network namespace")
    parser.add_argument("--net-admin", action="store_true", help="Require CAP_NET_ADMIN for planned lab setup")
    parser.add_argument("--multicast", action="store_true", help="Require the MULTICAST flag")
    parser.add_argument("--promiscuous", action="store_true", help="Require active promiscuous reception")
    parser.add_argument("--vlan-no-offload", action="store_true", help="Require disabled VLAN insertion/stripping")
    parser.add_argument("--rmem-min", type=int, help="Required net.core.rmem_max in bytes, from the test plan")
    parser.add_argument("--require-fifo", action="store_true", help="Require observed SCHED_FIFO")
    parser.add_argument("--rtprio", type=int, choices=range(1, 100), metavar="N", default=10)
    parser.add_argument("--cpu", type=int, help="Require target affinity to be restricted to this CPU")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.exit(2, "This preflight requires Linux. The CLI help is platform-independent.\n")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", args.interface) or args.interface in {".", ".."} or args.pid <= 0:
        parser.error("provide a Linux interface name and a positive PID")
    if (args.rmem_min is not None and args.rmem_min <= 0) or (args.cpu is not None and args.cpu < 0):
        parser.error("rmem and CPU requirements must be valid")
    try:
        result = preflight(args)
    except (OSError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(not result["ready"])


if __name__ == "__main__":
    sys.exit(main())
