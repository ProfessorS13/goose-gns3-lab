"""One-port Linux HTB/ETS driver for a TAP attached to a lab OVS bridge."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

from lab_ovs import TAP_NAME, as_set, members, optional, ovs, rows
from ovs_profiles import CISCO, CISCO_ID, effective


BACKEND = "tc-ets"
TAG = "goose-lab-tc-ets"
DEFAULT_BUFFER = 16384
DEFAULT_PCP = [1, 1, 2, 2, 0, 0, 3, 3]
QUANTUM = 1514
OFFLOAD_NAMES = {"rx": "rx-vlan-offload", "tx": "tx-vlan-offload"}
BASE_QDISCS = {"noqueue", "fq", "fq_codel", "pfifo_fast"}
PORT_KEYS = {"backend", "port", "limit_kbps", "priority_goose"}
OPTIONAL_KEYS = {"queue_limit_bytes", "pcp_to_queue", "profile_id", "media", "speed_mbps"}


def config_for(body):
    if not isinstance(body, dict) or not PORT_KEYS <= body.keys() or body.keys() - (PORT_KEYS | OPTIONAL_KEYS):
        raise ValueError("Ожидается конфигурация выходного порта Linux ETS.")
    config = dict(body)
    port, rate, priority = config["port"], config["limit_kbps"], config["priority_goose"]
    if (config["backend"] != BACKEND or not isinstance(port, str) or not TAP_NAME.fullmatch(port)
            or type(rate) is not int or rate not in range(0, 10_000_001) or rate == 1
            or type(priority) is not bool):
        raise ValueError("Проверьте TAP, скорость и режим приоритета Linux ETS.")
    if "profile_id" in config:
        media, speed = config.get("media"), config.get("speed_mbps")
        if (config["profile_id"] != CISCO_ID or not isinstance(media, str)
                or type(speed) is not int or speed not in CISCO["ports"].get(media, ())
                or (rate and not CISCO["min_rate_kbps"] <= rate <= speed * 1000)):
            raise ValueError("Лимит должен соответствовать выбранной паспортной скорости Cisco.")
    elif "media" in config or "speed_mbps" in config:
        raise ValueError("Скорости среды относятся к выбранной модели коммутатора.")
    size = config.setdefault("queue_limit_bytes", DEFAULT_BUFFER)
    pcp = config.setdefault("pcp_to_queue", DEFAULT_PCP.copy())
    if (type(size) is not int or not 2048 <= size <= 16777216 or not isinstance(pcp, list)
            or len(pcp) != 8 or any(type(value) is not int or not 0 <= value < 4 for value in pcp)):
        raise ValueError("Задайте буфер очереди и полную карту PCP на полосы 0–3.")
    return config


def read_label(row):
    raw = row["external_ids"].get(TAG)
    if raw is None:
        return None
    item = json.loads(raw)
    if (item["version"] != 1 or config_for(item["config"]) != item["config"]
            or item["config"]["port"] != row["name"] or not item["config"]["limit_kbps"]
            or item["buffer_source"] not in ("lab_assumption", "manual_override")
            or item["pcp_source"] not in ("lab_assumption", "manual_override")
            or set(item["original_offload"]) != OFFLOAD_NAMES.keys()
            or any(type(x) is not bool for x in item["original_offload"].values())):
        raise ValueError("Повреждена метка владельца очередей Linux ETS.")
    return item


def execute(args, *, privileged=False):
    command = ["sudo", "-n", *args] if privileged and os.geteuid() != 0 else args
    result = subprocess.run(command, capture_output=True, text=True, timeout=8)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"Команда {args[0]} завершилась с кодом {result.returncode}.")
    return result.stdout


def tc_rows(port, *words):
    return json.loads(execute(["tc", "-j", "-d", "-s", *words, "dev", port]))


def read_offload(port):
    found = {}
    raw = execute(["ethtool", "-k", port])
    for key, feature in OFFLOAD_NAMES.items():
        match = re.search(rf"^{feature}:\s*(on|off)(?:\s+(\[fixed\]))?", raw, re.M)
        if not match:
            raise ValueError(f"{port}: состояние {feature} по ethtool недоступно.")
        found[key] = {"enabled": match[1] == "on", "fixed": bool(match[2])}
    return found


def read_state(port):
    qdiscs = tc_rows(port, "qdisc", "show")
    filters = json.loads(execute(["tc", "-j", "-d", "filter", "show", "dev", port, "parent", "10:"])) if any(
        q["kind"] == "ets" and q["handle"] == "10:" for q in qdiscs) else []
    return {"qdiscs": qdiscs, "classes": tc_rows(port, "class", "show"), "filters": filters,
            "offload": read_offload(port)}


def base_tree(state):
    return all(row["kind"] in BASE_QDISCS and row["handle"] == "0:" for row in state["qdiscs"])


def filter_spec(config):
    specs = [(10 + i, "802.1Q", "flower", i, band) for i, band in enumerate(config["pcp_to_queue"])]
    return [*specs, (20, "0x88b8", "flower", None, 0), (30, "all", "matchall", None, 1)]


def kernel_filters(state):
    result = []
    for item in state["filters"]:
        if "options" not in item:
            continue
        options = item["options"]
        protocol = item["protocol"]
        if protocol in {"[35000]", "88b8", "0x88b8"}:
            protocol = "0x88b8"
        keys = options.get("keys", {})
        classid = options.get("classid", options.get("flowid", ""))
        allowed_keys = {"vlan_prio"} if protocol == "802.1Q" else {"eth_type"} if protocol == "0x88b8" else set()
        if (not options.get("skip_hw") or item.get("chain") != 0 or set(keys) != allowed_keys
                or (protocol == "0x88b8" and keys.get("eth_type") != "88b8")
                or not re.fullmatch(r"10:[1-4]", classid)):
            return None
        result.append((item["pref"], protocol, item["kind"], keys.get("vlan_prio"), int(classid[-1]) - 1))
    return sorted(result)


def tree_diff(config, state):
    result = []
    root = next((row for row in state["qdiscs"] if row.get("root")), {})
    htb = next((row for row in state["classes"] if row["handle"] == "1:1"), {})
    rate = config["limit_kbps"] * 125
    if (root.get("kind") != "htb" or root.get("handle") != "1:"
            or root.get("options", {}).get("default") not in ("0x1", 1)
            or htb.get("rate") != rate or htb.get("ceil") != rate):
        result.append("htb_rate")
    strict = int(config["priority_goose"])
    ets = next((row for row in state["qdiscs"] if row["handle"] == "10:"), {})
    q = ets.get("options", {})
    if (ets.get("kind") != "ets" or ets.get("parent") != "1:1" or q.get("bands") != 4
            or q.get("strict", 0) != strict or q.get("quanta") != [QUANTUM] * (4 - strict)):
        result.append("ets_scheduler")
    leaves = {row["parent"]: row.get("options", {}).get("limit") for row in state["qdiscs"]
              if row["kind"] == "bfifo"}
    if leaves != {f"10:{band}": config["queue_limit_bytes"] for band in range(1, 5)} or len(state["qdiscs"]) != 6:
        result.append("queue_limits")
    if kernel_filters(state) != filter_spec(config):
        result.append("classifier")
    if any(row["enabled"] for row in state["offload"].values()):
        result.append("vlan_offload")
    return result


def tc_command(port, *words):
    execute(["tc", *words[:2], "dev", port, *words[2:]], privileged=True)


def tree_commands(port, config):
    rate = f"{config['limit_kbps']}kbit"
    strict = int(config["priority_goose"])
    yield ("qdisc", "replace", "root", "handle", "1:", "htb", "default", "1")
    yield ("class", "replace", "parent", "1:", "classid", "1:1", "htb", "rate", rate, "ceil", rate)
    yield ("qdisc", "replace", "parent", "1:1", "handle", "10:", "ets", "bands", "4",
           "strict", str(strict), "quanta", *([str(QUANTUM)] * (4-strict)))
    for i in range(1, 5):
        yield ("qdisc", "replace", "parent", f"10:{i}", "handle", f"2{i}:", "bfifo",
               "limit", str(config["queue_limit_bytes"]))
    for pref, proto, kind, pcp, band in filter_spec(config):
        matcher = ("vlan_prio", str(pcp)) if pcp is not None else ()
        yield ("filter", "replace", "parent", "10:", "protocol", proto, "pref", str(pref),
               kind, "skip_hw", *matcher, "classid", f"10:{band+1}")


def set_offload(port, desired):
    current = read_offload(port)
    for key, value in desired.items():
        if current[key]["enabled"] != value:
            if current[key]["fixed"]:
                raise ValueError(f"{port}: {OFFLOAD_NAMES[key]} is fixed.")
            execute(["ethtool", "-K", port, key + "vlan", "on" if value else "off"], privileged=True)
    if any(read_offload(port)[key]["enabled"] != value for key, value in desired.items()):
        raise ValueError(f"{port}: VLAN offload readback differs from the request.")


def write_label(identifier, item):
    if item is None:
        ovs("remove", "Port", identifier, "external_ids", TAG)
    else:
        quoted = json.dumps(json.dumps(item, separators=(",", ":"), sort_keys=True))
        ovs("set", "Port", identifier, f"external_ids:{TAG}={quoted}")


def read_port_status(row, item):
    config = item["config"]
    state = read_state(row["name"])
    diff = tree_diff(config, state)
    if optional(row["qos"]):
        diff.append("ovsdb_qos_conflict")
    queues = []
    for q in sorted(state["qdiscs"], key=lambda i: i["handle"]):
        if q["kind"] != "bfifo" or not re.fullmatch(r"10:[1-4]", q.get("parent", "")):
            continue
        band = int(q["parent"][-1]) - 1
        queues.append({"id": band, "class": "goose" if band == 0 else "default" if band == 1 else "pcp",
                       "bytes": q.get("bytes"), "packets": q.get("packets"), "drops": q.get("drops"),
                       "errors": q.get("drops"), "backlog_bytes": q.get("backlog"), "limit_bytes": q["options"]["limit"]})
    htb = next((q for q in state["classes"] if q["class"] == "htb" and q["handle"] == "1:1"), {})
    ets = next((q["options"] for q in state["qdiscs"] if q["kind"] == "ets" and q["handle"] == "10:"), {})
    settings = {f"vlan_{key}_offload": effective(value["enabled"],
                "kernel_default" if value["fixed"] else "lab_assumption")
                for key, value in state["offload"].items()}
    if priority_tags := row.get("other_config", {}).get("priority-tags"):
        settings["ovs_priority_tags"] = effective(priority_tags, "observed_legacy")
    if not diff:
        settings.update(
            scheduler=effective(BACKEND, "lab_assumption"), rate_bps=effective(htb["rate"] * 8, "manual_override"),
            queues=effective(ets["bands"], "lab_assumption"),
            strict_bands=effective(ets.get("strict", 0), "manual_override"),
            queue_limit_bytes=effective(config["queue_limit_bytes"], item["buffer_source"]),
            pcp_to_queue=effective(config["pcp_to_queue"], item["pcp_source"]),
            ets_quanta_bytes=effective(ets["quanta"], "lab_assumption"),
            htb_burst_bytes=effective(htb["burst"], "kernel_default"),
            htb_quantum_bytes=effective(htb["quantum"], "kernel_default"))
    return {"backend": BACKEND, "verified": not diff, "classifier": "classifier" not in diff and not optional(row["qos"]),
            "queues": queues, "drift": diff, "effective": settings, "kernel": state}


def apply(bridge, row, body, *, preview, remove_legacy_classifier=False, legacy_classifier=None):
    config = config_for(body)
    port = config["port"]
    identifier = row["_uuid"]
    tun_flags = Path("/sys/class/net") / port / "tun_flags"
    if (row["name"] != port or len(members(row["interfaces"])) != 1 or not tun_flags.is_file()
            or int(tun_flags.read_text(), 0) & 3 != 2 or ovs("port-to-br", port).strip() != bridge):
        raise ValueError("Выбранный порт должен быть TAP в указанном тестовом мосту.")
    old = read_label(row)
    if old:
        for field in ("queue_limit_bytes", "pcp_to_queue"):
            if field not in body:
                config[field] = old["config"][field]
    before = read_state(port)
    previous_qos = optional(row["qos"])
    old_tree = old and not base_tree(before)
    if previous_qos and any(q.get("root") and q["handle"] != "0:" and q["kind"] not in {"htb", "hfsc"}
                            for q in before["qdiscs"]):
        raise ValueError("Дерево очередей на порту не соответствует конфликтующему OVSDB QoS.")
    if (not base_tree(before) and not previous_qos and
            (not old or any(q["handle"] == "1:" and q["kind"] != "htb" for q in before["qdiscs"])
             or not any(q.get("root") and q["handle"] == "1:" for q in before["qdiscs"]))):
        raise ValueError("На порту есть внешняя дисциплина очередей. Выберите выделенный тестовый TAP.")
    enabled = bool(config["limit_kbps"])
    if enabled and any(value["fixed"] and value["enabled"] for value in before["offload"].values()):
        raise ValueError(f"{port}: VLAN offload включён аппаратно и не отключается.")
    prior = {key: value["enabled"] for key, value in before["offload"].items()}
    original = old["original_offload"] if old else prior
    desired = ({"version": 1, "config": config, "original_offload": original,
                "buffer_source": ("manual_override" if "queue_limit_bytes" in body else "lab_assumption"),
                "pcp_source": ("manual_override" if "pcp_to_queue" in body else "lab_assumption")} if enabled else None)
    for field, key in (("queue_limit_bytes", "buffer_source"), ("pcp_to_queue", "pcp_source")):
        if old and desired and old["config"][field] == config[field] and field not in body:
            desired[key] = old[key]
    diff = []
    if previous_qos and enabled:
        diff.append({"operation": "detach_ovsdb_qos", "port": port, "old": previous_qos, "new": None})
    if old != desired:
        diff.append({"operation": "update_port_profile", "port": port,
                     "old": old["config"] if old else None, "new": config if enabled else None})
    if enabled:
        state_diff = tree_diff(config, before)
        if state_diff or previous_qos:
            diff.append({"operation": "reconcile_tc", "port": port, "fields": state_diff or ["owner_changed"]})
    elif old_tree:
        diff.append({"operation": "remove_tc", "port": port})
    offloads = dict.fromkeys(OFFLOAD_NAMES, False) if enabled else original
    if any(prior[key] != value for key, value in offloads.items()):
        diff.append({"operation": "configure_vlan_offload", "port": port, "old": prior, "new": offloads})
    if remove_legacy_classifier and enabled and previous_qos:
        diff.append({"operation": "remove_legacy_goose_classifier", "bridge": bridge})
    report = {"backend": BACKEND, "port": port, "diff": diff, "before": old["config"] if old else None,
              "desired": desired["config"] if desired else None,
              "ovs": {"type": BACKEND, "max_rate_bps": config["limit_kbps"] * 1000} if enabled else None}
    if preview or not diff:
        return report
    if not enabled and not old:
        return report

    # Detach only this reference. Shared OVSDB objects may still serve other ports.
    classifier_removed = False
    try:
        if previous_qos and enabled:
            ovs("--", "wait-until", "Port", identifier, "qos=" + as_set([previous_qos]),
                "--", "clear", "Port", identifier, "qos")
        set_offload(port, offloads)
        if enabled:
            if state_diff or previous_qos:
                root = next((q for q in read_state(port)["qdiscs"] if q.get("root")), {})
                if root.get("handle") == "1:" and old:
                    tc_command(port, "qdisc", "del", "root", "handle", "1:")
                for command in tree_commands(port, config):
                    tc_command(port, *command)
            actual = read_state(port)
            if drift := tree_diff(config, actual):
                raise ValueError(f"{port}: параметры tc не подтверждены: {', '.join(drift)}.")
            confirmed, = rows("Port", ("_uuid", "qos"), [identifier])
            if optional(confirmed["qos"]):
                raise ValueError(f"{port}: вновь появилась конфликтующая запись OVSDB.")
            if remove_legacy_classifier and previous_qos:
                legacy_classifier(bridge, False)
                classifier_removed = True
        elif old_tree:
            tc_command(port, "qdisc", "del", "root", "handle", "1:")
            if not base_tree(read_state(port)):
                raise ValueError(f"{port}: удаление дерева tc не подтверждено.")
        write_label(identifier, desired)
        return report
    except (ValueError, OSError, subprocess.SubprocessError) as failure:
        try:
            state = read_state(port)
            if any(q.get("root") and q["handle"] == "1:" and q["kind"] == "htb" for q in state["qdiscs"]):
                tc_command(port, "qdisc", "del", "root", "handle", "1:")
            if old_tree:
                for command in tree_commands(port, old["config"]):
                    tc_command(port, *command)
            if previous_qos and enabled:
                ovs("set", "Port", identifier, "qos=" + previous_qos)
            if classifier_removed:
                legacy_classifier(bridge, True)
            set_offload(port, prior)
            write_label(identifier, old)
        except (ValueError, OSError, subprocess.SubprocessError) as recovery:
            raise ValueError(f"{failure} / откат {port} не подтверждён: {recovery}") from failure
        raise


def main():
    from lab_qos import change_qos, read_qos

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "apply", "stats"))
    parser.add_argument("--bridge", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--revision", help="Apply only to the state inspected by an earlier plan.")
    args = parser.parse_args()
    try:
        snap = read_qos(args.bridge, counters=args.command == "stats")
        if args.port not in snap.public["ports"]:
            raise ValueError("Порт отсутствует или зарезервирован для зеркалирования.")
        if args.command == "stats":
            result = snap.public.get("port_status", {}).get(args.port)
            if result is None:
                raise ValueError("Порт не имеет действующей политики.")
        else:
            if args.config is None:
                parser.error("--config required for plan/apply")
            body = json.loads(args.config.read_bytes())
            result = change_qos(args.bridge, body, args.revision or snap.public["revision"], port=args.port,
                                preview=args.command == "plan")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
