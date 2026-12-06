"""Render and preflight a dedicated GNS3 PRP topology from local JSON."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID

from config_core import load_json, validate


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "configs/topologies/prp-1kc-3uso.json"
APP_PROJECT = ROOT / "configs/project-demo-3uso.json"
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
IFNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}")
LANES = ("A", "B")


def require(valid, detail):
    if not valid:
        raise ValueError(detail)


def topology_devices(template):
    return (template["publisher"], *template["subscribers"])


def validate_template(template):
    require(type(template["version"]) is int and template["version"] == 1,
            "Неподдерживаемая версия шаблона PRP.")
    require(isinstance(template["subscribers"], list) and 1 <= len(template["subscribers"]) <= 3,
            "Шаблон PRP должен задавать от одного до трёх УСО.")
    identities = (template["topology_id"], template["publication"], *topology_devices(template))
    require(all(ID.fullmatch(value) for value in identities), "Некорректный идентификатор в шаблоне PRP.")
    devices = topology_devices(template)
    require(len(set(devices)) == len(devices), "Идентификаторы КЦ и УСО должны быть уникальны.")
    lanes = template["lanes"]
    require(set(lanes) == set(LANES), "Шаблон PRP должен задавать независимые LAN A и LAN B.")
    require([lanes[lane]["adapter"] for lane in LANES] == [0, 1]
            and all(type(lanes[lane]["adapter"]) is int for lane in LANES)
            and [lanes[lane]["interface"] for lane in LANES] == ["eth0", "eth1"],
            "GNS3 Docker сопоставляет LAN A с eth0, LAN B с eth1.")
    switches = [lanes[lane]["switch"] for lane in LANES]
    require(all(isinstance(name, str) and name.strip() for name in switches)
            and len(set((*switches, *devices))) == len(devices) + 2,
            "Названия двух Cloud и устройств должны различаться.")
    logical = template["logical_interface"]
    require(IFNAME.fullmatch(logical) and logical not in {"lo", "eth0", "eth1"},
            "Логический интерфейс PRP должен отличаться от loopback и физических интерфейсов.")


def gns3_plan(template, project_name, image, compute_id):
    validate_template(template)
    require(ID.fullmatch(project_name) and project_name.startswith("goose-prp-"),
            "Имя выделенного проекта должно начинаться с goose-prp-.")
    require(image and image.strip() and compute_id and compute_id.strip(),
            "Укажите Docker-образ и вычислитель GNS3.")
    devices = topology_devices(template)
    suffix = sha256(project_name.encode()).hexdigest()[:8]
    networks, nodes, links = {}, [], []
    for lane in LANES:
        spec = template["lanes"][lane]
        switch = spec["switch"]
        ports = []
        marker = lane.lower()
        for number, device in enumerate(devices):
            tap = f"tap-{suffix}{marker}{number}"
            ports.append({"name": tap, "interface": tap, "type": "tap", "port_number": number})
            links.append({"nodes": [
                {"node": device, "adapter_number": spec["adapter"], "port_number": 0},
                {"node": switch, "adapter_number": 0, "port_number": number},
            ]})
        networks[lane] = {"bridge": f"br-prp{marker}{suffix}", "node": switch,
                          "ports": {device: row["interface"] for device, row in zip(devices, ports)}}
        nodes.append({"name": switch, "node_type": "cloud", "compute_id": compute_id,
                      "symbol": ":/symbols/classic/ethernet_switch.svg",
                      "x": -330 if lane == "A" else 330, "y": 0,
                      "properties": {"ports_mapping": ports}})
    for number, device in enumerate(devices):
        nodes.append({"name": device, "node_type": "docker", "compute_id": compute_id,
                      "x": 0, "y": 155 * number - 240, "console_type": "telnet",
                      "properties": {"image": image, "adapters": 2, "start_command": "/bin/bash"}})
    logical = template["logical_interface"]
    return {"version": 1, "topology_id": template["topology_id"], "project": {"name": project_name},
            "transport": "gns3-cloud-tap", "publication": template["publication"],
            "networks": networks, "nodes": nodes, "links": links,
            "device_setup": {
                "devices": list(devices), "interface": logical,
                "commands": [
                    ["ip", "link", "add", "name", logical, "type", "hsr",
                     "slave1", "eth0", "slave2", "eth1", "proto", "1"],
                    ["ip", "link", "set", "dev", logical, "up"],
                ],
            }}


def application_project(template, project, project_name):
    require(not (errors := validate(project)), "Исходный профиль устройств: " + "; ".join(errors))
    required = set(topology_devices(template))
    devices = [dict(device, interface=template["logical_interface"]) for device in project["devices"]
               if device["device_id"] in required]
    require({device["device_id"] for device in devices} == required,
            "Исходный профиль должен содержать все устройства шаблона.")
    publication = template["publication"]
    for device in devices:
        is_publisher = device["device_id"] == template["publisher"]
        role = "kc" if is_publisher else "uso"
        require(device["role"] == role
                and device["publications"] == ([publication] if is_publisher else [])
                and device["subscriptions"] == ([] if is_publisher else [publication]),
                f"{device['device_id']}: роль, публикация или подписка не соответствует шаблону.")
    streams = [stream for stream in project["streams"] if stream["stream_id"] == publication]
    result = dict(project, project_id=project_name, devices=devices, streams=streams)
    require(not (errors := validate(result)), "Профиль устройств PRP: " + "; ".join(errors))
    return result


def check_new(plan, snapshot):
    """Reject GNS3 or host name collisions before preparing a fresh project."""
    projects, linux_links, ovs_names = (snapshot[key] for key in ("projects", "linux_links", "ovs_names"))
    require(all(isinstance(rows, list) for rows in (projects, linux_links, ovs_names))
            and all(isinstance(name, str) for name in ovs_names),
            "Инвентарь должен содержать списки projects, linux_links и ovs_names.")
    project_name = plan["project"]["name"]
    require(all(project["name"] != project_name for project in projects),
            f"Проект {project_name} уже существует.")
    assigned = {interface["ifname"] for interface in linux_links} | set(ovs_names)
    planned = {name for network in plan["networks"].values()
               for name in (network["bridge"], *network["ports"].values())}
    conflicts = sorted(planned & assigned)
    require(not conflicts, "Имена уже заняты в Linux или OVS: " + ", ".join(conflicts))


def link_key(link, node_field):
    ends = link["nodes"]
    require(len(ends) == 2, "У линии GNS3 должно быть ровно два конца.")
    return frozenset((end[node_field], end["adapter_number"], end["port_number"]) for end in ends)


def verify_gns3(plan, snapshot):
    project = snapshot["project"]
    require(project["name"] == plan["project"]["name"], "Снимок снят с другого проекта GNS3.")
    project_id = UUID(project["project_id"])
    nodes = {node["name"]: node for node in snapshot["nodes"]}
    require(len(nodes) == len(snapshot["nodes"]) and nodes.keys() == {node["name"] for node in plan["nodes"]},
            "Состав узлов или имена проекта GNS3 не совпали с планом.")
    ids = {name: str(UUID(node["node_id"])) for name, node in nodes.items()}
    require(len(set(ids.values())) == len(nodes), "В снимке повторяются идентификаторы узлов GNS3.")
    for expected in plan["nodes"]:
        name = expected["name"]
        actual = nodes[name]
        require(actual["node_type"] == expected["node_type"] and actual["compute_id"] == expected["compute_id"]
                and UUID(actual["project_id"]) == project_id, f"{name}: неверный тип, вычислитель или проект узла GNS3.")
        properties = actual["properties"]
        if expected["node_type"] == "cloud":
            mappings = {(row["interface"], row["port_number"], row["type"]) for row in properties["ports_mapping"]}
            switch_ports = {(row["interface"], row["port_number"], row["type"])
                            for row in expected["properties"]["ports_mapping"]}
            require(mappings == switch_ports and len(mappings) == len(properties["ports_mapping"]),
                    f"{name}: фактическая привязка Cloud к TAP отличается от плана.")
        else:
            require(properties["adapters"] == 2 and properties["image"] == expected["properties"]["image"],
                    f"{name}: нужны два адаптера и запланированный Docker-образ.")
            require(actual["status"] == "started", f"{name}: узел GNS3 ещё не запущен.")
    expected_links = {link_key(link, "node") for link in plan["links"]}
    require(all(UUID(link["project_id"]) == project_id and not link.get("suspend") for link in snapshot["links"]),
            "В снимке GNS3 есть отключённая линия или линия другого проекта.")
    actual_links = {frozenset((str(UUID(node)), adapter, port) for node, adapter, port in link_key(link, "node_id"))
                    for link in snapshot["links"]}
    bound_links = {frozenset((ids[node], adapter, port) for node, adapter, port in link) for link in expected_links}
    require(actual_links == bound_links and len(actual_links) == len(snapshot["links"]),
            "Линии GNS3 не совпали с планом, проверьте адаптеры и отсутствие перемычки между LAN A и B.")
    return str(project_id)


def verify_linux(plan, snapshot):
    for network in plan["networks"].values():
        bridge = network["bridge"]
        actual = snapshot["bridge_ports"][bridge]
        require(snapshot["bridge_parents"][bridge] == bridge and sorted(actual) == sorted(network["ports"].values()),
                f"{bridge}: требуется отдельный мост OVS с составом портов из плана.")
        ofports = [snapshot["ovs_ofports"][port] for port in actual]
        require(all(type(port) is int and port > 0 for port in ofports) and len(set(ofports)) == len(ofports),
                f"{bridge}: не все TAP получили рабочий номер порта OpenFlow.")
    logical = plan["device_setup"]["interface"]
    for device in plan["device_setup"]["devices"]:
        rows = snapshot["device_links"][device]
        links = {row["ifname"]: row for row in rows}
        require(len(links) == len(rows) and {"eth0", "eth1", logical} <= links.keys(),
                f"{device}: отсутствуют физический или логический интерфейс в Linux.")
        for physical in ("eth0", "eth1"):
            require({"UP", "LOWER_UP"} <= set(links[physical]["flags"]),
                    f"{device}: исходная линия {physical} без carrier.")
        interface = links[logical]
        info = interface.get("linkinfo", {})
        data = info.get("info_data", {})
        require(info.get("info_kind") == "hsr" and data.get("proto") == 1
                and data.get("slave1") == "eth0" and data.get("slave2") == "eth1"
                and not data.get("interlink") and "UP" in interface["flags"],
                f"{device}: Linux не подтвердил активный PRP {logical} с eth0 и eth1.")
        config = snapshot["device_configs"][device]["device"]
        require(config["device_id"] == device and config["interface"] == logical,
                f"{device}: конфигурация приложения должна использовать {logical}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=TEMPLATE)
    parser.add_argument("--project-name", default="goose-prp-1kc-3uso")
    parser.add_argument("--image")
    parser.add_argument("--compute-id", default="local")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--application-project", type=Path, nargs="?", const=APP_PROJECT, metavar="PROJECT_JSON",
                       help="print the application profile for the selected GOOSE devices")
    modes.add_argument("--check-new", type=Path, metavar="INVENTORY_JSON",
                       help="check a fresh host/project inventory before printing the plan")
    modes.add_argument("--verify", type=Path, metavar="SNAPSHOT_JSON",
                       help="check observed GNS3 links, OVS ports, Linux PRP and GOOSE interface bindings")
    args = parser.parse_args()
    try:
        template = load_json(args.template)
        image = args.image or ("goose-device:" + (ROOT / "VERSION").read_text().strip())
        plan = gns3_plan(template, args.project_name, image, args.compute_id)
        if args.application_project:
            result = application_project(template, load_json(args.application_project), args.project_name)
        elif args.verify:
            snapshot = load_json(args.verify)
            project_id = verify_gns3(plan, snapshot)
            verify_linux(plan, snapshot)
            result = {"passed": True, "project_id": project_id, "transport": plan["transport"],
                      "devices": len(plan["device_setup"]["devices"]), "links": len(plan["links"])}
        else:
            if args.check_new:
                check_new(plan, load_json(args.check_new))
            result = dict(plan, fresh_names_verified=args.check_new is not None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, AttributeError, KeyError, ValueError, TypeError) as error:
        parser.exit(1, f"PRP_TOPOLOGY_ERROR: {error}\n")


if __name__ == "__main__":
    main()
