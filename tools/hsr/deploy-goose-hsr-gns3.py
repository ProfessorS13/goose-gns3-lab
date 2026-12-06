"""Deploy and inspect the real Docker-to-Docker HSR ring on GNS3 VM GOOSE Dev."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
import time
from uuid import UUID, uuid4


NAME = "goose-hsr-dev"
VOLUME = "/opt/goose-hsr"
HOST_PROJECTS = Path("/opt/gns3/projects")
POSITIONS = {"kc-01": (-235, -165), "uso-01": (235, -165),
             "uso-02": (235, 165), "uso-03": (-235, 165)}
EDGES = {"A": (("kc-01", 0), ("uso-03", 1)), "B": (("kc-01", 1), ("uso-01", 0)),
         "C": (("uso-01", 1), ("uso-02", 0)), "D": (("uso-02", 1), ("uso-03", 0))}
GOOSE_FILTER = ('hsr && goose.appid == 1003 && goose.gocbRef == "kc01/LLN0$GO$gcbCommands"'
                ' && vlan.id == 0 && vlan.priority == 4')
APP = f"/usr/local/bin/goose-device --config {VOLUME}/device.json --control-dir /run/goose-device-control"
START = f"""#!/bin/sh
set -eu
ip link set dev eth0 up
ip link set dev eth1 up
if ! ip link show dev hsr0 >/dev/null 2>&1; then
    ip link add name hsr0 type hsr slave1 eth0 slave2 eth1 proto 0 version 1
fi
ip link set dev hsr0 up
export GOOSE_LIVE_RX=1 GOOSE_LOG_DIR={VOLUME}/logs
exec {APP}
"""


def plan(image):
    if not image or image != image.strip():
        raise ValueError("A local image name or digest is required.")
    return {
        "name": NAME,
        "transport": "gns3-docker-udp",
        "logical_interface": "hsr0",
        "nodes": [{"name": name, "node_type": "docker", "compute_id": "local", "x": x, "y": y,
                   "console_type": "telnet",
                   "properties": {"image": image, "adapters": 2, "extra_volumes": [VOLUME],
                                  "start_command": f"/bin/sh {VOLUME}/start.sh"}}
                  for name, (x, y) in POSITIONS.items()],
        "links": {edge: [{"node": name, "adapter_number": adapter, "port_number": 0}
                         for name, adapter in ends]
                  for edge, ends in EDGES.items()},
    }


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def identity(value):
    identifier = str(UUID(value))
    require(identifier == value, f"Unexpected UUID encoding: {value}")
    return identifier


def project_request(tools, deployment, method="GET", route="", data=None):
    project_id = identity(deployment["project_id"])
    return tools.api(method, f"projects/{project_id}{route}", data)


def checked_project(tools, deployment):
    project = project_request(tools, deployment)
    identifier = identity(deployment["project_id"])
    require(project["name"] == deployment["name"] == NAME and project["project_id"] == identifier
            and Path(project["path"]).resolve() == HOST_PROJECTS / identifier,
            "The receipt does not identify the dedicated HSR project.")
    return project


def configure_node(files, tools, project, name, identifier):
    parent = (Path(project["path"]) / "project-files/docker").resolve(strict=True)
    node = (parent / identity(identifier)).resolve(strict=True)
    require(parent == Path(project["path"]) / "project-files/docker"
            and node.parent == parent and node.name == identifier, "Unexpected per-node Docker volume.")
    volume = node / VOLUME.lstrip("/")
    require(volume.resolve().is_relative_to(node) and not volume.is_symlink(),
            "Unexpected HSR configuration volume path.")
    volume.mkdir(parents=True, exist_ok=True)
    profile, launcher, logs = (volume / filename for filename in ("device.json", "start.sh", "logs"))
    require(not any(path.exists() or path.is_symlink() for path in (profile, launcher, logs)),
            "The per-node HSR configuration volume already contains files.")
    contents = files[f"{name}.json"]
    profile.write_bytes(contents)
    launcher.write_text(START, encoding="utf-8")
    logs.mkdir()
    tools.run("chown", "gns3:gns3", volume, profile, launcher, logs)
    return sha256(contents).hexdigest()


def save(tools, project, output, deployment):
    saved = Path(project["path"]) / "goose-hsr-deployment.json"
    tools.write_json(output, deployment)
    tools.write_json(saved, deployment)
    tools.run("chown", "gns3:gns3", saved)


def deploy(tools, output, image):
    from config_core import expected_files
    from goose_prp_topology import APP_PROJECT, TEMPLATE, application_project, load_json

    layout = plan(image)
    require(not any(project["name"] == NAME for project in tools.api("GET", "projects")),
            f"{NAME} already exists. Use start or probe with its deployment receipt.")
    require(not output.exists() and not output.is_symlink(), f"The deployment receipt already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    image_id = tools.run("docker", "image", "inspect", "--format", "{{.Id}}", image).strip()
    template = {**load_json(TEMPLATE), "logical_interface": "hsr0"}
    files = expected_files(application_project(template, load_json(APP_PROJECT), NAME))
    project = tools.api("POST", "projects", {"name": NAME, "auto_close": False, "show_interface_labels": True})
    deployment = {"name": NAME, "project_id": identity(project["project_id"]), "image": image, "image_id": image_id,
                  "transport": layout["transport"], "stage": "provisioning", "nodes": {}, "links": {},
                  "configuration_sha256": {}}
    tools.write_json(output, deployment)
    project = checked_project(tools, deployment)
    save(tools, project, output, deployment)
    for spec in layout["nodes"]:
        actual = project_request(tools, deployment, "POST", "/nodes", spec)
        name = spec["name"]
        require(actual["name"] == name and actual["node_type"] == "docker", f"{name}: unexpected GNS3 node.")
        node_id = identity(actual["node_id"])
        deployment["nodes"][name] = node_id
        save(tools, project, output, deployment)
        deployment["configuration_sha256"][name] = configure_node(files, tools, project, name, node_id)
        save(tools, project, output, deployment)
    for edge, ends in layout["links"].items():
        body = {"nodes": [{**{key: value for key, value in end.items() if key != "node"},
                           "node_id": deployment["nodes"][end["node"]]} for end in ends]}
        actual = project_request(tools, deployment, "POST", "/links", body)
        deployment["links"][edge] = identity(actual["link_id"])
        save(tools, project, output, deployment)
    deployment["stage"] = "created"
    save(tools, project, output, deployment)
    print(json.dumps(deployment, indent=2))


def checked_layout(tools, deployment):
    project = checked_project(tools, deployment)
    require(project["status"] == "opened", f"Open {NAME} before checking its live topology.")
    nodes = project_request(tools, deployment, route="/nodes")
    node_map = {row["name"]: row for row in nodes}
    require(len(nodes) == len(POSITIONS)
            and {name: row["node_id"] for name, row in node_map.items()} == deployment["nodes"]
            and set(node_map) == set(POSITIONS), "GNS3 nodes differ from the HSR deployment.")
    for name, row in node_map.items():
        require(row["node_type"] == "docker" and row["compute_id"] == "local"
                and row["properties"]["adapters"] == 2, f"{name}: observed the wrong GNS3 node type or adapters.")
    links = project_request(tools, deployment, route="/links")
    link_map = {row["link_id"]: row for row in links}
    require(len(links) == len(EDGES) and set(link_map) == set(deployment["links"].values())
            and set(deployment["links"]) == set(EDGES), "GNS3 links differ from the HSR deployment.")
    verified = {}
    for label, ends in EDGES.items():
        item = link_map[deployment["links"][label]]
        expected = {(deployment["nodes"][name], adapter, 0) for name, adapter in ends}
        actual = {(end["node_id"], end["adapter_number"], end["port_number"]) for end in item["nodes"]}
        require(actual == expected and len(item["nodes"]) == 2, f"Link {label}: unexpected edge of the HSR ring.")
        verified[label] = item
    return project, node_map, verified


def running_device(tools, deployment, name, node, namespaces):
    require(node["status"] == "started", f"{name}: no running GNS3 node.")
    running, = json.loads(tools.run("docker", "inspect", node["properties"]["container_id"]))
    pid = running["State"]["Pid"]
    require(running["State"]["Running"] and type(pid) is int and pid > 1
            and running["NetworkSettings"]["Networks"] == {}
            and not running["HostConfig"]["PortBindings"]
            and running["Name"] == f"/GNS3.{name}.{deployment['project_id']}"
            and running["Image"] == deployment["image_id"], f"{name}: wrong GNS3 container identity.")
    ns = Path(f"/proc/{pid}/ns/net").stat()
    namespace = (ns.st_dev, ns.st_ino)
    require(namespace not in namespaces, f"{name}: network namespace is shared with the host or another node.")
    namespaces.add(namespace)
    rows = json.loads(tools.run("nsenter", "-t", pid, "-n", "ip", "-j", "-d", "link", "show"))
    interfaces = {row["ifname"]: row for row in rows}
    require(set(interfaces) == {"lo", "hsr0", "eth0", "eth1"}, f"{name}: unexpected network attachments.")
    hsr = interfaces["hsr0"]["linkinfo"]
    details = hsr["info_data"]
    require(hsr["info_kind"] == "hsr" and details["proto"] == 0 and details["version"] == 1
            and (details["slave1"], details["slave2"]) == ("eth0", "eth1"),
            f"{name}: Linux does not report the expected HSR v1 master and two slaves.")
    for interface in ("hsr0", "eth0", "eth1"):
        require({"UP", "LOWER_UP"} <= set(interfaces[interface]["flags"]), f"{name} {interface} is not up.")
    cid = running["Id"]
    contents = tools.run("docker", "exec", cid, "cat", f"{VOLUME}/device.json", text=False)
    require(sha256(contents).hexdigest() == deployment["configuration_sha256"][name]
            and json.loads(contents)["device"]["interface"] == "hsr0", f"{name}: wrong GOOSE profile.")
    processes = tools.run("docker", "top", cid, "-eo", "pid,args")
    require(APP in processes, f"{name}: no GOOSE process uses the dedicated HSR profile.")
    return {"node_id": node["node_id"], "container": cid, "host_pid": pid, "netns_inode": ns.st_ino,
            "interfaces": {name: interfaces[name]["ifindex"] for name in ("hsr0", "eth0", "eth1")},
            "logical": details}


def snapshot(tools, deployment):
    project, nodes, links = checked_layout(tools, deployment)
    host = Path("/proc/1/ns/net").stat()
    namespaces = {(host.st_dev, host.st_ino)}
    devices = {name: running_device(tools, deployment, name, node, namespaces)
               for name, node in nodes.items()}
    return project, links, devices


def start(tools, output, deployment):
    project = checked_project(tools, deployment)
    if project["status"] == "closed":
        project_request(tools, deployment, "POST", "/open", {})
    checked_layout(tools, deployment)
    project_request(tools, deployment, "POST", "/nodes/start", {})
    deadline = time.monotonic() + 24
    while True:
        try:
            project, links, devices = snapshot(tools, deployment)
            break
        except (ValueError, KeyError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(.4)
    deployment["stage"] = "running"
    save(tools, project, output, deployment)
    print(json.dumps({"project_id": project["project_id"], "links": deployment["links"],
                      "devices": devices}, indent=2))


def link_route(identifier):
    return f"/links/{identity(identifier)}"


def capture_name(reply):
    value = reply.get("capture_file_path") or reply.get("capture_file_name")
    return Path(value).name if value else None


def probe(tools, deployment, output):
    from goose_prp_gns3_acceptance import sample_logs

    project, links, devices = snapshot(tools, deployment)
    require(all(not link["capturing"] and not link["suspend"] for link in links.values()),
            "Resume all four HSR links and stop manual captures before probing.")
    output.mkdir(parents=True)
    subscribers = {name: device["container"] for name, device in devices.items() if name != "kc-01"}
    started = {}
    paths = {}
    try:
        for label, item in links.items():
            route = link_route(item["link_id"])
            filename = f"goose-hsr-{label.lower()}-{uuid4().hex[:8]}.pcap"
            started[label] = (route, filename)
            reply = project_request(tools, deployment, "POST", route + "/start_capture",
                                    {"data_link_type": "DLT_EN10MB", "capture_file_name": filename})
            path = Path(reply["capture_file_path"]).resolve()
            require(reply["capturing"] and path.name == filename
                    and path.is_relative_to(Path(project["path"])),
                    f"Link {label}: capture path or state differs from the requested GNS3 link.")
            paths[label] = path
        before = sample_logs(subscribers)
        observation_start = time.monotonic_ns()
        time.sleep(3)
        observation_end = time.monotonic_ns()
        subscribers_rx = sample_logs(subscribers, before)
    finally:
        failures = []
        for label, (route, filename) in started.items():
            try:
                state = project_request(tools, deployment, route=route)
                if state["capturing"] and capture_name(state) == filename:
                    reply = project_request(tools, deployment, "POST", route + "/stop_capture", {})
                    require(not reply["capturing"], f"Link {label}: GNS3 did not confirm capture stop.")
                elif state["capturing"]:
                    failures.append(f"{label}: current capture does not belong to this probe")
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                failures.append(f"{label}: {error}")
        require(not failures, "Capture cleanup: " + "; ".join(failures))
    checked_layout(tools, deployment)
    report = {}
    sequences = []
    for label, path in paths.items():
        target = output / f"link-{label}.pcap"
        require(path.resolve(strict=True) == path and path.is_file(), f"Link {label}: capture file changed.")
        copyfile(path, target)
        decoded = tools.run("tshark", "-n", "-r", target, "-Y", GOOSE_FILTER, "-T", "fields",
                            "-e", "hsr.sequence_nr", "-e", "goose.stNum", "-e", "goose.sqNum")
        observed = [tuple(row.split("\t")) for row in decoded.splitlines()]
        cohort = {row for row in observed if len(row) == 3 and all(value.isdecimal() for value in row)}
        sequences.append(cohort)
        report[label] = {"link_id": links[label]["link_id"], "endpoints": EDGES[label], "capture": target.name,
                         "matching_hsr_goose_observations": len(observed), "distinct_hsr_goose_sequences": len(cohort),
                         "sha256": sha256(target.read_bytes()).hexdigest()}
    shared = set.intersection(*sequences)
    verified = bool(shared) and all(row["accepted"] > 0 for row in subscribers_rx.values())
    tools.write_json(output / "probe.json", {
        "project_id": project["project_id"], "topology": NAME, "filter": GOOSE_FILTER,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "observation_monotonic_ns": [observation_start, observation_end],
        "devices": devices, "links": report, "common_hsr_goose_sequences_on_all_links": len(shared),
        "subscriber_log_samples": subscribers_rx, "status": "verified" if verified else "unverified",
    })
    require(verified, "Need a common HSR GOOSE sequence on four links and confirmed RX at all three subscribers.")
    print(f"Verified HSR GOOSE on all four GNS3 links ({len(shared)} common HSR/stNum/sqNum tuples): {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="Local GOOSE Lab source root")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("plan").add_argument("--image", required=True)
    provisioning = actions.add_parser("deploy")
    provisioning.add_argument("--image", required=True)
    provisioning.add_argument("--output", type=Path, required=True)
    actions.add_parser("start").add_argument("--deployment", type=Path, required=True)
    witness = actions.add_parser("probe")
    witness.add_argument("--deployment", type=Path, required=True)
    witness.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "plan":
            print(json.dumps(plan(args.image), indent=2))
            return
        sys.path.insert(0, str(args.repo.resolve(strict=True) / "tools"))
        import goose_prp_gns3 as tools

        require(hasattr(os, "geteuid") and os.geteuid() == 0, "Use sudo on GNS3 VM GOOSE Dev.")
        tools.confirm_dev()
        if args.action == "deploy":
            deploy(tools, args.output, args.image)
        else:
            deployment = tools.read_json(args.deployment)
            require(deployment["stage"] in {"created", "running"}, "The HSR provisioning receipt is incomplete.")
            if args.action == "start":
                start(tools, args.deployment, deployment)
            else:
                probe(tools, deployment, args.output)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"GNS3_HSR: {error}\n")


if __name__ == "__main__":
    main()
