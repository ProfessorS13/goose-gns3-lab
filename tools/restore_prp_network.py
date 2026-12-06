"""Recreate only the Linux TAPs of the registered Dev PRP project before GNS3 starts."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import pwd
import struct
import subprocess
import time
from uuid import UUID

from goose_prp_gns3 import GUEST_PROJECTS, NAME, OWNER, confirm_dev, ovs, run
from goose_prp_topology import TEMPLATE, gns3_plan, load_json


PROFILES = Path("/opt/gns3-lab-panel/configs/redundancy-web.json")
SYS_NET = Path("/sys/class/net")
IFF_TAP = 0x0002
IFF_PERSIST = 0x0800
IFF_NO_PI = 0x1000
IFF_TUN_EXCL = 0x8000
TUNSETIFF = 0x400454CA
TUNSETPERSIST = 0x400454CB
TUNSETOWNER = 0x400454CC


def saved_networks():
    if PROFILES.resolve(strict=True) != PROFILES or PROFILES.stat().st_uid or PROFILES.stat().st_mode & 0o022:
        raise ValueError(f"Untrusted PRP profile registry: {PROFILES}")
    identifier = json.loads(PROFILES.read_text())["prp"]
    if str(UUID(identifier)) != identifier:
        raise ValueError("Noncanonical PRP UUID in the profile registry.")
    path = GUEST_PROJECTS / identifier / "goose-prp-deployment.json"
    if path.resolve(strict=True) != path:
        raise ValueError("Unexpected PRP deployment receipt path.")
    receipt = json.loads(path.read_text())
    # The GNS3 user owns this receipt. Host operations use only names recomputed from
    # the installed template and the root-owned profile registry.
    networks = gns3_plan(load_json(TEMPLATE), NAME, "local", "local")["networks"]
    if (receipt.get("project_id") != identifier or receipt.get("name") != NAME
            or receipt.get("stage") not in {"created", "running"} or receipt.get("networks") != networks):
        raise ValueError("The PRP receipt does not match the installed topology and registered UUID.")
    return identifier, networks


def ovs_owner(table, name):
    return ovs("--if-exists", "get", table, name, f"external_ids:{OWNER}").strip('"')


def persistent_tap(tap, identifier, uid):
    link = SYS_NET / tap
    if not link.exists():
        return False
    if ((link / "ifalias").read_text().strip() != identifier or not (link / "tun_flags").is_file()
            or (int((link / "tun_flags").read_text(), 0) & (IFF_PERSIST | 3)) != (IFF_PERSIST | IFF_TAP)
            or int((link / "owner").read_text()) != uid):
        raise ValueError(f"{tap}: existing Linux interface is not the owned persistent PRP TAP.")
    return True


def create_tap(tap, identifier, uid):
    # Keep the new interface ephemeral until both alias and owner are set. Closing
    # the descriptor on an interruption rolls it back. EXCL rejects a racing device.
    with open("/dev/net/tun", "r+b", buffering=0) as tun:
        fcntl.ioctl(tun, TUNSETIFF, struct.pack("16sH", tap.encode("ascii"), IFF_TAP | IFF_NO_PI | IFF_TUN_EXCL))
        fcntl.ioctl(tun, TUNSETOWNER, uid)
        run("ip", "link", "set", "dev", tap, "alias", identifier)
        fcntl.ioctl(tun, TUNSETPERSIST, 1)


def attached(tap):
    port = ovs("get", "Interface", tap, "ofport")
    return port.isdecimal() and int(port) > 0 and bool(int((SYS_NET / tap / "flags").read_text(), 0) & 1)


def inspect(identifier, networks, uid):
    missing, unmarked = [], []
    for lane in networks.values():
        bridge = lane["bridge"]
        taps = set(lane["ports"].values())
        if ovs_owner("Bridge", bridge) != identifier or set(ovs("list-ports", bridge).splitlines()) != taps:
            raise ValueError(f"{bridge}: saved OVS owner or port set differs from the PRP receipt.")
        for tap in sorted(taps):
            interface = ovs("get", "Interface", tap, "_uuid")
            if (ovs("get", "Port", tap, "interfaces").strip("[] ") != interface
                    or ovs("get", "Interface", tap, "type").strip('"') not in {"", "system"}
                    or ovs("iface-to-br", tap) != bridge):
                raise ValueError(f"{tap}: unexpected OVS interface identity or type on {bridge}.")
            for table in ("Interface", "Port"):
                owner = ovs_owner(table, tap)
                if owner and owner != identifier:
                    raise ValueError(f"{table} {tap}: conflicting PRP owner.")
                if not owner:
                    unmarked.append((table, tap))
            if not persistent_tap(tap, identifier, uid):
                missing.append(tap)
    return missing, unmarked


def restore(check_only, mark_existing=False):
    identifier, networks = saved_networks()
    uid = pwd.getpwnam("gns3").pw_uid
    missing, unmarked = inspect(identifier, networks, uid)
    if check_only:
        return {"project_id": identifier, "missing_taps": missing, "missing_ovs_markers": unmarked}
    if mark_existing and missing:
        raise ValueError(f"Cannot mark an incomplete running topology: {missing}")
    # Migrate legacy OVSDB rows only after verifying ownership of BOTH complete bridges.
    # This never claims a pre-existing, unmarked Linux interface.
    if unmarked:
        commands = []
        for table, tap in unmarked:
            commands.extend(("--", "set", table, tap, f"external_ids:{OWNER}={identifier}"))
        ovs(*commands)
    if not mark_existing:
        for tap in missing:
            create_tap(tap, identifier, uid)
        for lane in networks.values():
            run("ip", "link", "set", "dev", lane["bridge"], "up")
            for tap in lane["ports"].values():
                if not persistent_tap(tap, identifier, uid):
                    raise ValueError(f"{tap}: created PRP TAP vanished.")
                run("ip", "link", "set", "dev", tap, "up")
        # ovs-vswitchd may still be discovering a TAP recreated after OVSDB was loaded.
        deadline = time.monotonic() + 10
        while True:
            pending = [tap for lane in networks.values() for tap in lane["ports"].values() if not attached(tap)]
            if not pending:
                break
            if time.monotonic() >= deadline:
                raise ValueError(f"OVS did not attach the restored TAPs: {pending}")
            time.sleep(0.25)
    remaining = inspect(identifier, networks, uid)
    if remaining != ([], []):
        raise ValueError(f"PRP network readback is incomplete: {remaining}")
    return {"project_id": identifier, "created_taps": missing, "verified_taps": sum(len(l["ports"]) for l in networks.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="inspect and report without modifying OVS or Linux")
    mode.add_argument("--mark-existing", action="store_true", help="migrate ownership metadata for a complete live topology")
    args = parser.parse_args()
    try:
        confirm_dev()
        if os.geteuid() and not args.check:
            raise ValueError("PRP network restoration requires root on GOOSE Dev.")
        print(json.dumps(restore(args.check, args.mark_existing)))
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP network: {error}\n")


if __name__ == "__main__":
    main()
