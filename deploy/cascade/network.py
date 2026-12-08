#!/usr/bin/env python3
"""Recreate only the two registered cascade bridges and their seven local interfaces."""

import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "tools"))
from lab_ovs import ovs, rows  # noqa: E402
from nps_cascade_transit import owned_pair, prepare_pair, direct_link  # noqa: E402
from ovs_tc import apply, read_label, read_port_status  # noqa: E402

SYS = Path("/sys/class/net")
OWNER = "goose-portable-project"
PORT_COLS = ("_uuid", "name", "qos", "interfaces", "external_ids", "other_config")


def ip(*args):
    subprocess.run(["ip", *args], check=True)


def assignments(column, mapping):
    return [f"{column}:{key}={json.dumps(value)}" for key, value in mapping.items()]


def check_names(project, bridges):
    existing = set(ovs("list-br").splitlines())
    for bridge, config in bridges.items():
        if bridge in existing:
            owner = (
                ovs("get", "Bridge", bridge, "external_ids:" + OWNER).strip().strip('"')
            )
            if owner != project:
                raise ValueError(f"{bridge} already belongs to another installation")
        elif (SYS / bridge).exists():
            raise ValueError(f"Unmanaged interface named {bridge}")
        for port, spec in config["ports"].items():
            record = ovs("--if-exists", "get", "Port", port, "name").strip()
            if record and (
                bridge not in existing or ovs("port-to-br", port).strip() != bridge
            ):
                raise ValueError(f"Unmanaged OVS port named {port}")
            iface = SYS / port
            if not iface.exists():
                continue
            marker = spec["ifalias"] or f"goose-portable:{project}:{port}"
            if (iface / "ifalias").read_text().strip() != marker:
                raise ValueError(f"Unmanaged Linux interface named {port}")
            if (
                spec["kind"] == "tap"
                and int((iface / "tun_flags").read_text(), 0) & 3 != 2
            ):
                raise ValueError(f"{port} is not a TAP")


def network():
    if os.geteuid() != 0:
        raise ValueError("Run as root in the dedicated GNS3 VM")
    snapshot = json.loads((HERE / "state/network.json").read_bytes())
    project, bridges = snapshot["project_id"], snapshot["bridges"]
    check_names(project, bridges)
    for bridge, spec in bridges.items():
        if bridge not in ovs("list-br").splitlines():
            settings = {**spec["external_ids"], OWNER: project}
            cmd = [
                "add-br",
                bridge,
                "--",
                "set",
                "Bridge",
                bridge,
                *assignments("external_ids", settings),
                *assignments("other_config", spec["other_config"]),
            ]
            if spec["fail_mode"]:
                cmd.append("fail_mode=" + spec["fail_mode"])
            ovs(*cmd)
        ip("link", "set", "dev", bridge, "up")

    transit = {
        port: spec
        for cfg in bridges.values()
        for port, spec in cfg["ports"].items()
        if spec["kind"] == "veth"
    }
    if not owned_pair():
        prepare_pair(transit)
    for bridge, cfg in bridges.items():
        for name, spec in cfg["ports"].items():
            if spec["kind"] == "tap" and not (SYS / name).exists():
                ip(
                    "tuntap",
                    "add",
                    "dev",
                    name,
                    "mode",
                    "tap",
                    "user",
                    str(pwd.getpwnam("gns3").pw_uid),
                )
                ip(
                    "link",
                    "set",
                    "dev",
                    name,
                    "alias",
                    f"goose-portable:{project}:{name}",
                )
            ip(
                "link",
                "set",
                "dev",
                name,
                "mtu",
                str(spec["mtu"]),
                "txqueuelen",
                str(spec["txqlen"]),
                "up",
            )
            if name not in ovs("list-ports", bridge).splitlines():
                cmd = ["add-port", bridge, name]
                cfg_args = assignments("external_ids", spec["external_ids"])
                if spec["tag"] is not None:
                    cfg_args.append(f"tag={spec['tag']}")
                if spec["vlan_mode"]:
                    cfg_args.append("vlan_mode=" + spec["vlan_mode"])
                if spec["trunks"]:
                    cfg_args.append("trunks=" + ",".join(map(str, spec["trunks"])))
                if cfg_args:
                    cmd += ["--", "set", "Port", name, *cfg_args]
                if spec["interface_external_ids"]:
                    cmd += [
                        "--",
                        "set",
                        "Interface",
                        name,
                        *assignments("external_ids", spec["interface_external_ids"]),
                    ]
                ovs(*cmd)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                ofport = ovs("get", "Interface", name, "ofport").strip()
                if ofport.isdecimal() and int(ofport) > 0:
                    break
                time.sleep(0.1)
            else:
                raise ValueError(f"{name} has no active OVS interface")
            (row,) = rows("Port", PORT_COLS, [name])
            saved = read_label(row)
            # On reboot reconstruct the operator's last saved profile in the kernel.
            target = saved["config"] if saved else spec["tc_config"]
            apply(bridge, row, target, preview=False)
            (row,) = rows("Port", PORT_COLS, [name])
            status = read_port_status(row, read_label(row))
            if not status["verified"]:
                raise ValueError(f"{name}: {status['drift']}")
    if not direct_link(project):
        raise ValueError("Direct inter-bridge link missing")
    print("CASCADE_NETWORK_OK")


if __name__ == "__main__":
    network()
