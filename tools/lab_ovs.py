"""Read and update the OVS bridge used by the isolated lab project."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re

from live_link_probe import remote_run


MODES = {"access", "trunk", "native-tagged", "native-untagged"}
PRIORITY_TAGS = {"never", "if-nonzero", "always"}
MIRROR_NAME = "goose-panel"
MIRROR_OWNER = "gns3-lab-panel"
TAP_NAME = re.compile(r"tap-[a-z0-9][a-z0-9_-]{0,10}")


def ovs(*args):
    return remote_run(["sudo", "-n", "ovs-vsctl", "--timeout=5", *args])


@contextmanager
def bridge_lock(bridge):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", bridge):
        raise ValueError("Некорректное имя моста OVS.")
    from fcntl import LOCK_EX, LOCK_NB, flock

    path = f"/tmp/goose-lab-qos-{bridge}.lock"
    # Linux flock on the local filesystem needs no writes. Open an existing
    # inode without O_CREAT so a root CLI can share the panel user's /tmp lock.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            fd = os.open(path, flags)
    with os.fdopen(fd, "r") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"{bridge}: дождитесь окончания прогона или настройки моста OVS.") from None
        yield


def ensure_tap(bridge, name):
    if not TAP_NAME.fullmatch(name):
        raise ValueError("Имя TAP должно начинаться с tap- и содержать до 15 символов.")
    iface = Path("/sys/class/net") / name
    members = set(ovs("list-ports", bridge).splitlines())
    if not iface.exists():
        remote_run(["sudo", "-n", "ip", "tuntap", "add", "dev", name, "mode", "tap", "user", str(os.getuid())])
    elif not (iface / "tun_flags").is_file():
        raise ValueError(f"{name}: существующий интерфейс не является TAP.")
    if name not in members:
        if (iface / "master").exists():
            raise ValueError(f"{name}: интерфейс принадлежит другому мосту.")
        ovs("--may-exist", "add-port", bridge, name)
    remote_run(["sudo", "-n", "ip", "link", "set", "dev", name, "up"])


def remove_tap(bridge, name):
    iface = Path("/sys/class/net") / name
    if iface.exists() and not (iface / "tun_flags").is_file():
        raise ValueError(f"{name}: существующий интерфейс не является TAP.")
    port_exists = ovs("--if-exists", "get", "Port", name, "_uuid").strip()
    if (port_exists and ovs("port-to-br", name).strip() != bridge
            or not port_exists and (iface / "master").exists()):
        raise ValueError(f"{name}: TAP принадлежит другому мосту.")
    ovs("--if-exists", "del-port", bridge, name)
    if iface.exists():
        remote_run(["sudo", "-n", "ip", "tuntap", "del", "dev", name, "mode", "tap"])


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
        "Port", ("_uuid", "name", "tag", "trunks", "vlan_mode", "interfaces", "other_config"),
        members(bridge["ports"]))
        if row["name"] != name}
    interfaces = {row["_uuid"]: row for row in rows(
        "Interface", ("_uuid", "ingress_policing_rate", "ingress_policing_burst"),
        sorted({identifier for port in ports.values() for identifier in members(port["interfaces"])}))}
    mirrors = rows("Mirror", ("_uuid", "name", "external_ids", "select_all", "select_src_port",
                               "select_dst_port", "output_port"),
                   members(bridge["mirrors"]))
    owned = [row for row in mirrors if row["name"] == MIRROR_NAME and row["external_ids"].get("owner") == MIRROR_OWNER]
    if len(owned) > 1:
        raise ValueError("На мосту несколько зеркал с идентификатором панели.")
    mirror = owned[0] if owned else None
    port_names = {row["_uuid"]: key for key, row in ports.items()}
    setting = None
    if mirror:
        output = port_names.get(optional(mirror["output_port"]))
        ingress = sorted(port_names[ref] for ref in members(mirror["select_src_port"]) if ref in port_names)
        egress = sorted(port_names[ref] for ref in members(mirror["select_dst_port"]) if ref in port_names)
        if output and mirror["select_all"]:
            ingress = egress = sorted(set(ports) - {output})
        if output and (ingress or egress):
            setting = {"output": output, "ingress": ingress, "egress": egress}
    config = {"ports": {}, "mirror": setting}
    for port_name, port in ports.items():
        tag = optional(port["tag"])
        mode = optional(port["vlan_mode"]) or ("access" if tag is not None else "trunk")
        group = members(port["interfaces"])
        iface = interfaces.get(group[0]) if len(group) == 1 else None
        config["ports"][port_name] = {
            "mode": mode, "tag": tag, "trunks": sorted(members(port["trunks"])),
            "priority_tags": port["other_config"].get("priority-tags", "never"),
            "rate": iface["ingress_policing_rate"] if iface else None,
            "burst": iface["ingress_policing_burst"] if iface else None,
        }
    identity = (bridge["_uuid"], sorted(members(bridge["ports"])), sorted(members(bridge["mirrors"])),
                sorted((row["_uuid"], optional(row["output_port"]), row["select_all"]) for row in mirrors), config)
    revision = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return Snapshot(bridge, ports, interfaces, mirrors, mirror, config, revision)


def mirror_directions(mirror):
    if isinstance(mirror, dict) and set(mirror) == {"output", "sources"}:
        return {"output": mirror["output"], "ingress": mirror["sources"], "egress": mirror["sources"]}
    return mirror


def validate_config(config, current):
    if not isinstance(config, dict) or set(config) != {"ports", "mirror"} or not isinstance(config["ports"], dict):
        return ["Ожидаются параметры портов и зеркалирования."]
    if set(config["ports"]) != set(current["ports"]):
        return ["Состав портов OVS изменился. Обновите конфигурацию."]
    for name, port in config["ports"].items():
        before = current["ports"][name]
        if port == before:
            continue
        if not isinstance(port, dict) or set(port) not in (set(before), set(before) - {"priority_tags"}):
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
        priority_tags = port.get("priority_tags", before.get("priority_tags", "never"))
        if not isinstance(priority_tags, str) or priority_tags not in PRIORITY_TAGS:
            return [f"{name}: выберите режим вывода priority-tagged кадров."]
        for key in ("rate", "burst"):
            value = port[key]
            if before[key] is None and value is None:
                continue
            if before[key] is None or type(value) is not int or not 0 <= value <= 2147483647:
                return [f"{name}: недопустимый параметр входного ограничения."]
    mirror = mirror_directions(config["mirror"])
    if mirror is not None:
        if not isinstance(mirror, dict) or set(mirror) != {"output", "ingress", "egress"}:
            return ["Укажите выходной порт и направления зеркалирования."]
        output = mirror["output"]
        if not isinstance(output, str) or output not in config["ports"]:
            return ["Выберите порт назначения."]
        for ports in (mirror["ingress"], mirror["egress"]):
            if not isinstance(ports, list) or any(not isinstance(name, str) or name == output
                    or name not in config["ports"] for name in ports) or len(set(ports)) != len(ports):
                return ["Порты наблюдения должны быть уникальны для каждого направления и отличаться от назначения."]
        if not (mirror["ingress"] or mirror["egress"]):
            return ["Выберите хотя бы один порт и направление зеркалирования."]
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
        if port.get("priority_tags", before["priority_tags"]) != before["priority_tags"]:
            other = record["other_config"]
            current = ",".join(f"{json.dumps(key)}={json.dumps(value)}" for key, value in sorted(other.items()))
            changes.extend(("--", "wait-until", "Port", record["_uuid"], "other_config={" + current + "}",
                            "--", "set", "Port", record["_uuid"], f"other_config:priority-tags={port['priority_tags']}"))
        if any(port[key] != before[key] for key in ("rate", "burst")):
            iface = optional(record["interfaces"])
            changes.extend(("--", "wait-until", "Interface", iface,
                            f"ingress_policing_rate={before['rate']}", f"ingress_policing_burst={before['burst']}",
                            "--", "set", "Interface", iface,
                            f"ingress_policing_rate={port['rate']}", f"ingress_policing_burst={port['burst']}"))
    target = mirror_directions(desired["mirror"])
    current = snapshot.mirror
    bridge = snapshot.bridge["_uuid"]
    if target:
        output = snapshot.ports[target["output"]]["_uuid"]
        if any(optional(row["output_port"]) == output for row in snapshot.mirrors if row is not current):
            raise ValueError("Порт назначения уже занят другим зеркалом.")
    if target != snapshot.config["mirror"] or (current and (target is None or current["select_all"])):
        if current:
            changes.extend(("--", "wait-until", "Mirror", current["_uuid"],
                            "select_all=" + str(current["select_all"]).lower(),
                            "select_src_port=" + as_set(members(current["select_src_port"])),
                            "select_dst_port=" + as_set(members(current["select_dst_port"])),
                            "output_port=" + as_set(members(current["output_port"]))))
        if target:
            ingress = as_set(snapshot.ports[name]["_uuid"] for name in target["ingress"])
            egress = as_set(snapshot.ports[name]["_uuid"] for name in target["egress"])
            settings = ("select_all=false", "select_src_port=" + ingress, "select_dst_port=" + egress,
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
