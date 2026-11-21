"""Read and update the OVS bridge used by the isolated lab project."""

from dataclasses import dataclass
import hashlib
import json

from live_link_probe import remote_run


MODES = {"access", "trunk", "native-tagged", "native-untagged"}
MIRROR_NAME = "goose-panel"
MIRROR_OWNER = "gns3-lab-panel"


def ovs(*args):
    return remote_run(["sudo", "-n", "ovs-vsctl", "--timeout=5", *args])


def decode(value):
    if isinstance(value, list) and len(value) == 2:
        kind, body = value
        if kind == "uuid":
            return body
        if kind == "set":
            return [decode(item) for item in body]
        if kind == "map":
            return {decode(key): decode(item) for key, item in body}
    return value


def members(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def optional(value):
    return next(iter(members(value)), None)


def rows(table, columns, ids):
    if not ids:
        return []
    raw = json.loads(ovs("--format=json", "--columns=" + ",".join(columns), "list", table, *ids))
    return [{key: decode(value) for key, value in zip(raw["headings"], row)} for row in raw["data"]]


@dataclass
class Snapshot:
    bridge: dict
    ports: dict
    interfaces: dict
    mirrors: list
    mirror: dict | None
    config: dict
    revision: str


def read_bridge(name):
    bridge = rows("Bridge", ("_uuid", "ports", "mirrors"), [name])[0]
    ports = {row["name"]: row for row in rows(
        "Port", ("_uuid", "name", "tag", "trunks", "vlan_mode", "interfaces"), members(bridge["ports"]))
        if row["name"] != name}
    interfaces = {row["_uuid"]: row for row in rows(
        "Interface", ("_uuid", "ingress_policing_rate", "ingress_policing_burst"),
        sorted({identifier for port in ports.values() for identifier in members(port["interfaces"])}))}
    mirrors = rows("Mirror", ("_uuid", "name", "external_ids", "select_src_port", "select_dst_port", "output_port"),
                   members(bridge["mirrors"]))
    owned = [row for row in mirrors if row["name"] == MIRROR_NAME and row["external_ids"].get("owner") == MIRROR_OWNER]
    if len(owned) > 1:
        raise ValueError("На мосту несколько зеркал с идентификатором панели.")
    mirror = owned[0] if owned else None
    port_names = {row["_uuid"]: key for key, row in ports.items()}
    setting = None
    if mirror:
        output = port_names.get(optional(mirror["output_port"]))
        sources = sorted({port_names[ref] for key in ("select_src_port", "select_dst_port")
                          for ref in members(mirror[key]) if ref in port_names})
        if output and sources:
            setting = {"output": output, "sources": sources}
    config = {"ports": {}, "mirror": setting}
    for port_name, port in ports.items():
        tag = optional(port["tag"])
        mode = optional(port["vlan_mode"]) or ("access" if tag is not None else "trunk")
        group = members(port["interfaces"])
        iface = interfaces.get(group[0]) if len(group) == 1 else None
        config["ports"][port_name] = {
            "mode": mode, "tag": tag, "trunks": sorted(members(port["trunks"])),
            "rate": iface["ingress_policing_rate"] if iface else None,
            "burst": iface["ingress_policing_burst"] if iface else None,
        }
    identity = (bridge["_uuid"], sorted(members(bridge["ports"])), sorted(members(bridge["mirrors"])),
                sorted((row["_uuid"], optional(row["output_port"])) for row in mirrors), config)
    revision = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return Snapshot(bridge, ports, interfaces, mirrors, mirror, config, revision)


def validate_config(config, current):
    if not isinstance(config, dict) or set(config) != {"ports", "mirror"} or not isinstance(config["ports"], dict):
        return ["Ожидаются параметры портов и зеркалирования."]
    if set(config["ports"]) != set(current["ports"]):
        return ["Состав портов OVS изменился. Обновите конфигурацию."]
    for name, port in config["ports"].items():
        before = current["ports"][name]
        if port == before:
            continue
        if not isinstance(port, dict) or set(port) != set(before):
            return [f"{name}: неполная конфигурация порта."]
        mode, tag, trunks = port["mode"], port["tag"], port["trunks"]
        if not isinstance(mode, str) or mode not in MODES:
            return [f"{name}: неподдерживаемый режим VLAN."]
        if mode == "trunk" and tag is not None or mode != "trunk" and (type(tag) is not int or not 0 <= tag <= 4094):
            return [f"{name}: проверьте VID для выбранного режима."]
        if not isinstance(trunks, list) or any(type(vid) is not int or not 0 <= vid <= 4094 for vid in trunks) or len(set(trunks)) != len(trunks):
            return [f"{name}: список trunk должен содержать уникальные VID от 0 до 4094."]
        if mode == "access" and trunks:
            return [f"{name}: список trunk должен быть пустым в access."]
        for key in ("rate", "burst"):
            value = port[key]
            if before[key] is None and value is None:
                continue
            if before[key] is None or type(value) is not int or not 0 <= value <= 2147483647:
                return [f"{name}: недопустимый параметр входного ограничения."]
    mirror = config["mirror"]
    if mirror is not None:
        if not isinstance(mirror, dict) or set(mirror) != {"output", "sources"}:
            return ["Укажите выходной порт и порты-источники зеркалирования."]
        output, sources = mirror["output"], mirror["sources"]
        if not isinstance(output, str) or output not in config["ports"] or not isinstance(sources, list) or not sources:
            return ["Выберите порт назначения и хотя бы один порт-источник."]
        if any(not isinstance(name, str) or name == output or name not in config["ports"] for name in sources) or len(set(sources)) != len(sources):
            return ["Источники должны быть уникальны и отличаться от порта назначения."]
    return []


def as_set(values):
    return "[" + ",".join(map(str, values)) + "]"


def apply_bridge(snapshot, desired):
    changes = []
    for name, port in sorted(desired["ports"].items()):
        before = snapshot.config["ports"][name]
        record = snapshot.ports[name]
        if any(port[key] != before[key] for key in ("mode", "tag", "trunks")):
            changes.extend(("--", "wait-until", "Port", record["_uuid"],
                            "vlan_mode=" + as_set(members(record["vlan_mode"])),
                            "tag=" + as_set(members(record["tag"])), "trunks=" + as_set(members(record["trunks"])),
                            "--", "set", "Port", record["_uuid"], "vlan_mode=" + port["mode"],
                            "tag=" + as_set(members(port["tag"])), "trunks=" + as_set(port["trunks"])))
        if any(port[key] != before[key] for key in ("rate", "burst")):
            iface = optional(record["interfaces"])
            changes.extend(("--", "wait-until", "Interface", iface,
                            f"ingress_policing_rate={before['rate']}", f"ingress_policing_burst={before['burst']}",
                            "--", "set", "Interface", iface,
                            f"ingress_policing_rate={port['rate']}", f"ingress_policing_burst={port['burst']}"))
    target = desired["mirror"]
    current = snapshot.mirror
    bridge = snapshot.bridge["_uuid"]
    if target:
        output = snapshot.ports[target["output"]]["_uuid"]
        if any(optional(row["output_port"]) == output for row in snapshot.mirrors if row is not current):
            raise ValueError("Порт назначения уже занят другим зеркалом.")
    if target != snapshot.config["mirror"] or (target is None and current):
        if target:
            sources = as_set(snapshot.ports[name]["_uuid"] for name in target["sources"])
            settings = ("select_all=false", "select_src_port=" + sources, "select_dst_port=" + sources,
                        "output_port=" + output)
            if current:
                changes.extend(("--", "set", "Mirror", current["_uuid"], *settings))
            else:
                changes.extend(("--", "--id=@panel", "create", "Mirror", "name=" + MIRROR_NAME,
                                "external_ids:owner=" + MIRROR_OWNER, *settings,
                                "--", "add", "Bridge", bridge, "mirrors", "@panel"))
        else:
            changes.extend(("--", "remove", "Bridge", bridge, "mirrors", current["_uuid"]))
    if changes:
        ovs("--", "wait-until", "Bridge", bridge, "ports=" + as_set(members(snapshot.bridge["ports"])),
            "mirrors=" + as_set(members(snapshot.bridge["mirrors"])), *changes)
