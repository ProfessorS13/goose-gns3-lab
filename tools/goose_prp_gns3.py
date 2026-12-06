"""Deploy and inspect the dedicated goose-prp-dev project on GNS3 VM GOOSE Dev."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

from goose_prp_topology import (APP_PROJECT, TEMPLATE, application_project, check_new, gns3_plan, link_key, load_json,
                                verify_gns3, verify_linux)
from config_core import expected_files


DEV = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")
NAME = "goose-prp-dev"
GUEST_PROJECTS = Path("/opt/gns3/projects")
VOLUME = "/opt/goose-prp"
OWNER = "goose-prp-project"
START = """#!/bin/sh
set -eu
for port in eth0 eth1; do
    ip link set dev "$port" up
done
if ! ip link show dev prp0 >/dev/null 2>&1; then
    ip link add name prp0 type hsr slave1 eth0 slave2 eth1 proto 1
fi
ip link set dev prp0 up
export GOOSE_LIVE_RX=1 GOOSE_LOG_DIR=/opt/goose-prp/logs
exec /usr/local/bin/goose-device --config /opt/goose-prp/device.json --control-dir /run/goose-device-control
"""


def run(*args, text=True, timeout=20):
    return subprocess.check_output(tuple(map(str, args)), text=text, timeout=timeout)


def api(method, path, data=None):
    payload = json.dumps(data).encode() if data is not None else None
    request = Request(f"http://127.0.0.1/v2/{path}", data=payload, method=method,
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=35) as response:
            contents = response.read()
            return json.loads(contents) if response.headers.get_content_type() == "application/json" and contents else contents
    except HTTPError as error:
        raise ValueError(f"{method} {path}: HTTP {error.code} {error.read().decode(errors='replace')}") from error


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def confirm_dev():
    dmi = UUID(Path("/sys/class/dmi/id/product_uuid").read_text().strip())
    if DEV not in (dmi, UUID(bytes_le=dmi.bytes)):
        raise ValueError("This command is limited to GNS3 VM GOOSE Dev.")


def ovs(*args):
    return run("ovs-vsctl", "--timeout=5", *args).strip()


def ovs_names():
    return sorted({name.strip('"') for table in ("Bridge", "Port", "Interface")
                   for name in ovs("--bare", "--columns=name", "list", table).splitlines()})


def project_api(deployment, method, path="", data=None):
    return api(method, "projects/" + deployment["project_id"] + path, data)


def confirm_project(deployment):
    project = project_api(deployment, "GET")
    project_id = str(UUID(deployment["project_id"]))
    path = Path(project["path"]).resolve()
    if (project["name"] != NAME or project_id != project["project_id"] or deployment["name"] != NAME
            or path != GUEST_PROJECTS / project_id):
        raise ValueError("Wrong project or unexpected GNS3 project directory.")
    return project


def prepare_network(plan, project_id):
    for network in plan["networks"].values():
        bridge = network["bridge"]
        taps = set(network["ports"].values())
        known = ovs("--if-exists", "get", "Bridge", bridge, f"external_ids:{OWNER}").strip('"')
        if known and known != project_id:
            raise ValueError(f"{bridge}: owner changed.")
        if not known:
            ovs("add-br", bridge, "--", "set", "Bridge", bridge, f"external_ids:{OWNER}={project_id}",
                "fail_mode=standalone", "stp_enable=false", "rstp_enable=false")
        ports = set(ovs("list-ports", bridge).splitlines())
        if not ports <= taps:
            raise ValueError(f"{bridge}: contains unplanned ports.")
        run("ip", "link", "set", "dev", bridge, "up")
        for tap in sorted(taps):
            for table in ("Port", "Interface"):
                owner = ovs("--if-exists", "get", table, tap, f"external_ids:{OWNER}").strip('"')
                if owner and owner != project_id:
                    raise ValueError(f"{table} {tap}: owner changed.")
            interface = Path("/sys/class/net") / tap
            if interface.exists():
                if tap not in ports or (interface / "ifalias").read_text().strip() != project_id:
                    raise ValueError(f"{tap}: Linux interface does not belong to the deployed project.")
            else:
                run("ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", "gns3")
                run("ip", "link", "set", "dev", tap, "alias", project_id)
            ovs("--may-exist", "add-port", bridge, tap, "--", "set", "Port", tap,
                "other_config:priority-tags=if-nonzero", f"external_ids:{OWNER}={project_id}",
                "--", "set", "Interface", tap, f"external_ids:{OWNER}={project_id}")
            run("ip", "link", "set", "dev", tap, "up")


def node_volume(project, node):
    base = Path(project["path"]) / "project-files/docker"
    dirname = (base / str(UUID(node["node_id"]))).resolve(strict=True)
    if dirname.parent != base.resolve() or dirname.name != node["node_id"]:
        raise ValueError(f"{node['name']}: unexpected Docker node directory {dirname}.")
    volume = dirname / VOLUME.lstrip("/")
    volume.mkdir(parents=True, exist_ok=True)
    return volume


def configure_node(project, node, config):
    volume = node_volume(project, node)
    (volume / "device.json").write_bytes(config)
    (volume / "start.sh").write_text(START, encoding="utf-8")
    logs = volume / "logs"
    logs.mkdir(exist_ok=True)
    for path in (volume, volume / "device.json", volume / "start.sh", logs):
        run("chown", "gns3:gns3", path)


def save_plan(project, plan, deployment):
    state = Path(project["path"]) / "goose-prp-deployment.json"
    write_json(state, deployment)
    write_json(state.with_name("goose-prp-plan.json"), plan)
    run("chown", "gns3:gns3", state, state.with_name("goose-prp-plan.json"))


def deploy(output, image, resume):
    template = load_json(TEMPLATE)
    plan = gns3_plan(template, NAME, image, "local")
    profile = application_project(template, load_json(APP_PROJECT), NAME)
    files = expected_files(profile)
    image_id = run("docker", "image", "inspect", "--format", "{{.Id}}", image).strip()
    if resume:
        deployment = read_json(output)
        if deployment["stage"] != "provisioning" or deployment["image_id"] != image_id or deployment["image"] != image:
            raise ValueError("Resume requires an interrupted deployment and the same local image.")
        project = confirm_project(deployment)
        deployment["networks"] = plan["networks"]
    else:
        inventory = {"projects": api("GET", "projects"), "linux_links": json.loads(run("ip", "-j", "link", "show")),
                     "ovs_names": ovs_names()}
        check_new(plan, inventory)
        if output.exists():
            raise ValueError(f"Deployment receipt already exists: {output}")
        body = {**plan["project"], "auto_close": False, "show_interface_labels": True}
        project = api("POST", "projects", body)
        deployment = {"name": NAME, "project_id": project["project_id"], "nodes": {},
                      "links": {"A": {}, "B": {}}, "networks": plan["networks"], "image": image,
                      "image_id": image_id, "configuration_sha256": {}, "stage": "provisioning"}
        output.parent.mkdir(parents=True, exist_ok=True)
        write_json(output, deployment)
        confirm_project(deployment)
        print(f"Created dedicated project {deployment['project_id']}", flush=True)
    save_plan(project, plan, deployment)
    prepare_network(plan, deployment["project_id"])
    existing = {node["name"]: node for node in project_api(deployment, "GET", "/nodes")}
    assigned = {}
    for original in plan["nodes"]:
        settings = dict(original)
        name = settings["name"]
        if settings["node_type"] == "docker":
            settings["properties"] = {**settings["properties"], "extra_volumes": [VOLUME],
                                      "start_command": f"/bin/sh {VOLUME}/start.sh"}
        node = existing.pop(name, None)
        if node is None and resume and settings["node_type"] == "cloud":
            old = existing.pop(name.replace("-", ""), None)
            if old is not None:
                expected_ports = {row["interface"] for row in settings["properties"]["ports_mapping"]}
                actual_ports = {row["interface"] for row in old["properties"]["ports_mapping"]}
                if actual_ports != expected_ports:
                    raise ValueError(f"{name}: cannot match previous Cloud node.")
                node = project_api(deployment, "PUT", f"/nodes/{old['node_id']}", {"name": name})
        if node is None:
            node = project_api(deployment, "POST", "/nodes", settings)
        if node["name"] != name or node["node_type"] != settings["node_type"]:
            raise ValueError(f"{name}: GNS3 created a different node.")
        assigned[name] = node["node_id"]
        deployment["nodes"].update(assigned)
        if settings["node_type"] == "docker":
            config = files[name + ".json"]
            configure_node(project, node, config)
            deployment["configuration_sha256"][name] = sha256(config).hexdigest()
        write_json(output, deployment)
    if existing:
        raise ValueError("The partly created project has nodes outside the PRP plan.")
    deployment["nodes"] = assigned
    existing_links = {link_key(link, "node_id"): link for link in project_api(deployment, "GET", "/links")}
    for planned in plan["links"]:
        ends = [{**{key: value for key, value in end.items() if key != "node"},
                 "node_id": deployment["nodes"][end["node"]]} for end in planned["nodes"]]
        body = {"nodes": ends}
        link = existing_links.pop(link_key(body, "node_id"), None) or project_api(deployment, "POST", "/links", body)
        device = planned["nodes"][0]
        lane = "AB"[device["adapter_number"]]
        deployment["links"][lane][device["node"]] = link["link_id"]
        write_json(output, deployment)
    if existing_links:
        raise ValueError("The partly created project has links outside the PRP plan.")
    deployment["stage"] = "created"
    write_json(output, deployment)
    save_plan(project, plan, deployment)
    start(output, deployment)


def observed_containers(deployment):
    nodes = project_api(deployment, "GET", "/nodes")
    attached = [node for node in nodes if node["node_type"] == "docker"]
    actual = {node["name"]: node["node_id"] for node in attached}
    expected = {name: identity for name, identity in deployment["nodes"].items() if name in deployment["links"]["A"]}
    if actual != expected:
        raise ValueError("Docker nodes of the project differ from the deployment receipt.")
    result = {}
    for node in attached:
        name = node["name"]
        identity = node["properties"]["container_id"]
        fields = json.loads(run("docker", "inspect", identity))[0]
        if (fields["Name"] != f"/GNS3.{name}.{deployment['project_id']}" or fields["Image"] != deployment["image_id"]
                or node["status"] != "started" or not fields["State"]["Running"]):
            raise ValueError(f"{name}: GNS3 and Docker do not confirm the running project container.")
        result[name] = {"container": fields["Id"], "pid": fields["State"]["Pid"]}
    return result


def snapshot(deployment, plan, project):
    devices = observed_containers(deployment)
    nodes = project_api(deployment, "GET", "/nodes")
    data = {"project": project, "nodes": nodes, "links": project_api(deployment, "GET", "/links"),
            "bridge_parents": {}, "bridge_ports": {}, "ovs_ofports": {}, "device_links": {}, "device_configs": {}}
    for lane in plan["networks"].values():
        bridge = lane["bridge"]
        data["bridge_parents"][bridge] = ovs("br-to-parent", bridge)
        data["bridge_ports"][bridge] = ovs("list-ports", bridge).splitlines()
        for port in lane["ports"].values():
            data["ovs_ofports"][port] = int(ovs("get", "Interface", port, "ofport"))
    for name, device in devices.items():
        cid = device["container"]
        data["device_links"][name] = json.loads(run("nsenter", "-t", device["pid"], "-n", "ip", "-j", "-d", "link", "show"))
        config = run("docker", "exec", cid, "cat", VOLUME + "/device.json", text=False)
        if sha256(config).hexdigest() != deployment["configuration_sha256"][name]:
            raise ValueError(f"{name}: unexpected application configuration.")
        data["device_configs"][name] = json.loads(config)
        command = run("docker", "exec", cid, "cat", "/proc/1/cmdline", text=False)
        if b"/usr/local/bin/goose-device\0" not in command:
            processes = run("docker", "top", cid, "-eo", "args")
            if "/usr/local/bin/goose-device --config /opt/goose-prp/device.json" not in processes:
                raise ValueError(f"{name}: application process is not running.")
    return data


def start(output, deployment):
    project = confirm_project(deployment)
    plan = read_json(Path(project["path"]) / "goose-prp-plan.json")
    prepare_network(plan, deployment["project_id"])
    if project["status"] == "closed":
        project_api(deployment, "POST", "/open", {})
        project = confirm_project(deployment)
    project_api(deployment, "POST", "/nodes/start", {})
    until = time.monotonic() + 20
    while True:
        try:
            data = snapshot(deployment, plan, project)
            verify_gns3(plan, data)
            verify_linux(plan, data)
        except (ValueError, subprocess.SubprocessError):
            if time.monotonic() >= until:
                raise
            time.sleep(0.4)
        else:
            break
    deployment["stage"] = "running"
    write_json(output, deployment)
    write_json(output.with_name("snapshot.json"), data)
    save_plan(project, plan, deployment)
    print(f"PRP preflight verified for {deployment['project_id']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("deploy")
    create.add_argument("--image", required=True)
    create.add_argument("--output", required=True, type=Path)
    create.add_argument("--resume", action="store_true")
    existing = commands.add_parser("start")
    existing.add_argument("--deployment", required=True, type=Path)
    args = parser.parse_args()
    try:
        confirm_dev()
        if args.command == "deploy":
            deploy(args.output, args.image, args.resume)
        else:
            start(args.deployment, read_json(args.deployment))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP_GNS3_ERROR: {error}\n")


if __name__ == "__main__":
    main()
