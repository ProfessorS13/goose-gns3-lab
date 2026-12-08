"""Manage the audited GNS3 cascade's kernel transit pair.

Run on GNS3 VM GOOSE Dev as the panel user (passwordless sudo for the lab tools).
convert permanently retires the legacy hub's two isolated OVS ports. The OVSDB
metadata on both direct ports is the source of truth across a guest reboot.
"""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import time
from uuid import UUID, uuid5


PROJECT = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
VM = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")
# Existing TAP used by GNS3, its actual OVS egress, bridge.
ENDS = (("tap-s5e9197f502", "tap-nps-far", "br-s5e9197f58d"),
        ("tap-0cb5c3a12e2", "tap-nps-near", "br-g0cb5c3a12e"))
SYS = Path("/sys/class/net")
BACKUP = "goose-nps-disabled-tc"
OWNER = "goose-nps-transit"
CAPTURE = "isolated-direct-v1"
DIRECT = "goose-nps-direct"
LINK_ID = str(uuid5(UUID(PROJECT), "ovs-direct-transit"))


def alias(name):
    return f"{OWNER}:{PROJECT}:{name}"


def owned_pair():
    names = [name for _, name, _ in ENDS]
    if not any((SYS / name).exists() for name in names):
        return False
    if not all((SYS / name).exists() for name in names):
        raise ValueError("Only one kernel transit endpoint exists")
    for name, peer in (names, names[::-1]):
        iface = SYS / name
        if ((iface / "ifalias").read_text().strip() != alias(name)
                or (iface / "iflink").read_text() != (SYS / peer / "ifindex").read_text()):
            raise ValueError(f"{name}: interface owner or reciprocal peer differs")
    return True


def visual_ports(project):
    if (str(project) != PROJECT or not owned_pair()
            or not all((SYS / old).exists() for old, _, _ in ENDS) or direct_state()):
        return {}
    for _, name, _ in ENDS:
        if ((SYS / name / "master").resolve().name != "ovs-system"
                or (SYS / name / "operstate").read_text().strip() != "up"):
            return {}
    return {old: name for old, name, _ in ENDS}


def managed_veth(bridge, name):
    return any((name, bridge) == end[1:] for end in ENDS) and owned_pair()


def check_host():
    from lab_ovs import ovs
    from ovs_tc import execute
    identity = UUID(execute(["cat", "/sys/class/dmi/id/product_uuid"], privileged=True).strip())
    if VM not in (identity, UUID(bytes_le=identity.bytes)):
        raise ValueError("This operation is bound to the audited GNS3 VM")
    owner = ovs("get", "Bridge", ENDS[0][2], "external_ids:goose-project").strip().strip('"')
    if owner != PROJECT:
        raise ValueError("The far bridge belongs to a different project")


def direct_state():
    """Read durable configuration independently of the volatile Linux devices."""
    from lab_ovs import decode, members, optional, ovs, rows
    from ovs_tc import read_label

    raw = json.loads(ovs("--format=json", "--columns=_uuid,name,external_ids,interfaces,qos,other_config",
                         "list", "Port"))
    records = (dict(zip(raw["headings"], map(decode, values))) for values in raw["data"])
    ports = {row["name"]: row for row in records}
    existing = [ports[name] for _, name, _ in ENDS if name in ports]
    if not existing:
        if owned_pair() and not all(old in ports for old, _, _ in ENDS):
            raise ValueError("Kernel transit has no OVS port registration")
        return {}
    if len(existing) != 2 or any(p["external_ids"].get(OWNER) != PROJECT for p in existing):
        raise ValueError("Missing or foreign OVS transit port")
    marked = [DIRECT in p["external_ids"] for p in existing]
    if not any(marked):
        if not all(old in ports and BACKUP in ports[old]["external_ids"] for old, _, _ in ENDS):
            raise ValueError("Incomplete legacy transit configuration")
        return {}
    if not all(marked) or any(old in ports for old, _, _ in ENDS):
        raise ValueError("Incomplete direct transit conversion")
    bridges = {b["name"]: b for b in rows("Bridge", ("name", "ports", "external_ids"), [b for _, _, b in ENDS])}
    if bridges[ENDS[0][2]]["external_ids"].get("goose-project") != PROJECT:
        raise ValueError("The far bridge belongs to a different project")
    interfaces = rows("Interface", ("_uuid", "name", "external_ids", "ofport", "type"),
                      [i for p in existing for i in members(p["interfaces"])])
    by_id = {i["_uuid"]: i for i in interfaces}
    ends = {}
    for _, name, bridge in ENDS:
        port = ports[name]
        iface_id, = members(port["interfaces"])
        iface = by_id[iface_id]
        settings = json.loads(port["external_ids"][DIRECT])
        if (set(settings) != {"version", "mtu", "txqlen"} or settings["version"] != 1
                or type(settings["mtu"]) is not int or not 68 <= settings["mtu"] <= 65535
                or type(settings["txqlen"]) is not int or not 0 <= settings["txqlen"] <= 65535):
            raise ValueError(f"{name}: invalid persistent veth configuration")
        profile = read_label(port)
        if (not profile or port["_uuid"] not in members(bridges[bridge]["ports"]) or optional(port["qos"])
                or iface["type"] not in ("", "system") or iface["name"] != name
                or iface["external_ids"].get("goose-capture") != CAPTURE):
            raise ValueError(f"{name}: direct port identity, bridge or egress profile differs")
        ends[name] = dict(bridge=bridge, settings=settings, profile=profile, ofport=optional(iface["ofport"]))
    return ends


def verify_live(ends):
    if not owned_pair():
        raise ValueError("The configured kernel transit pair is absent")
    for name, end in ends.items():
        iface = SYS / name
        if (not end["ofport"] or end["ofport"] <= 0 or (iface / "master").resolve().name != "ovs-system"
                or (iface / "operstate").read_text().strip() != "up"
                or int((iface / "mtu").read_text()) != end["settings"]["mtu"]
                or int((iface / "tx_queue_len").read_text()) != end["settings"]["txqlen"]):
            raise ValueError(f"{name}: direct veth attachment, carrier, MTU or txqueuelen differs")


def direct_link(project):
    if str(project) != PROJECT:
        return None
    ends = direct_state()
    if not ends:
        return None
    verify_live(ends)
    return {"id": LINK_ID, "ends": [{"tap": name, "bridge": end["bridge"]} for name, end in ends.items()]}


def registry_ports(project, ports):
    retired = {old for old, _, _ in ENDS}
    if str(project) == PROJECT and retired.intersection(ports) and direct_state():
        return {name: entry for name, entry in ports.items() if name not in retired}
    return ports


def migration_state():
    from lab_ovs import members, optional, ovs, read_bridge, rows
    from lab_qos import flows, ofctl
    from ovs_tc import TAG, read_label

    ends = {}
    for old, name, bridge in ENDS:
        snap = read_bridge(bridge)
        if (ovs("get", "Bridge", bridge, "controller").strip() != "[]" or any(flows(bridge))
                or sum("actions=NORMAL" in line for line in ofctl("dump-flows", bridge).splitlines()) != 1):
            raise ValueError(f"{bridge}: expected the audited NORMAL forwarding policy")
        flags = SYS / old / "tun_flags"
        if old not in snap.ports or not flags.is_file() or int(flags.read_text(), 0) & 3 != 2:
            raise ValueError(f"{old}: original TAP missing from {bridge}")
        source, = rows("Port", ("_uuid", "name", "qos", "interfaces", "external_ids", "other_config"), [old])
        config = snap.config["ports"][old]
        if (optional(source["qos"]) or len(members(source["interfaces"])) != 1
                or (config["mode"], config["tag"], config["trunks"], config["rate"], config["burst"])
                != ("trunk", None, [], 0, 0)):
            raise ValueError(f"{old}: unexpected VLAN, policing or QoS")
        mirror_name = f"{OWNER}-{name}"
        active = name in snap.ports
        if active:
            mirror, = snap.mirrors
            qualifiers, = rows("Mirror", ("select_vlan", "output_vlan"), [mirror["_uuid"]])
            current, = rows("Port", ("_uuid", "name", "qos", "interfaces", "external_ids", "other_config"), [name])
            iface, = rows("Interface", ("name", "external_ids"), members(current["interfaces"]))
            if (mirror["name"] != mirror_name or mirror["external_ids"].get(OWNER) != PROJECT
                    or optional(mirror["output_port"]) != source["_uuid"] or mirror["select_all"]
                    or members(mirror["select_src_port"]) or members(mirror["select_dst_port"])
                    or any(members(value) for value in qualifiers.values())
                    or BACKUP not in source["external_ids"] or TAG in source["external_ids"]
                    or current["external_ids"].get(OWNER) != PROJECT
                    or optional(current["qos"]) or iface != {"name": name, "external_ids": {"goose-capture": CAPTURE}}):
                raise ValueError(f"{bridge}: visual isolation or direct port identity changed")
            saved = source["external_ids"][BACKUP]
            profile = read_label(current)
        else:
            if (snap.mirrors or BACKUP in source["external_ids"]
                    or ovs("--if-exists", "get", "Port", name, "_uuid").strip()
                    or (SYS / name / "master").exists()):
                raise ValueError(f"{bridge}: foreign mirror, reused interface or incomplete migration")
            saved = source["external_ids"].get(TAG)
            profile = read_label(source)
        if not saved or not profile:
            raise ValueError(f"{bridge}: original managed tc profile unavailable")
        ends[name] = dict(old=old, bridge=bridge, source=source, saved=saved, profile=profile,
                          mirror=mirror["_uuid"] if active else None, mirror_name=mirror_name)
    if len({bool(item["mirror"]) for item in ends.values()}) != 1:
        raise ValueError("Only one side of the cascade is isolated")
    return ends


def restore_configured(project):
    """Recreate volatile Linux endpoints only if this project opted in via OVSDB."""
    if str(project) == PROJECT:
        from lab_ovs import ovs
        # On a portable installation systemd owns both bridges and the veth.
        if Path(f"/etc/systemd/system/gns3-goose-network-{PROJECT}.service").is_file():
            if not direct_link(project):
                raise ValueError("Portable cascade network service has no registered transit")
            return
        if direct_state() or ovs("--if-exists", "get", "Port", ENDS[0][1], "external_ids:" + OWNER).strip().strip('"') == PROJECT:
            run("apply")


def ensure_tree(name, config, *, configure=False):
    from ovs_tc import base_tree, managed_features, read_state, set_offload, tc_command, tree_commands, tree_diff

    features = managed_features(config)
    state = read_state(name, features)
    if configure and base_tree(state):
        set_offload(name, dict.fromkeys(features, False))
        for command in tree_commands(name, config):
            tc_command(name, *command)
        state = read_state(name, features)
    elif configure and config.get("offload_profile") and tree_diff(config, state) == ["offload"]:
        set_offload(name, dict.fromkeys(features, False))
        state = read_state(name, features)
    if drift := tree_diff(config, state):
        raise ValueError(f"{name}: egress profile differs: {drift}")
    return state


def prepare_pair(settings=None):
    from ovs_tc import execute

    far, near = (name for _, name, _ in ENDS)
    execute(["ip", "link", "add", "name", far, "type", "veth", "peer", "name", near], privileged=True)
    index = (SYS / far / "ifindex").read_text()
    try:
        for old, name, _ in ENDS:
            mtu = str(settings[name]["mtu"]) if settings else (SYS / old / "mtu").read_text().strip()
            qlen = str(settings[name]["txqlen"]) if settings else (SYS / old / "tx_queue_len").read_text().strip()
            execute(["ip", "link", "set", "dev", name, "alias", alias(name),
                     "mtu", mtu, "txqueuelen", qlen], privileged=True)
        if not owned_pair():
            raise ValueError("Could not verify the veth pair")
    except Exception:
        if (SYS / far / "ifindex").read_text() == index:
            execute(["ip", "link", "del", "dev", far], privileged=True)
        raise


def activate(ends):
    from lab_ovs import ovs
    from ovs_tc import TAG, managed_features, read_offload

    changes = []
    for i, (name, end) in enumerate(ends.items()):
        src, old, bridge = end["source"], end["old"], end["bridge"]
        ensure_tree(old, end["profile"]["config"])
        config = {**end["profile"]["config"], "port": name}
        profile = {**end["profile"], "config": config,
                   "original_offload": {k: v["enabled"] for k, v in read_offload(name, managed_features(config)).items()}}
        ensure_tree(name, profile["config"], configure=True)
        # A mirror destination is excluded from NORMAL forwarding in both directions.
        # Empty selectors keep the GNS3-facing TAP silent, including multicast floods.
        changes += ["--", "wait-until", "Port", src["_uuid"], f"external_ids:{TAG}={json.dumps(end['saved'])}",
                    "--", f"--id=@m{i}", "create", "Mirror", "name=" + end["mirror_name"], "select_all=false",
                    f"output_port={src['_uuid']}", f"external_ids:{OWNER}={PROJECT}",
                    "--", "add", "Bridge", bridge, "mirrors", f"@m{i}",
                    "--", "set", "Port", old, f"external_ids:{BACKUP}={json.dumps(end['saved'])}",
                    "--", "remove", "Port", old, "external_ids", TAG,
                    "--", "add-port", bridge, name, "--", "set", "Port", name, f"external_ids:{OWNER}={PROJECT}",
                    f"external_ids:{TAG}={json.dumps(json.dumps(profile, separators=(',', ':')))}",
                    *(f"other_config:{k}={json.dumps(v)}" for k, v in src["other_config"].items()),
                    "--", "set", "Interface", name, "external_ids:goose-capture=" + CAPTURE]
    ovs(*changes)


def undo(ends, present):
    from lab_ovs import ovs
    from ovs_tc import TAG, execute

    changes = []
    for name, end in ends.items():
        # After a reboot the original persistent TAP can have lost its qdisc.
        ensure_tree(end["old"], json.loads(end["saved"])["config"], configure=True)
        changes += ["--", "del-port", end["bridge"], name,
                    "--", "remove", "Bridge", end["bridge"], "mirrors", end["mirror"],
                    "--", "set", "Port", end["old"], f"external_ids:{TAG}={json.dumps(end['saved'])}",
                    "--", "remove", "Port", end["old"], "external_ids", BACKUP]
    far = ENDS[0][1]
    if present:
        execute(["ip", "link", "set", "dev", far, "down"], privileged=True)
    ovs(*changes)
    if present and owned_pair():
        execute(["ip", "link", "del", "dev", far], privileged=True)


def convert(ends):
    """Commit both endpoint markers and remove precisely the two legacy sinks."""
    from lab_ovs import ovs

    if not owned_pair() or not all(end["mirror"] for end in ends.values()):
        raise ValueError("Both original isolated TAPs and the owned live veth are required")
    changes = []
    current = {}
    for name, end in ends.items():
        old, bridge, mirror, src = end["old"], end["bridge"], end["mirror"], end["source"]
        iface = SYS / name
        settings = {"version": 1, "mtu": int((iface / "mtu").read_text()),
                    "txqlen": int((iface / "tx_queue_len").read_text())}
        current[name] = dict(settings=settings, ofport=int(ovs("get", "Interface", name, "ofport")))
        ensure_tree(name, end["profile"]["config"])
        changes += ["--", "wait-until", "Port", src["_uuid"], "name=" + old,
                    f"external_ids:{BACKUP}={json.dumps(end['saved'])}",
                    "--", "wait-until", "Mirror", mirror, "name=" + end["mirror_name"],
                    f"external_ids:{OWNER}={PROJECT}", "output_port=" + src["_uuid"],
                    "--", "wait-until", "Port", name, f"external_ids:{OWNER}={PROJECT}",
                    "--", "remove", "Bridge", bridge, "mirrors", mirror,
                    "--", "del-port", bridge, old,
                    "--", "set", "Port", name, f"external_ids:{DIRECT}={json.dumps(json.dumps(settings))}"]
    verify_live(current)
    ovs(*changes)


def direct_status(ends, configure):
    from lab_ovs import ovs
    from ovs_tc import execute

    if configure:
        if not owned_pair():
            prepare_pair({name: end["settings"] for name, end in ends.items()})
        for name, end in ends.items():
            iface = SYS / name
            # A matching alias and reciprocal peer are required even on a retry.
            if (int((iface / "mtu").read_text()) != end["settings"]["mtu"]
                    or int((iface / "tx_queue_len").read_text()) != end["settings"]["txqlen"]):
                raise ValueError(f"{name}: Linux veth configuration changed")
            ensure_tree(name, end["profile"]["config"], configure=True)
            execute(["ip", "link", "set", "dev", name, "up"], privileged=True)
        # ovs-vswitchd attaches a newly recreated system interface asynchronously.
        until = time.monotonic() + 5
        while any((SYS / name / "master").resolve().name != "ovs-system" for name in ends):
            if time.monotonic() >= until:
                raise ValueError("OVS failed to attach both recreated transit endpoints")
            time.sleep(0.05)
        for name in ends:
            ovs("wait-until", "Interface", name, "ofport>0")
        ends = direct_state()
    verify_live(ends)
    ports = {}
    for name, end in ends.items():
        state = ensure_tree(name, end["profile"]["config"])
        ports[name] = {"bridge": end["bridge"], "ofport": end["ofport"], "ifindex": state["ifindex"],
                       "peer_ifindex": int((SYS / name / "iflink").read_text()), **end["settings"],
                       "tc": end["profile"]["config"], "classes": state["classes"]}
    return {"mode": "direct_veth", "id": LINK_ID, "verified": True, "ports": ports}


def run(action):
    from lab_ovs import bridge_lock, ovs
    from ovs_tc import execute

    with ExitStack() as stack:
        for bridge in sorted(end[2] for end in ENDS):
            stack.enter_context(bridge_lock(bridge))
        direct = direct_state()
        if action == "restore-direct" and not direct:
            return {"mode": "legacy", "verified": False}
        check_host()
        if direct:
            if action == "undo":
                raise ValueError("This cascade has retired its legacy GNS3 hub and TAPs")
            return direct_status(direct, action in ("apply", "restore-direct"))
        ends = migration_state()
        active = all(end["mirror"] for end in ends.values())
        present = owned_pair()
        if present:
            for name in ends:
                details, = json.loads(execute(["ip", "-j", "-d", "link", "show", "dev", name]))
                if details.get("linkinfo", {}).get("info_kind") != "veth":
                    raise ValueError(f"{name}: expected Linux veth")
        if action == "convert":
            convert(ends)
            return direct_status(direct_state(), False)
        if action == "undo" and active:
            undo(ends, present)
            ends = migration_state()
            if any(end["mirror"] for end in ends.values()) or owned_pair():
                raise ValueError("Rollback did not restore both native ports")
            active = present = False
        if present and not active:
            if action == "status":
                return {"mode": "staged_veth", "verified": False}
            # Only an unbound, owned pair reaches here. Discard its partial qdiscs
            # before retrying or undoing an interrupted initial installation.
            execute(["ip", "link", "del", "dev", ENDS[0][1]], privileged=True)
            present = False
        if action == "apply":
            if not present:
                prepare_pair()
            if not active:
                # Break-before-make even when resuming an interrupted deployment.
                for name in ends:
                    execute(["ip", "link", "set", "dev", name, "down"], privileged=True)
                activate(ends)
            ends = migration_state()
            for name, end in ends.items():
                ensure_tree(name, end["profile"]["config"], configure=True)
                execute(["ip", "link", "set", "dev", name, "up"], privileged=True)
        if not any(end["mirror"] for end in ends.values()):
            for end in ends.values():
                ensure_tree(end["old"], end["profile"]["config"])
            return {"mode": "hub", "verified": True, "scope": "OVS and tc configuration"}
        if not owned_pair():
            raise ValueError("OVS isolates the hub but the kernel pair is absent; run apply")
        ports = {}
        for name, end in ends.items():
            ofport = int(ovs("get", "Interface", name, "ofport"))
            if (SYS / name / "operstate").read_text().strip() != "up" or ofport <= 0:
                raise ValueError(f"{name}: veth carrier or OpenFlow port is down")
            state = ensure_tree(name, end["profile"]["config"])
            ports[name] = {"bridge": end["bridge"], "ifindex": state["ifindex"], "ofport": ofport,
                           "peer_ifindex": int((SYS / name / "iflink").read_text()),
                           "disabled_hub_tap": end["old"], "empty_mirror_uuid": end["mirror"],
                           "tc": end["profile"]["config"], "classes": state["classes"]}
        return {"mode": "kernel_veth", "verified": True, "ports": ports}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "apply", "undo", "convert", "restore-direct"))
    parser.add_argument("--project", default=PROJECT)
    args = parser.parse_args()
    if args.project != PROJECT:
        parser.error("This command is restricted to the audited cascade")
    print(json.dumps(run(args.action), indent=2))
