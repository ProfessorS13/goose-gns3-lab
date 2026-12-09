"""Observe and select only the two registered NPS topologies on the measured guest."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from uuid import UUID

import background_node as bg
from command_output import checked_output
from measurement_qos import ORIGIN, PANEL, read_matrix
from nps_background_calibration import running_devices
from nps_cascade_qos import request
from ovs_profiles import nps_project_ports
from matrix_topology import DESCRIPTORS, DEVICE_ELF, DEVICE_IMAGE, DEVICE_NAMES, STREAMS, ports_for
import project_isolation as isolation

ROOT = Path(__file__).resolve().parents[1]
DEV = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")


def run(*args, timeout=15):
    return checked_output(args, text=True, timeout=timeout).strip()


def protected(*args, timeout=15):
    return run(*([] if os.geteuid() == 0 else ["sudo", "-n"]), *args, timeout=timeout)


def probe(cid, *args):
    program = Path(__file__).with_name("matrix_device_probe.py").read_bytes()
    output = checked_output(
        ["docker", "exec", "-i", cid, "python3", "-I", "-B", "-", *map(str, args)], input=program, timeout=10
    )
    return json.loads(output)


def read_eth0_mac(cid):
    """Read the unicast address of eth0 inside this running container's network namespace."""
    links = json.loads(run("docker", "exec", cid, "ip", "-j", "link", "show", "dev", "eth0"))
    if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
        raise ValueError("Expected one eth0 entry from ip -j link")
    link = links[0]
    mac = link.get("address")
    if (
        link.get("ifname") != "eth0"
        or not isinstance(mac, str)
        or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac, re.IGNORECASE | re.ASCII)
    ):
        raise ValueError(f"Invalid eth0 link address: {mac!r}")
    octets = bytes.fromhex(mac.replace(":", ""))
    if not any(octets) or octets[0] & 1:
        raise ValueError(f"Expected a unicast source address on eth0, got {mac}")
    return mac.lower()


def audit_macs(registry):
    """Retain the selected address source and the reason for any failed comparison."""
    audit = {}
    problems = {}
    for name, node in registry.items():
        properties = node["properties"]
        registered = properties.get("mac_address")
        if isinstance(registered, str):
            registered = registered.lower()
        try:
            live_mac = read_eth0_mac(properties["container_id"])
            detail = "MAC mismatch"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            live_mac = None
            detail = f"eth0 read failed: {exc}"
        audit[name] = dict(
            registry_mac=registered, live_mac=live_mac,
            mac_filter_source="container_netns" if live_mac is not None else "gns3_registry_fallback",
        )
        if live_mac is None or live_mac != registered:
            problems[name] = f"{name}: registry_mac={registered}, live_mac={live_mac}; {detail}"
    return audit, problems


class PreflightFailure(ValueError):
    def __init__(self, report):
        self.report = report
        super().__init__("AC-5: " + str([r for r in report["checks"] if not r["ok"]]))


def bg_state(project, node):
    cid = bg.running_container(project, node)
    (q,) = [
        r
        for r in json.loads(run("docker", "exec", cid, "tc", "-s", "-j", "qdisc", "show", "dev", "eth0"))
        if r.get("root")
    ]
    processes = run("docker", "top", cid, "-eo", "pid,args").splitlines()[1:]
    count = sum(Path(r.split()[1]).name == "goose-bg-source" for r in processes if len(r.split()) >= 2)
    return q, count


def git_head():
    if (ROOT / ".git").exists():
        checkout = ROOT
    else:
        manifest = (ROOT / "RELEASE_MANIFEST.json").read_bytes()
        matches = [
            p.parent
            for p in (ROOT / "releases").glob("*/RELEASE_MANIFEST.json")
            if re.fullmatch(r"[a-f0-9]{40}", p.parent.name) and p.read_bytes() == manifest
        ]
        if len(matches) != 1:
            raise ValueError("Cannot identify a unique checkout for the active release manifest")
        (checkout,) = matches
    head = run(
        "git",
        "--no-optional-locks",
        "-c",
        "safe.directory=" + str(checkout),
        "-C",
        str(checkout),
        "rev-parse",
        "HEAD",
    )
    if checkout != ROOT and head != checkout.name:
        raise ValueError("Installed checkout HEAD differs from its release directory")
    pinned = json.loads((checkout / "RELEASE_MANIFEST.json").read_bytes())["files"]
    (entry,) = [f for f in pinned if f["path"] == "tools/matrix_runner.py"]
    if hashlib.sha256((ROOT / entry["path"]).read_bytes()).hexdigest() != entry["sha256"]:
        raise ValueError("The live orchestrator differs from its release manifest")
    return head


def panel_lock(topology):
    project = DESCRIPTORS[topology][0]
    return request(f"{PANEL}/panel/{project}/console-lock", ORIGIN)


def guest_uuid():
    dmi = UUID(protected("/usr/bin/cat", "/sys/class/dmi/id/product_uuid"))
    if DEV not in (dmi, UUID(bytes_le=dmi.bytes)):
        raise ValueError(f"Unexpected guest DMI: {dmi}")
    return str(DEV)


def active_sample(record, mono_ns):
    if not record or record["status"] != "active":
        return False
    age = mono_ns // 1_000_000 - record["rx_ms"]
    return 0 <= age < record["tal_ms"]


def preflight(topology, *, guarded=False):
    if topology not in DESCRIPTORS:
        raise ValueError("Unknown NPS topology")
    project, kc_hash, layout = DESCRIPTORS[topology]
    roles = ports_for(topology)
    checks = []
    result = dict(
        passed=False,
        checks=checks,
        topology=topology,
        project_id=project,
        opened_projects=[],
        ports_expected=len(roles),
        ports_verified=0,
        macs_verified=0,
        macs_total=len(DEVICE_NAMES) + 1,
        offload_off=0,
        subscriptions_active=0,
        confrev_mismatches=None,
        device_elf_sha256=None,
        kc01_sha256=None,
        elf_sha256=None,
        generator_count=None,
        qdisc=None,
        port_rate_mbps=None,
        command_conf_rev=None,
    )

    def check(name, ok, detail):
        checks.append(dict(name=name, ok=bool(ok), detail=str(detail)))
        return bool(ok)

    try:
        # Keep the HTTP pre-flight entirely observational (including the polling and qdisc state).
        check("vm", True, guest_uuid())
        lock = panel_lock(topology)
        result["console_lock"] = lock
        check(
            "console-lock",
            lock.get("status_known")
            and not lock.get("scenario_active")
            and (guarded or lock.get("blocked") is False),
            lock,
        )
        projects = isolation._api(isolation.DEFAULT_GNS3, "")
        opened = [p["project_id"] for p in projects if p["status"] == "opened"]
        result["opened_projects"] = opened
        if not check("project", opened == [project], opened):
            return result
        nodes = isolation._api(isolation.DEFAULT_GNS3, "/" + project + "/nodes")
        registry = {n["name"]: n for n in nodes if n["node_type"] == "docker"}
        if not check(
            "inventory",
            len(nodes) == len(layout) + 5
            and set(registry) == set(DEVICE_NAMES) | {"bg-01"}
            and all(n["status"] == "started" for n in registry.values()),
            len(nodes),
        ):
            return result
        cids = {name: n["properties"]["container_id"] for name, n in registry.items()}
        containers = {r["name"]: r["id"] for r in isolation._containers()}
        if not check(
            "containers", containers == {f"GNS3.{n}.{project}": c for n, c in cids.items()}, len(containers)
        ):
            return result
        audit, problems = audit_macs(registry)
        result.update(
            nodes={n: r["node_id"] for n, r in registry.items()},
            containers=cids,
            mac_audit=audit,
            macs_verified=len(audit) - len(problems),
            macs={name: row["live_mac"] or row["registry_mac"] for name, row in audit.items()},
        )
        if not check("eth0-macs", not problems, problems or "all five live addresses match the registry"):
            return result
        matrix = read_matrix(project)
        configured = {(br, t) for br, ts in nps_project_ports(project).items() for t in ts}
        observed = {(r["bridge"], r["port"]) for r in matrix["ports"]}
        valid = 0
        result["drift"] = []
        for row in matrix["ports"]:
            st = row["status"]
            if row["drift"] or st["drift"]:
                result["drift"].append(
                    {"port": row["port"], "reasons": list(row["drift"]) + list(st["drift"])}
                )
            off = sum(
                st["kernel"]["offload"][k]["enabled"] is False for k in ("rx", "tx", "gro", "gso", "tso")
            )
            result["offload_off"] += off
            valid += bool(
                row["verified"]
                and st["verified"]
                and not row["drift"]
                and not st["drift"]
                and not row["exception"]
                and off == 5
                and not st["ovs_qos"]
                and st["openflow_normal"]
                and st["effective"]["rate_bps"]["value"] == 100_000_000
                and st["effective"]["ovs_priority_tags"]["value"] == "always"
            )
        result["ports_verified"] = valid
        rates = {r["status"]["effective"]["rate_bps"]["value"] for r in matrix["ports"]}
        if len(rates) == 1:
            result["port_rate_mbps"] = rates.pop() / 1e6
        check(
            "ovs",
            observed == configured
            and valid == len(configured)
            and matrix["preflight"]["passed"]
            and matrix["intent"]["exceptions"] == {},
            f"{valid}/{len(configured)}",
        )
        root, count = bg_state(project, registry["bg-01"])
        result.update(qdisc=root["kind"], generator_count=count)
        check("bg-01", root["kind"] == "fq_codel" and count == 0, f"{root['kind']}, generators={count}")
        _, result["elf_sha256"] = bg.verified_binary(ROOT)
        check("generator-elf", True, result["elf_sha256"])
        image_ids = json.loads(run("docker", "inspect", *[cids[n] for n in DEVICE_NAMES]))
        with ThreadPoolExecutor(max_workers=4) as executor:
            data = dict(zip(DEVICE_NAMES, executor.map(probe, [cids[n] for n in DEVICE_NAMES])))
        result["kc01_sha256"] = data["kc-01"]["runtime_sha256"]
        result["device_elf_sha256"] = data["kc-01"]["device_elf_sha256"]
        check(
            "device-elf",
            all(r["device_elf_sha256"] == DEVICE_ELF for r in data.values())
            and all(r["Image"] == DEVICE_IMAGE for r in image_ids),
            result["device_elf_sha256"],
        )
        check("kc-01", result["kc01_sha256"] == kc_hash, kc_hash)
        pubs = {s["stream_id"]: s for s in data["kc-01"]["config"]["publications"]}
        result["command_conf_rev"] = pubs["kc01.commands"]["goose"]["conf_rev"]
        check(
            "publications",
            set(pubs) == set(STREAMS)
            and all(
                pubs[s]["goose"]["conf_rev"] == rev
                and pubs[s]["goose"]["vlan"] == {"enabled": True, "vid": 0, "pcp": 4}
                for s, rev in STREAMS.items()
            ),
            list(pubs),
        )
        mismatches = 0
        for n in DEVICE_NAMES:
            info = data[n]
            registered = (
                Path("/var/lib/gns3-lab-panel") / project / "devices" / (registry[n]["node_id"] + ".json")
            )
            check(
                "registry/" + n,
                hashlib.sha256(registered.read_bytes()).hexdigest() == info["runtime_sha256"],
                info["runtime_sha256"],
            )
            if n == "kc-01":
                continue
            sub = {s["stream_id"]: s for s in info["config"]["subscriptions"]}
            mismatch = sum(sub.get(k) != pubs.get(k) for k in STREAMS) + len(set(sub) - set(STREAMS))
            sample = info["sample"]
            mismatches += mismatch + sum(sample["mismatches"].values())
            result["subscriptions_active"] += sum(
                active_sample(sample["latest"].get(s), sample["mono_ns"]) for s in STREAMS
            )
        result["confrev_mismatches"] = mismatches
        check(
            "subscriptions",
            result["subscriptions_active"] == 6 and not mismatches,
            f"{result['subscriptions_active']}/6, confRev deviations={mismatches}",
        )
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        check("readback", False, str(exc))
        return result
    result["passed"] = all(c["ok"] for c in checks)
    return result


class Runtime:
    @staticmethod
    def lease():
        guest_uuid()
        return isolation._lease()

    @staticmethod
    def admit(lease, initial):
        project = DESCRIPTORS[initial][0]
        rows = isolation._api(isolation.DEFAULT_GNS3, "")
        if [r["project_id"] for r in rows if r["status"] == "opened"] != [project]:
            raise ValueError(f"The plan must begin on the open {initial}")
        isolation._check(isolation.preflight(project, _helper=lease, require_paused=False))

    @staticmethod
    def guard(name, folder, lease):
        project = DESCRIPTORS[name][0]

        def prepare():
            base = isolation.DEFAULT_GNS3 + "/v2/projects/" + project
            running_devices(base, ORIGIN, True, include_background=True)

        return isolation.run_guard(project, folder, series_lease=lease, prepare=prepare)

    @staticmethod
    def require_ready(name):
        report = preflight(name, guarded=True)
        deadline = time.monotonic() + 15
        while (
            not report["passed"]
            and report["confrev_mismatches"] == 0
            and {r["name"] for r in report["checks"] if not r["ok"]} == {"subscriptions"}
            and time.monotonic() < deadline
        ):
            time.sleep(0.5)
            report = preflight(name, guarded=True)
        if not report["passed"]:
            raise PreflightFailure(report)
        return report

    console_lock = staticmethod(panel_lock)

    @staticmethod
    def measure(*args):
        from matrix_window import acquire

        return acquire(*args)
