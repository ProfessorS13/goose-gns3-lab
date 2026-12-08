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
# accommodates one full grant at the source rate supplied by background_node.
BURST_BYTES = 65_536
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


def configured_profile(row, desired):
    options = row.get("options", {})
    if options.get("limit") == LIMIT and not options.keys() - {"rate", "limit", "burst", "burst_raw", "lat"}:
        for rate, burst in (desired, *OLD_PROFILES):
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


def control(action, project, node, container, mac, tbf_rate_mbps):
    desired = (int(tbf_rate_mbps) * 1_000_000, BURST_BYTES)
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
                    set_tbf("add", desired)
                    added = True
                    row = read_root()
                    if not owned(row, owner) or configured_profile(row, desired) != desired:
                        raise ValueError("New source TBF did not verify")
                except BaseException:
                    row = read_root()
                    if added and owned(row, owner):
                        tc("qdisc", "del", "dev", "eth0", "root", "handle", HANDLE)
                    if not added or default(read_root()):
                        MARKER.unlink(missing_ok=True)
                    raise
        elif owned(row, owner):
            previous = configured_profile(row, desired)
            if action == "ensure" and previous != desired:
                if row.get("qlen") or row.get("backlog"):
                    raise ValueError("Wait for the old source TBF to drain before changing its profile")
                set_tbf("change", desired)
                try:
                    row = read_root()
                    if not owned(row, owner) or configured_profile(row, desired) != desired:
                        raise ValueError("Updated source TBF did not verify")
                except BaseException:
                    current = read_root()
                    if owned(current, owner) and not current.get("qlen") and not current.get("backlog"):
                        set_tbf("change", previous)
                        if configured_profile(read_root(), desired) != previous:
                            raise ValueError("Rollback to the previous source TBF did not verify")
                    raise
            if action == "restore":
                deadline = time.monotonic() + 2
                while (row.get("qlen") or row.get("backlog")) and time.monotonic() < deadline:
                    time.sleep(.025)
                    row = read_root()
                    if not owned(row, owner):
                        raise ValueError("Source qdisc changed while draining")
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
        applied = configured_profile(row, desired) if owned(row, owner) else None
        installed = applied == desired
        if action == "ensure" and not installed:
            raise ValueError("Source qdisc ownership verification failed")
        return {"owner": owner, "installed": installed, "qdisc": row,
                "configured_burst_bytes": applied[1] if applied else None,
                "migration_required": applied is not None and not installed,
                "desired": {"rate_bps": desired[0], "burst_bytes": desired[1], "limit_bytes": LIMIT},
                "clock_monotonic_resolution_s": time.clock_getres(time.CLOCK_MONOTONIC),
                "psched": Path("/proc/net/psched").read_text().strip()}


if __name__ == "__main__":
    try:
        print(json.dumps(control(*sys.argv[1:])))
    except subprocess.CalledProcessError as error:
        # docker exec captures stderr directly. Relay any captured inner tc/ip stdout too.
        if error.stdout:
            sys.stdout.write(error.stdout)
        raise
