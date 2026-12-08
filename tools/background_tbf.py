"""Run inside the dedicated single-interface bg-01 container via background_node.py."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time


MARKER = Path("/run/goose-bg-eth0-tbf.json")
HANDLE = "b603:"
# One maximum 32-frame scheduling grant is 48,576 B. The 64 KiB bucket
# accommodates one full grant and refills in 3.884 ms at 135 Mbit/s.
PROFILE = (135_000_000, 65_536)  # rate in bit/s, burst in bytes
OLD_PROFILES = ((98_000_000, 32_768), (98_000_000, 8_192))
LIMIT = 4_194_304


def tc(*args):
    return subprocess.check_output(["tc", *args], text=True, timeout=5)


def read_root():
    rows = json.loads(tc("-j", "-s", "-r", "qdisc", "show", "dev", "eth0"))
    roots = [r for r in rows if r.get("root")]
    if len(roots) != 1 or len(rows) != 1:
        raise ValueError(f"Unexpected eth0 qdisc hierarchy: {rows}")
    return roots[0]


def default(row):
    if row["handle"] != "0:":
        return False
    if row["kind"] == "noqueue":
        return True
    # GNS3 2.2 creates a non-persistent TAP inside this image. Its implicit guest
    # default is fq_codel, with an unallocated handle and these kernel defaults.
    return row["kind"] == "fq_codel" and row["options"] == {
        "limit": 10240, "flows": 1024, "quantum": 1514, "target": 4999, "interval": 99999,
        "memory_limit": 33554432, "ecn": True, "drop_batch": 64,
    }


def original(row):
    return {k: row[k] for k in ("kind","handle","options")}


def owned(row, owner):
    return (MARKER.is_file() and json.loads(MARKER.read_bytes()).get("owner") == owner
            and row["kind"] == "tbf" and row["handle"] == HANDLE)


def configured_profile(row):
    options = row.get("options", {})
    if options.get("limit") == LIMIT and not options.keys() - {"rate", "limit", "burst", "burst_raw", "lat"}:
        for rate, burst in (PROFILE, *OLD_PROFILES):
            # tc JSON reports bytes/s and reconstructs burst through integer psched time.
            rounding_bytes = (rate + 7_999_999) // 8_000_000  # one microsecond, rounded up
            if options.get("rate") == rate // 8 and abs(options.get("burst", 0) - burst) <= rounding_bytes:
                return rate, burst
    raise ValueError(f"Unrecognized source TBF options: {options}")


def set_tbf(action, profile):
    rate, burst = profile
    tc("qdisc", action, "dev", "eth0", "root", "handle", HANDLE, "tbf",
       "rate", f"{rate}bit", "burst", str(burst), "limit", str(LIMIT))


def ready_link(action, expected_mac):
    # During a GNS3 group restart, Linux creates the TAP before uBridge assigns
    # its configured MAC. Read from rtnetlink in the container's current netns.
    deadline = time.monotonic() + (5 if action == "ensure" else 0)
    while True:
        rows = json.loads(subprocess.check_output(["ip","-j","-d","link","show"],text=True,timeout=3))
        nic = next((r for r in rows if r["ifname"]=="eth0"), {})
        data = nic.get("linkinfo",{}).get("info_data",{})
        if (nic.get("address")==expected_mac and data.get("type")=="tap"
                and data.get("persist") is False and "UP" in nic["flags"]):
            return nic
        if time.monotonic() >= deadline:
            raise ValueError(f"GNS3 eth0 MAC/link not ready: expected {expected_mac}, observed {nic}")
        time.sleep(.1)


def control(action, project, node, container, mac):
    if action not in {"ensure", "status", "restore"}:
        raise ValueError("Unexpected source control action")
    nic = ready_link(action, mac)
    owner = {"project": project, "node": node, "container": container, "mac": mac,
             "netns_inode": os.stat("/proc/self/ns/net").st_ino,
             "ifindex": nic["ifindex"], "iflink": nic.get("link_index",nic["ifindex"])}
    with Path("/run/goose-bg-eth0-tbf.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        row = read_root()
        if default(row):
            if action == "ensure":
                if row.get("qlen") or row.get("backlog"):
                    raise ValueError("The source qdisc still contains traffic")
                tmp = MARKER.with_suffix(".tmp")
                tmp.write_text(json.dumps({"owner":owner,"original":original(row)}))
                os.replace(tmp, MARKER)
                added = False
                try:
                    set_tbf("add", PROFILE)
                    added = True
                    row = read_root()
                    if not owned(row, owner) or configured_profile(row) != PROFILE:
                        raise ValueError("New source TBF did not verify")
                except BaseException:
                    row = read_root()
                    if added and owned(row, owner):
                        tc("qdisc", "del", "dev", "eth0", "root", "handle", HANDLE)
                    if not added or default(read_root()):
                        MARKER.unlink(missing_ok=True)
                    raise
        elif owned(row, owner):
            previous = configured_profile(row)
            if action == "ensure" and previous != PROFILE:
                if row.get("qlen") or row.get("backlog"):
                    raise ValueError("Wait for the old source TBF to drain before changing its profile")
                set_tbf("change", PROFILE)
                try:
                    row = read_root()
                    if not owned(row, owner) or configured_profile(row) != PROFILE:
                        raise ValueError("Updated source TBF did not verify")
                except BaseException:
                    current = read_root()
                    if owned(current, owner) and not current.get("qlen") and not current.get("backlog"):
                        set_tbf("change", previous)
                        if configured_profile(read_root()) != previous:
                            raise ValueError("Rollback to the previous source TBF did not verify")
                    raise
            if action == "restore":
                if row.get("qlen") or row.get("backlog"):
                    raise ValueError("The source shaper has not drained")
                baseline = json.loads(MARKER.read_bytes())["original"]
                tc("qdisc", "del", "dev", "eth0", "root", "handle", HANDLE)
                row = read_root()
                if not default(row) or original(row) != baseline:
                    raise ValueError("Kernel default qdisc was not restored")
                MARKER.unlink()
        else:
            raise ValueError("Source eth0 has an unowned qdisc")
        applied = configured_profile(row) if owned(row, owner) else None
        installed = applied == PROFILE
        if action == "ensure" and not installed:
            raise ValueError("Source qdisc ownership verification failed")
        return {"owner": owner, "installed": installed, "qdisc": row,
                "configured_burst_bytes": applied[1] if applied else None,
                "migration_required": applied is not None and not installed,
                "desired": {"rate_bps": PROFILE[0], "burst_bytes": PROFILE[1], "limit_bytes": LIMIT},
                "clock_monotonic_resolution_s": time.clock_getres(time.CLOCK_MONOTONIC),
                "psched": Path("/proc/net/psched").read_text().strip()}


if __name__ == "__main__":
    print(json.dumps(control(*sys.argv[1:])))
