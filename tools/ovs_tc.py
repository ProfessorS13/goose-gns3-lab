"""One-port Linux HTB/ETS driver for a TAP attached to a lab OVS bridge."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import time

from lab_ovs import TAP_NAME, as_set, members, optional, ovs, rows
from nps_cascade_transit import managed_veth
from ovs_profiles import LEGACY_BUFFER as DEFAULT_BUFFER, LEGACY_PCP as DEFAULT_PCP, LEGACY_QUANTUM as QUANTUM, effective


BACKEND = "tc-ets"
TAG = "goose-lab-tc-ets"
VLAN_FEATURES = ("rx", "tx")
OFFLOAD_NAMES = {"rx": "rx-vlan-offload", "tx": "tx-vlan-offload", "gro": "generic-receive-offload",
                 "tso": "tcp-segmentation-offload", "gso": "generic-segmentation-offload"}
OFFLOAD_ARGS = {"rx": "rxvlan", "tx": "txvlan", "gro": "gro", "tso": "tso", "gso": "gso"}
BASE_QDISCS = {"noqueue", "fq", "fq_codel", "pfifo_fast"}
PORT_KEYS = {"backend", "port", "limit_kbps"}
STRUCTURE_KEYS = {"queue_limits", "strict_bands", "ets_quanta_bytes", "default_queue",
                  "untagged_goose_queue", "tagged_goose_queue", "htb", "offload_profile"}
OPTIONAL_KEYS = STRUCTURE_KEYS | {"priority_goose", "queue_limit_bytes", "pcp_to_queue",
                                 "profile_id", "media", "speed_mbps"}
HTB_OPTIONS = {"burst_bytes": "burst", "cburst_bytes": "cburst", "quantum_bytes": "quantum"}
FIFO_KIND = {"bytes": "bfifo", "packets": "pfifo"}
UINT_MAX = 2**32 - 1


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def managed_features(config):
    return tuple(OFFLOAD_NAMES) if config.get("offload_profile") == "measurement" else VLAN_FEATURES


def queue_limits(config):
    if "queue_limits" in config:
        return config["queue_limits"]
    return [{"unit": "bytes", "limit": config["queue_limit_bytes"]} for _ in range(4)]


def ets_options(config):
    bands = len(queue_limits(config))
    strict = config.get("strict_bands", int(config["priority_goose"]))
    return bands, strict, config.get("ets_quanta_bytes", [QUANTUM] * (bands - strict))


def config_for(body):
    if not isinstance(body, dict) or not PORT_KEYS <= body.keys() or body.keys() - (PORT_KEYS | OPTIONAL_KEYS):
        raise ValueError("Ожидается конфигурация выходного порта Linux ETS.")
    config = dict(body)
    port, rate = config["port"], config["limit_kbps"]
    if integer(rate, 0, 0):
        config = {key: config[key] for key in PORT_KEYS}
        config["priority_goose"] = False
    if (config["backend"] != BACKEND or not isinstance(port, str) or not TAP_NAME.fullmatch(port)
            or not integer(rate, 0, 10_000_000)
            or ("offload_profile" in config and config["offload_profile"] != "measurement")
            or ("priority_goose" in config and type(config["priority_goose"]) is not bool)
            or not {"strict_bands", "priority_goose"}.intersection(config)):
        raise ValueError("Проверьте TAP, скорость и режим приоритета Linux ETS.")
    # Existing snapshots carry advisory model metadata, independent of a Linux shaper.
    if (any(not isinstance(config[k], str) or not config[k] for k in ("profile_id", "media") if k in config)
            or ("speed_mbps" in config and not integer(config["speed_mbps"], 1, UINT_MAX))):
        raise ValueError("Некорректные справочные метаданные порта.")
    if "queue_limits" in config:
        limits = config["queue_limits"]
        if ("queue_limit_bytes" in config or not isinstance(limits, list) or not 1 <= len(limits) <= 16
                or any(not isinstance(q, dict) or set(q) != {"unit", "limit"}
                       or q["unit"] not in ("bytes", "packets") or not integer(q["limit"], 1, UINT_MAX)
                       for q in limits)):
            raise ValueError("Задайте один лимит в байтах или пакетах для каждой из 1–16 очередей.")
    elif not integer(config.setdefault("queue_limit_bytes", DEFAULT_BUFFER), 2048, 16777216):
        raise ValueError("Общий буфер очереди должен быть от 2048 до 16777216 байт.")
    bands = len(queue_limits(config))
    strict = config.get("strict_bands", int(config.get("priority_goose", False)))
    if not integer(strict, 0, bands):
        raise ValueError("Число строгих полос должно быть от нуля до числа очередей.")
    config["priority_goose"] = strict > 0
    quanta = config.get("ets_quanta_bytes", [QUANTUM] * (bands - strict))
    if (not isinstance(quanta, list) or len(quanta) != bands - strict
            or any(not integer(value, 1, UINT_MAX) for value in quanta)):
        raise ValueError("Для каждой полосы DRR нужен один положительный квант в байтах.")
    pcp = config.setdefault("pcp_to_queue", [min(v, bands - 1) for v in DEFAULT_PCP])
    if not isinstance(pcp, list) or len(pcp) != 8 or any(not integer(v, 0, bands - 1) for v in pcp):
        raise ValueError("Карта PCP должна указывать существующую очередь для каждого PCP 0–7.")
    for key in ("default_queue", "untagged_goose_queue", "tagged_goose_queue"):
        if key in config and not (key != "default_queue" and config[key] is None):
            if not integer(config[key], 0, bands - 1):
                raise ValueError(f"{key}: указанная очередь отсутствует.")
    htb = config.get("htb", {})
    if not isinstance(htb, dict) or htb.keys() - HTB_OPTIONS.keys() or any(not integer(v, 1, UINT_MAX) for v in htb.values()):
        raise ValueError("Для HTB задаются положительные burst_bytes, cburst_bytes, quantum_bytes.")
    return config


def read_label(row):
    raw = row["external_ids"].get(TAG)
    if raw is None:
        return None
    item = json.loads(raw)
    measurement = item["config"].get("offload_profile") == "measurement"
    if (item["version"] != (2 if measurement else 1) or config_for(item["config"]) != item["config"]
            or item["config"]["port"] != row["name"] or not item["config"]["limit_kbps"]
            or item["buffer_source"] not in ("lab_assumption", "manual_override")
            or item["pcp_source"] not in ("lab_assumption", "manual_override")
            or set(item["original_offload"]) != set(managed_features(item["config"]))
            or (measurement and ("original_priority_tags" not in item or not (
                item["original_priority_tags"] is None or isinstance(item["original_priority_tags"], str))))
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


def read_offload(port, features=VLAN_FEATURES):
    found = {}
    raw = execute(["ethtool", "-k", port])
    for key in features:
        feature = OFFLOAD_NAMES[key]
        match = re.search(rf"^{feature}:\s*(on|off)(?:\s+(\[fixed\]))?", raw, re.M)
        if not match:
            raise ValueError(f"{port}: состояние {feature} по ethtool недоступно.")
        found[key] = {"enabled": match[1] == "on", "fixed": bool(match[2])}
    return found


def ifindex(port):
    return int((Path("/sys/class/net") / port / "ifindex").read_text())


def read_state(port, features=VLAN_FEATURES):
    start_ns = time.time_ns()
    index = ifindex(port)
    qdiscs = tc_rows(port, "qdisc", "show")
    filters = json.loads(execute(["tc", "-j", "-d", "filter", "show", "dev", port, "parent", "10:"])) if any(
        q["kind"] == "ets" and q["handle"] == "10:" for q in qdiscs) else []
    state = {"ifindex": index, "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
             "kernel_release": os.uname().release, "qdiscs": qdiscs, "classes": tc_rows(port, "class", "show"),
             "filters": filters, "offload": read_offload(port, features)}
    if ifindex(port) != index:
        raise ValueError(f"{port}: TAP пересоздан во время чтения параметров tc.")
    state["observed_ns"] = [start_ns, time.time_ns()]
    return state


def state_revision(state):
    data = {key: state[key] for key in ("ifindex", "boot_id", "kernel_release", "filters", "offload")}
    data["qdiscs"] = [
        {**{key: row[key] for key in ("kind", "handle", "root", "parent") if key in row},
         "options": {key: value for key, value in row.get("options", {}).items() if key != "direct_packets_stat"}}
        for row in state["qdiscs"]
    ]
    data["classes"] = [{key: value for key, value in row.items() if key != "stats"} for row in state["classes"]]
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def egress_qdiscs(state):
    return [row for row in state["qdiscs"] if row["kind"] != "ingress"]


def base_tree(state):
    return all(row["kind"] in BASE_QDISCS and row["handle"] == "0:" for row in egress_qdiscs(state))


def filter_spec(config):
    specs = []
    if (tagged := config.get("tagged_goose_queue")) is not None:
        specs.append((5, "802.1Q", "flower", "tagged_goose", tagged))
    specs.extend((10 + i, "802.1Q", "flower", i, band) for i, band in enumerate(config["pcp_to_queue"]))
    if (untagged := config.get("untagged_goose_queue", 0)) is not None:
        specs.append((20, "0x88b8", "flower", None, untagged))
    default = config.get("default_queue", min(1, len(queue_limits(config)) - 1))
    specs.append((30, "all", "matchall", None, default))
    return specs


def band_id(handle):
    match = re.fullmatch(r"10:([0-9a-fA-F]+)", handle or "")
    if match and 1 <= (minor := int(match[1], 16)) <= 16:
        return minor - 1
    return None


def ether_type(value):
    if value in ("[35000]", "88b8", "0x88b8", 35000):
        return "0x88b8"
    if value in ("802.1Q", "8100", "0x8100", 33024):
        return "802.1Q"
    return value


def kernel_filters(state):
    result = []
    for item in state["filters"]:
        if "options" not in item:
            continue
        options = item["options"]
        protocol = ether_type(item["protocol"])
        keys = dict(options.get("keys", {}))
        band = band_id(options.get("classid", options.get("flowid")))
        if not options.get("skip_hw") or options.get("actions") or item.get("chain") != 0 or band is None:
            return None
        matcher = None
        if protocol == "802.1Q":
            # cls_flower may dump basic.n_proto as well as the explicit inner match.
            if "eth_type" in keys:
                reported = ether_type(keys.pop("eth_type"))
                if reported != protocol and reported != ether_type(keys.get("vlan_ethtype")):
                    return None
            if set(keys) == {"vlan_prio"} and integer(keys["vlan_prio"], 0, 7):
                matcher = keys["vlan_prio"]
            elif set(keys) == {"vlan_ethtype"} and ether_type(keys["vlan_ethtype"]) == "0x88b8":
                matcher = "tagged_goose"
            else:
                return None
        elif protocol == "0x88b8":
            if set(keys) != {"eth_type"} or ether_type(keys["eth_type"]) != protocol:
                return None
        elif protocol != "all" or keys:
            return None
        result.append((item["pref"], protocol, item["kind"], matcher, band))
    return sorted(result, key=lambda rule: rule[0])


def tree_diff(config, state):
    result = []
    root = next((row for row in state["qdiscs"] if row.get("root")), {})
    htb = next((row for row in state["classes"] if row["handle"] == "1:1"), {})
    rate = config["limit_kbps"] * 125
    if (root.get("kind") != "htb" or root.get("handle") != "1:"
            or root.get("options", {}).get("default") not in ("0x1", 1)
            or htb.get("class") != "htb" or not htb.get("root")
            or htb.get("rate") != rate or htb.get("ceil") != rate):
        result.append("htb_rate")
    for key, attr in HTB_OPTIONS.items():
        value = htb.get(attr)
        if not integer(value, 1, UINT_MAX) or (key in config.get("htb", {}) and value != config["htb"][key]):
            result.append("htb_" + attr)
    bands, strict, quanta = ets_options(config)
    ets = next((row for row in state["qdiscs"] if row["handle"] == "10:"), {})
    q = ets.get("options", {})
    if (ets.get("kind") != "ets" or ets.get("parent") != "1:1" or q.get("bands") != bands
            or q.get("strict", 0) != strict or q.get("quanta", []) != quanta
            or q.get("priomap") != [bands - 1] * 16):
        result.append("ets_scheduler")
    leaves = {(row.get("parent"), row["handle"], row["kind"], row.get("options", {}).get("limit"))
              for row in state["qdiscs"] if row["kind"] in FIFO_KIND.values()}
    expected_leaves = {(f"10:{i:x}", f"{0x20+i:x}:", FIFO_KIND[leaf["unit"]], leaf["limit"])
                       for i, leaf in enumerate(queue_limits(config), 1)}
    if leaves != expected_leaves or len(egress_qdiscs(state)) != bands + 2:
        result.append("queue_limits")
    band_quanta = [None] * strict + quanta
    expected_classes = {("htb", "1:1", "0x10", htb.get("quantum"))} | {
        ("ets", f"10:{i:x}", f"0x{0x20+i:x}", quantum) for i, quantum in enumerate(band_quanta, 1)}
    classes = {(row.get("class"), row["handle"], row.get("leaf"), row.get("quantum")) for row in state["classes"]}
    if classes != expected_classes:
        result.append("tc_classes")
    if kernel_filters(state) != filter_spec(config):
        result.append("classifier")
    features = managed_features(config)
    if any(state["offload"].get(key, {}).get("enabled") is not False for key in features):
        result.append("offload" if features != VLAN_FEATURES else "vlan_offload")
    return result


def tc_command(port, *words):
    execute(["tc", *words[:2], "dev", port, *words[2:]], privileged=True)


def tree_commands(port, config):
    rate = f"{config['limit_kbps']}kbit"
    bands, strict, quanta = ets_options(config)
    yield ("qdisc", "replace", "root", "handle", "1:", "htb", "default", "1")
    options = []
    for key, option in HTB_OPTIONS.items():
        if key in config.get("htb", {}):
            options.extend((option, str(config["htb"][key])))
    yield ("class", "replace", "parent", "1:", "classid", "1:1", "htb", "rate", rate, "ceil", rate, *options)
    quantum_args = ("quanta", *(str(value) for value in quanta)) if quanta else ()
    yield ("qdisc", "replace", "parent", "1:1", "handle", "10:", "ets", "bands", str(bands),
           "strict", str(strict), *quantum_args)
    for i, leaf in enumerate(queue_limits(config), 1):
        yield ("qdisc", "replace", "parent", f"10:{i:x}", "handle", f"{0x20+i:x}:", FIFO_KIND[leaf["unit"]],
               "limit", str(leaf["limit"]))
    for pref, proto, kind, match, band in filter_spec(config):
        matcher = ()
        if match == "tagged_goose":
            matcher = ("vlan_ethtype", "0x88b8")
        elif match is not None:
            matcher = ("vlan_prio", str(match))
        yield ("filter", "replace", "parent", "10:", "protocol", proto, "pref", str(pref),
               kind, "skip_hw", *matcher, "classid", f"10:{band+1:x}")


def set_offload(port, desired):
    current = read_offload(port, desired)
    changes = []
    for key, enabled in desired.items():
        if current[key]["enabled"] != enabled:
            if current[key]["fixed"]:
                raise ValueError(f"{port}: {OFFLOAD_NAMES[key]} is fixed.")
            changes.extend((OFFLOAD_ARGS[key], "on" if enabled else "off"))
    if changes:
        execute(["ethtool", "-K", port, *changes], privileged=True)
    actual = read_offload(port, desired)
    if any(actual[key]["enabled"] != enabled for key, enabled in desired.items()):
        raise ValueError(f"{port}: offload readback differs from the request.")


def set_priority_tags(identifier, previous, target):
    expected = ",".join(f"{json.dumps(k)}={json.dumps(v)}" for k, v in sorted(previous.items()))
    change = (["remove", "Port", identifier, "other_config", "priority-tags"] if target is None else
              ["set", "Port", identifier, "other_config:priority-tags=" + json.dumps(target)])
    ovs("--", "wait-until", "Port", identifier, "other_config={" + expected + "}", "--", *change)


def write_label(identifier, item):
    if item is None:
        ovs("remove", "Port", identifier, "external_ids", TAG)
    else:
        quoted = json.dumps(json.dumps(item, separators=(",", ":"), sort_keys=True))
        ovs("set", "Port", identifier, f"external_ids:{TAG}={quoted}")


def read_port_status(row, item):
    config = item["config"]
    state = read_state(row["name"], tuple(OFFLOAD_NAMES))
    diff = tree_diff(config, state)
    if optional(row["qos"]):
        diff.append("ovsdb_qos_conflict")
    if config.get("offload_profile") and row["other_config"].get("priority-tags") != "always":
        diff.append("priority_tags")
    queues = []
    for q in state["qdiscs"]:
        band = band_id(q.get("parent"))
        if q["kind"] not in FIFO_KIND.values() or band is None:
            continue
        unit = "bytes" if q["kind"] == "bfifo" else "packets"
        limit = q.get("options", {}).get("limit")
        queues.append({"id": band, "class": "ets", "kind": q["kind"], "limit_unit": unit, "limit": limit,
                       f"limit_{unit}": limit,
                       "bytes": q.get("bytes"), "packets": q.get("packets"), "drops": q.get("drops"),
                       "errors": q.get("errors"), "backlog_bytes": q.get("backlog")})
    queues.sort(key=lambda q: q["id"])
    if not diff and any(queue[key] is None for queue in queues for key in ("bytes", "packets", "drops")):
        diff.append("queue_counters_unavailable")
    htb = next((q for q in state["classes"] if q.get("class") == "htb" and q["handle"] == "1:1"), {})
    ets = next((q["options"] for q in state["qdiscs"] if q["kind"] == "ets" and q["handle"] == "10:"), {})
    settings = {f"vlan_{key}_offload": effective(state["offload"][key]["enabled"], "readback") for key in VLAN_FEATURES}
    settings["offload"] = effective(state["offload"], "readback")
    priority_tags = row["other_config"].get("priority-tags")
    settings["ovs_priority_tags"] = effective(priority_tags or "never", "readback" if priority_tags else "auto")
    if not diff:
        rules = kernel_filters(state)
        classifiers = {"pcp_to_queue": [band for _, _, _, match, band in rules if type(match) is int],
                       "default_queue": next(band for _, proto, _, _, band in rules if proto == "all"),
                       "untagged_goose_queue": next((band for _, proto, _, _, band in rules if proto == "0x88b8"), None),
                       "tagged_goose_queue": next((band for _, _, _, match, band in rules if match == "tagged_goose"), None)}
        limits = [{"unit": q["limit_unit"], "limit": q["limit"]} for q in queues]
        settings.update(
            scheduler=effective(BACKEND, "readback"), rate_bps=effective(htb["rate"] * 8, "manual_override"),
            ceil_bps=effective(htb["ceil"] * 8, "readback"),
            htb_default_class=effective("1:1", "readback"), htb_class=effective(htb["handle"], "readback"),
            queues=effective(ets["bands"], "manual_override" if "queue_limits" in config else "lab_assumption"),
            strict_bands=effective(ets.get("strict", 0), "manual_override"),
            queue_limits=effective(limits, item["buffer_source"]),
            pcp_to_queue=effective(classifiers["pcp_to_queue"], item["pcp_source"]),
            default_queue=effective(classifiers["default_queue"], "readback"),
            classifier_queues=effective(classifiers, "readback"),
            classifier_mode=effective("custom" if any(k in config for k in ("default_queue", "untagged_goose_queue",
                                                                           "tagged_goose_queue"))
                                      else "pcp_or_untagged_goose", "readback"),
            ets_priomap=effective(ets["priomap"], "readback"),
            ets_quanta_bytes=effective(ets.get("quanta", []), "manual_override" if "ets_quanta_bytes" in config else "lab_assumption"))
        if all(leaf == limits[0] for leaf in limits) and limits[0]["unit"] == "bytes":
            settings["queue_limit_bytes"] = effective(limits[0]["limit"], item["buffer_source"])
        for key, attr in HTB_OPTIONS.items():
            settings["htb_" + key] = effective(htb[attr], "manual_override" if key in config.get("htb", {}) else "auto")
    return {"backend": BACKEND, "verified": not diff, "state_revision": state_revision(state),
            "classifier": "classifier" not in diff and not optional(row["qos"]),
            "queues": queues, "drift": diff, "effective": settings, "kernel": state}


def requested_config(body, previous):
    if not isinstance(body, dict) or not body.get("limit_kbps"):
        return config_for(body)
    inherited = {"offload_profile", "profile_id", "media", "speed_mbps"}
    if previous and "queue_limits" not in body:
        layout = STRUCTURE_KEYS | {"queue_limit_bytes", "pcp_to_queue", "priority_goose"}
        if "queue_limit_bytes" in body and "queue_limits" in previous:
            layout = {"priority_goose"}
        if "priority_goose" in body and body["priority_goose"] != previous["priority_goose"]:
            layout -= {"strict_bands", "ets_quanta_bytes"}
        inherited |= layout
    if "profile_id" in body and body["profile_id"] is None:
        inherited -= {"profile_id", "media", "speed_mbps"}
    request = {**{key: previous[key] for key in inherited if key in previous}, **body}
    # JSON null explicitly releases metadata. Omitting it is an ordinary edit.
    for key in ("offload_profile", "profile_id", "media", "speed_mbps"):
        if key in request and request[key] is None:
            del request[key]
    return config_for(request)


def apply(bridge, row, body, *, preview, expected_state=None, remove_legacy_classifier=False,
          legacy_classifier=None, template_sources=None):
    old = read_label(row)
    config = requested_config(body, old["config"] if old else {})
    port = config["port"]
    identifier = row["_uuid"]
    tun_flags = Path("/sys/class/net") / port / "tun_flags"
    is_tap = tun_flags.is_file() and int(tun_flags.read_text(), 0) & 3 == 2
    if (row["name"] != port or len(members(row["interfaces"])) != 1
            or not (is_tap or managed_veth(bridge, port)) or ovs("port-to-br", port).strip() != bridge):
        raise ValueError("Выбранный порт должен быть TAP или выделенным veth каскада в указанном тестовом мосту.")
    enabled = bool(config["limit_kbps"])
    managed = managed_features(config) if enabled else ()
    prior_keys = old["original_offload"].keys() if old else ()
    features = tuple(dict.fromkeys((*managed, *prior_keys))) or VLAN_FEATURES
    before = read_state(port, tuple(OFFLOAD_NAMES))
    revision = state_revision(before)
    if expected_state is not None and expected_state != revision:
        raise ValueError(f"{port}: параметры Linux или экземпляр TAP изменились. Повторите проверку плана.")
    previous_qos = optional(row["qos"])
    old_tree = old and not base_tree(before)
    if previous_qos and any(q.get("root") and q["handle"] != "0:" and q["kind"] not in {"htb", "hfsc"}
                            for q in before["qdiscs"]):
        raise ValueError("Дерево очередей на порту не соответствует конфликтующему OVSDB QoS.")
    if (not base_tree(before) and not previous_qos and
            (not old or any(q["handle"] == "1:" and q["kind"] != "htb" for q in before["qdiscs"])
             or not any(q.get("root") and q["handle"] == "1:" for q in before["qdiscs"]))):
        raise ValueError("На порту есть внешняя дисциплина очередей. Выберите выделенный тестовый TAP.")
    prior = {key: before["offload"][key]["enabled"] for key in features}
    original = {**prior, **(old["original_offload"] if old else {})}
    offloads = {key: False if key in managed else original[key] for key in features}
    for key, value in offloads.items():
        if before["offload"][key]["fixed"] and prior[key] != value:
            raise ValueError(f"{port}: {OFFLOAD_NAMES[key]} is fixed.")
    measurement = config.get("offload_profile") == "measurement"
    previous_tags = row["other_config"].get("priority-tags")
    original_tags = old.get("original_priority_tags", previous_tags) if old else previous_tags
    target_tags = "always" if measurement else original_tags
    desired = ({"version": 2 if measurement else 1, "config": config,
                "original_offload": {key: original[key] for key in managed},
                "buffer_source": ("manual_override" if {"queue_limits", "queue_limit_bytes"}.intersection(body) else "lab_assumption"),
                "pcp_source": ("manual_override" if "pcp_to_queue" in body else "lab_assumption")} if enabled else None)
    if measurement:
        desired["original_priority_tags"] = original_tags
    if old and desired:
        if queue_limits(old["config"]) == queue_limits(config):
            desired["buffer_source"] = old["buffer_source"]
        if old["config"]["pcp_to_queue"] == config["pcp_to_queue"]:
            desired["pcp_source"] = old["pcp_source"]
    if template_sources is not None:
        if (not isinstance(template_sources, dict) or template_sources.keys() - {"buffer_source", "pcp_source"}
                or any(v not in ("lab_assumption", "manual_override") for v in template_sources.values())):
            raise ValueError("Некорректные источники параметров в шаблоне очередей.")
        if desired:
            desired.update(template_sources)
    diff = []
    if previous_qos and enabled:
        diff.append({"operation": "detach_ovsdb_qos", "port": port, "old": previous_qos, "new": None})
    if old != desired:
        diff.append({"operation": "update_port_profile", "port": port,
                     "old": old["config"] if old else None, "new": config if enabled else None})
    if enabled:
        state_diff = [field for field in tree_diff(config, before) if field not in {"offload", "vlan_offload"}]
        # A positive readback alone cannot distinguish a former manual burst or
        # quantum from automatic sizing. Recreate the class to release that override.
        if old:
            released = old["config"].get("htb", {}).keys() - config.get("htb", {}).keys()
            state_diff.extend(f"htb_{HTB_OPTIONS[key]}_auto" for key in sorted(released))
        if state_diff or previous_qos:
            diff.append({"operation": "reconcile_tc", "port": port, "fields": state_diff or ["owner_changed"]})
    elif old_tree:
        diff.append({"operation": "remove_tc", "port": port})
    if any(prior[key] != value for key, value in offloads.items()):
        diff.append({"operation": "configure_vlan_offload" if features == VLAN_FEATURES else "configure_offload",
                     "port": port, "old": prior, "new": offloads})
    if target_tags != previous_tags:
        diff.append({"operation": "set_priority_tags", "port": port, "old": previous_tags, "new": target_tags})
    if remove_legacy_classifier and enabled and previous_qos:
        diff.append({"operation": "remove_legacy_goose_classifier", "bridge": bridge})
    report = {"backend": BACKEND, "port": port, "diff": diff, "state_revision": revision,
              "before": old["config"] if old else None,
              "desired": desired["config"] if desired else None,
              "ovs": {"type": BACKEND, "max_rate_bps": config["limit_kbps"] * 1000} if enabled else None}
    if preview or not diff:
        return report
    if not enabled and not old:
        return report

    # Detach only this reference. Shared OVSDB objects may still serve other ports.
    classifier_removed = False
    tree_touched = tags_changed = detached = False
    try:
        if ifindex(port) != before["ifindex"]:
            raise ValueError(f"{port}: перед применением пересоздан TAP.")
        if previous_qos and enabled:
            ovs("--", "wait-until", "Port", identifier, "qos=" + as_set([previous_qos]),
                "--", "clear", "Port", identifier, "qos")
            detached = True
        set_offload(port, offloads)
        if enabled:
            if state_diff or previous_qos:
                root = next((q for q in tc_rows(port, "qdisc", "show") if q.get("root")), {})
                tree_touched = True
                if root.get("handle") == "1:" and old:
                    tc_command(port, "qdisc", "del", "root", "handle", "1:")
                for command in tree_commands(port, config):
                    tc_command(port, *command)
            actual = read_state(port, features)
            if actual["ifindex"] != before["ifindex"]:
                raise ValueError(f"{port}: TAP пересоздан при применении Linux ETS.")
            if drift := tree_diff(config, actual):
                raise ValueError(f"{port}: параметры tc не подтверждены: {', '.join(drift)}.")
            confirmed, = rows("Port", ("_uuid", "qos"), [identifier])
            if optional(confirmed["qos"]):
                raise ValueError(f"{port}: вновь появилась конфликтующая запись OVSDB.")
            if remove_legacy_classifier and previous_qos:
                legacy_classifier(bridge, False)
                classifier_removed = True
        elif old_tree:
            tree_touched = True
            tc_command(port, "qdisc", "del", "root", "handle", "1:")
            if not base_tree(read_state(port)):
                raise ValueError(f"{port}: удаление дерева tc не подтверждено.")
        if ifindex(port) != before["ifindex"]:
            raise ValueError(f"{port}: TAP пересоздан при применении Linux ETS.")
        if target_tags != previous_tags:
            set_priority_tags(identifier, row["other_config"], target_tags)
            tags_changed = True
        if measurement or tags_changed:
            confirmed, = rows("Port", ("other_config", "qos"), [identifier])
            if (confirmed["other_config"].get("priority-tags") != target_tags
                    or (enabled and optional(confirmed["qos"]))):
                raise ValueError(f"{port}: OVSDB readback for priority-tags or Port.qos changed")
        write_label(identifier, desired)
        return report
    except (ValueError, OSError, subprocess.SubprocessError) as failure:
        try:
            if ifindex(port) != before["ifindex"]:
                raise ValueError("Для отката недоступен исходный экземпляр TAP.")
            if tags_changed:
                updated = dict(row["other_config"])
                if target_tags is None:
                    updated.pop("priority-tags", None)
                else:
                    updated["priority-tags"] = target_tags
                set_priority_tags(identifier, updated, previous_tags)
            if tree_touched:
                if any(q.get("root") and q["handle"] == "1:" and q["kind"] == "htb"
                       for q in tc_rows(port, "qdisc", "show")):
                    tc_command(port, "qdisc", "del", "root", "handle", "1:")
                if old_tree:
                    for command in tree_commands(port, old["config"]):
                        tc_command(port, *command)
            if detached:
                ovs("set", "Port", identifier, "qos=" + previous_qos)
            if classifier_removed:
                legacy_classifier(bridge, True)
            set_offload(port, prior)
            write_label(identifier, old)
        except (ValueError, OSError, subprocess.SubprocessError) as recovery:
            raise ValueError(f"{failure} / откат {port} не подтверждён: {recovery}") from failure
        raise


def main():
    from lab_qos import change_qos, read_qos, restore_tc_policies

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "apply", "stats", "restore"))
    parser.add_argument("--bridge", required=True)
    parser.add_argument("--port")
    parser.add_argument("--managed-taps", nargs="+")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--revision", help="Apply only to the state inspected by an earlier plan.")
    parser.add_argument("--state-revision", help="Require the Linux configuration and TAP identity from the plan.")
    args = parser.parse_args()
    try:
        if args.command == "restore":
            if not args.managed_taps or any(not TAP_NAME.fullmatch(tap) for tap in args.managed_taps):
                parser.error("restore requires valid --managed-taps")
            restore_tc_policies(args.bridge, set(args.managed_taps))
            return
        if args.port is None:
            parser.error("--port required")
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
                                preview=args.command == "plan", expected_state=args.state_revision)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
