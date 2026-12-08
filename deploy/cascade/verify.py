#!/usr/bin/env python3
"""Read-only acceptance of the running portable cascade. Print a JSON receipt."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
STATE = HERE / "state"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "tools"))


def load(path):
    return json.loads(path.read_bytes())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def equal(actual, expected, label):
    if actual != expected:
        raise ValueError(f"{label}: expected {expected!r}, found {actual!r}")


def run(*command):
    return subprocess.check_output(command, text=True, timeout=15).strip()


def by(rows, key):
    result = {row[key]: row for row in rows}
    equal(len(result), len(rows), f"unique {key} values")
    return result


def device_process(cid):
    lines = run("docker", "top", cid, "-eo", "pid,args").splitlines()[1:]
    procs = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and Path(fields[1]).name.startswith("goose-device") and "--config" in fields[2:]:
            procs.append(Path("/proc") / str(int(fields[0])))
    equal(len(procs), 1, f"device processes in container {cid}")
    proc = procs[0]
    argv = os.fsdecode((proc / "cmdline").read_bytes()).split("\0")
    path = Path(argv[argv.index("--config") + 1])
    config = proc / "root" / path.relative_to("/") if path.is_absolute() else proc / "cwd" / path
    return digest(proc / "exe"), digest(config)


def check_ports(matrix, network, exceptions):
    preflight = matrix["preflight"]
    if preflight["passed"] is not True:
        raise ValueError(f"Native project QoS preflight: {preflight['violations']}")
    actual = by(matrix["ports"], "port")
    expected = {p: (bridge, settings["tc_config"]) for bridge, settings_by_port in network["bridges"].items()
                for p, settings in settings_by_port["ports"].items()}
    equal(sorted(actual), sorted(expected), "OVS port inventory")
    equal(len(actual), 7, "number of OVS working outputs")
    equal(matrix["project_id"], network["project_id"], "QoS project")
    equal(matrix["profile_id"], network["profile_id"], "QoS profile")
    ports = {}
    for name, (bridge, config) in expected.items():
        row = actual[name]
        status = row["status"]
        effective = status["effective"]
        equal(row["bridge"], bridge, f"{name} bridge")
        equal(row["drift"], [], f"{name} native QoS drift")
        equal(row["verified"] is True and status["verified"] is True, True, f"{name} native tc verification")
        equal(row["exception"], name in exceptions, f"{name} port exception")
        for field, value in config.items():
            equal(row["config"][field], value, f"{name} configured {field}")
        rate = effective["rate_bps"]["value"]
        equal(rate, config["limit_kbps"] * 1000, f"{name} measured rate_bps")
        equal(effective["pcp_to_queue"]["value"], config["pcp_to_queue"], f"{name} PCP mapping")
        equal(effective["ovs_priority_tags"]["value"], "always", f"{name} priority-tags")
        equal(status["ovs_qos"], [], f"{name} OVS Port.qos")
        equal(status["openflow_normal"], True, f"{name} OpenFlow NORMAL")
        for feature in ("rx", "tx", "gro", "gso", "tso"):
            equal(status["kernel"]["offload"][feature]["enabled"] is False, True, f"{name} {feature} disabled")
        ports[name] = {"bridge": bridge, "rate_bps": rate, "exception": row["exception"], "verified": True}
    return ports


def check_devices(get, panel, nodes, args, manifest):
    from verify_dataset_capture import dataset_values_equal

    project = manifest["project_id"]
    installed = digest(args.install_root / "runtime" / ("goose-device-" + project))
    devices, publishers, subscriptions = {}, {}, []
    for file in sorted((STATE / "panel/devices").glob("*.json")):
        ident = file.stem
        node = nodes[ident]
        name = node["name"]
        config = load(file)
        expected = manifest["files"][f"panel/devices/{ident}.json"]
        equal(digest(file), expected, f"{name} bundled config SHA-256")
        registry = args.panel_state / project / "devices" / file.name
        equal(digest(registry), expected, f"{name} registered config SHA-256")
        exe, live = device_process(node["properties"]["container_id"])
        equal(exe, installed, f"{name} process ELF SHA-256")
        equal(live, expected, f"{name} process config SHA-256")
        detail = get(f"{panel}/node/{ident}")
        equal(detail["initial"] == config, True, f"{name} panel config matches registry")
        tel = detail["telemetry"]
        equal(tel["available"], True, f"{name} telemetry available")
        for group in ("publications", "subscriptions"):
            streams = by(tel[group], "stream")
            equal(sorted(streams), sorted(p["stream_id"] for p in config[group]), f"{name} {group}")
            for entry in config[group]:
                stream = entry["stream_id"]
                key = (entry["publisher"], stream)
                sample = streams[stream]
                equal(sample["status"], "active", f"{name} {stream} {group} status")
                if group == "publications":
                    equal(name, "kc-01", f"{stream} publisher node")
                    equal(entry["goose"]["vlan"], {"enabled": True, "vid": 0, "pcp": 4}, f"{stream} VLAN")
                    publishers[key] = (sample["values"], entry["dataset"])
                else:
                    subscriptions.append((name, key, sample))
        devices[name] = {"config_sha256": live, "process_elf_sha256": exe}
    equal(len(devices), 4, "number of verified device processes")
    equal(sorted(key[1] for key in publishers), ["kc01.commands", "kc01.process"], "KC publications")
    pairs = []
    for name, key, rx in subscriptions:
        publisher, stream = key
        tx_values, dataset = publishers[key]
        equal(dataset_values_equal(tx_values, rx["values"], dataset), True, f"{name} {stream} typed DataSet")
        age, tal = rx["age_ms"], rx["tal_ms"]
        if age is None or tal is None or not 0 <= age < tal:
            raise ValueError(f"{name} {stream}: age={age!r} ms, TAL={tal!r} ms")
        pairs.append({"subscriber": name, "publisher": publisher, "stream": stream,
                      "status": "active", "equal": True, "age_ms": age, "tal_ms": tal})
    equal(len(pairs), 6, "number of active and equal KC subscriptions")
    return {"device_elf_sha256": installed, "devices": devices, "subscriptions": pairs}


def verify(args, report):
    from background_node import running_container

    manifest = load(STATE / "manifest.json")
    project = manifest["project_id"]
    name = manifest["project_name"]
    expected = by(load(STATE / "project" / (name + ".gns3"))["topology"]["nodes"], "node_id")
    client = build_opener(ProxyHandler({}))

    def get(url, ingress=False):
        headers = {"Origin": args.origin}
        if ingress:
            headers["Host"] = urlsplit(args.origin).netloc
        try:
            with client.open(Request(url, headers=headers), timeout=30) as reply:
                return json.load(reply)
        except (OSError, ValueError) as error:
            raise ValueError(f"GET {url}: {error}") from error

    gns3 = args.gns3.rstrip("/")
    panel_path = "/panel/" + project
    panel = args.panel.rstrip("/") + panel_path
    projects = get(gns3 + "/v2/projects")
    report["opened_projects"] = [p["project_id"] for p in projects if p["status"] == "opened"]
    equal(report["opened_projects"], [project], "exclusive open GNS3 project")
    ingress = gns3 + "/goose-lab" + panel_path + "/console-lock"
    equal(get(ingress, True)["blocked"], False, "HTTP ingress and measurement lock")
    report["ingress"] = {"url": ingress, "origin": args.origin, "available": True}
    nodes = by(get(f"{gns3}/v2/projects/{project}/nodes"), "node_id")
    equal(sorted(nodes), sorted(expected), "GNS3 node IDs")
    equal(len(nodes), 7, "number of canvas nodes")
    ids = {}
    for ident, node in nodes.items():
        for field in ("name", "node_type"):
            equal(node[field], expected[ident][field], f"{ident} {field}")
        equal(node["status"], "started", node["name"] + " status")
        if node["node_type"] == "docker":
            ids[node["properties"]["container_id"]] = f"GNS3.{node['name']}.{project}"
    report["nodes"] = {n["name"]: n["status"] for n in nodes.values()}
    rows = run("docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}").splitlines()
    running = dict(row.split(maxsplit=1) for row in rows)
    equal(len(ids), 5, "number of expected running Docker containers")
    equal(running, ids, "exclusive Docker container IDs and names")
    report["containers"] = running
    stand = by(get(panel + "/stand")["nodes"], "node_id")
    equal(sorted(stand), sorted(nodes), "panel canvas node IDs")
    bg = next(node for node in nodes.values() if node["name"] == "bg-01")
    cid = running_container(project, bg)
    equal(stand[bg["node_id"]]["background"]["state"], "idle", "bg-01 idle state")
    bg_hash = digest(args.install_root / "runtime/goose-bg-source")
    pin = load(ROOT / "tools/goose_bg_build.json")["elf_sha256"]
    equal(bg_hash, pin, "installed background ELF SHA-256")
    equal(digest(HERE / "runtime/goose-bg-source"), pin, "bundled background ELF SHA-256")
    report["background"] = {"container": cid, "state": "idle", "elf_sha256": bg_hash}
    matrix = get(panel + "/project-qos")
    network = load(STATE / "network.json")
    exceptions = load(STATE / "panel/project-qos.json")["exceptions"]
    report["ports"] = check_ports(matrix, network, exceptions)
    report.update(check_devices(get, panel, nodes, args, manifest))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wait", type=int, default=90, metavar="SECONDS",
                        help="retry while services and subscriber telemetry settle (0 for one attempt)")
    parser.add_argument("--gns3", default="http://127.0.0.1:80")
    parser.add_argument("--origin", default="http://127.0.0.1:24632")
    parser.add_argument("--panel", default="http://127.0.0.1:8089")
    parser.add_argument("--install-root", type=Path, default=Path("/opt/gns3-lab-panel"))
    parser.add_argument("--panel-state", type=Path, default=Path("/var/lib/gns3-lab-panel"))
    args = parser.parse_args()
    if args.wait < 0:
        parser.error("--wait must be nonnegative")
    if sys.platform != "linux" or os.geteuid() != 0:
        parser.exit(1, "Run this check as root on the destination Linux GNS3 VM (sudo).\n")
    start = time.monotonic()
    deadline = start + args.wait
    attempt = 0
    while True:
        attempt += 1
        report = {"passed": False, "attempt": attempt}
        try:
            verify(args, report)
            report["passed"] = True
        except (ValueError, KeyError, OSError, TypeError, IndexError, StopIteration, subprocess.SubprocessError) as exc:
            report["error"] = f"{type(exc).__name__}: {exc}"
        if report["passed"] or time.monotonic() >= deadline:
            report["elapsed_seconds"] = round(time.monotonic() - start, 2)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["passed"] else 1
        print(f"Waiting for cascade, attempt {attempt}: {report['error']}", file=sys.stderr, flush=True)
        time.sleep(min(3, max(0, deadline - time.monotonic())))


if __name__ == "__main__":
    sys.exit(main())
