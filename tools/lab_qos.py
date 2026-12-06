"""Manage independent egress policies on TAP ports of a GOOSE Lab bridge."""

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import re
import subprocess

from lab_ovs import TAP_NAME, as_set, bridge_lock, decode, members, optional, ovs, read_bridge, rows
from live_link_probe import remote_run
from ovs_profiles import CISCO, CISCO_FIELDS, nps_presets, validate_profile
import ovs_tc


OWNER = "goose-lab-qos"
GOOSE_QUEUE = 48010
COOKIE = "0x474f4f5345514f53"
CLASSIFIER = f"cookie={COOKIE},table=0,priority=100,dl_type=0x88b8,actions=set_queue:{GOOSE_QUEUE},NORMAL"
OFF = {"port": None, "limit_kbps": 0, "goose_min_kbps": 0}


def ofctl(*args):
    return remote_run(["sudo", "-n", "ovs-ofctl", "-O", "OpenFlow13", "--timeout=4", *args])


def owned(row, bridge):
    ids = row["external_ids"]
    return ids.get("owner") == OWNER and ids.get("bridge") == bridge


def flow_lines(bridge):
    return [line for raw in ofctl("dump-flows", bridge).splitlines() if (line := raw.strip())
            and not re.match(r"^(?:NXST_FLOW|OFPST_FLOW|OFPMP_FLOW) reply\b", line)]


def normal_flow(line):
    fields, sep, actions = line.partition(" actions=")
    if not sep or actions.strip() != "NORMAL":
        return False
    fields = [token.partition("=") for token in re.split(r"[,\s]+", fields) if token]
    allowed = {"cookie", "duration", "table", "priority", "n_packets", "n_bytes", "idle_age", "hard_age",
               "idle_timeout", "hard_timeout"}
    if any(not eq or key not in allowed for key, eq, _ in fields):
        return False
    values = {key: value for key, _, value in fields}
    return (len(values) == len(fields) and values.get("cookie") == "0x0" and values.get("table") == "0"
            and values.get("priority") == "0" and values.get("idle_timeout", "0") == "0"
            and values.get("hard_timeout", "0") == "0")


def classify_flows(lines):
    own = [line for line in lines if line.startswith(f"cookie={COOKIE},")]
    other = [line for line in lines if line not in own and not normal_flow(line)]
    return own, other


def flows(bridge):
    return classify_flows(flow_lines(bridge))


@dataclass
class Snapshot:
    bridge: dict
    ports: dict
    policies: dict
    public: dict

    def has_egress_policy(self, name):
        row = self.ports[name]
        return bool(optional(row["qos"]) or ovs_tc.TAG in row["external_ids"])


def queue_options(config):
    limit = config["limit_kbps"] * 1000
    goose = config["goose_min_kbps"] * 1000
    # Cisco CBWFQ shares excess capacity between the two classes. HTB with
    # equal priorities is a software approximation, not strict priority.
    options = {0: {"min-rate": str(limit - goose), "max-rate": str(limit),
                   "priority": "0" if "profile_id" in config else "1"}}
    if goose:
        options[GOOSE_QUEUE] = {"min-rate": str(goose), "max-rate": str(limit), "priority": "0"}
    return options


def read_policy(port, qos, queues):
    goose = queues.get(qos["queues"].get(GOOSE_QUEUE))
    config = {"port": port, "limit_kbps": int(qos["other_config"]["max-rate"]) // 1000,
              "goose_min_kbps": int(goose["other_config"]["min-rate"]) // 1000 if goose else 0}
    tags = qos["external_ids"]
    if CISCO_FIELDS & tags.keys():
        config.update(profile_id=tags["profile_id"], media=tags["media"], speed_mbps=int(tags["speed_mbps"]))
        validate_profile(config)
    expected = queue_options(config)
    if (qos["type"] != "linux-htb" or set(qos["queues"]) != expected.keys()
            or qos["other_config"]["max-rate"] != str(config["limit_kbps"] * 1000)
            or any(queues[qos["queues"][key]]["other_config"] != options for key, options in expected.items())):
        raise ValueError("Параметры очередей в OVSDB отличаются от профиля.")
    return config


def sharing_issue(policies, port_rows):
    if not policies:
        return False
    identifiers = {row["_uuid"] for row in policies.values()}
    references = [queue for row in policies.values() for queue in row["queues"].values()]
    if len(references) != len(set(references)):
        return True
    queue_rows = json.loads(ovs("--format=json", "--columns=_uuid,queues", "list", "QoS"))
    if any(decode(uid) not in identifiers and set(decode(refs).values()).intersection(references)
           for uid, refs in queue_rows["data"]):
        return True
    attached = json.loads(ovs("--format=json", "--columns=qos", "list", "Port"))
    actual = sorted(ref for [value] in attached["data"] if (ref := optional(decode(value))) in identifiers)
    wanted = sorted(optional(row["qos"]) for row in port_rows.values() if optional(row["qos"]) in identifiers)
    return actual != wanted


def read_qos(bridge, *, counters=False):
    topology = read_bridge(bridge)
    info, = rows("Bridge", ("_uuid", "ports", "controller"), [bridge])
    ports = {row["name"]: row for row in rows("Port", ("_uuid", "name", "qos", "interfaces", "external_ids",
                                                     "other_config"),
                                            members(info["ports"]))}
    objects = {row["_uuid"]: row for row in rows("QoS", ("_uuid", "type", "other_config", "external_ids", "queues"),
        sorted({qos for port in ports.values() for qos in members(port["qos"])}))}
    policies = {name: objects[identifier] for name, row in sorted(ports.items())
                if (identifier := optional(row["qos"])) and owned(objects[identifier], bridge)}
    queue_ids = sorted({queue for qos in policies.values() for queue in qos["queues"].values()})
    queues = {row["_uuid"]: row for row in rows("Queue", ("_uuid", "other_config", "external_ids"), queue_ids)}
    rules = flow_lines(bridge)
    flow, other = classify_flows(rules)
    default_normal = sum(map(normal_flow, rules)) == 1
    openflow_normal = default_normal and len(rules) == 1 and not info["controller"]
    mirror_ports = {optional(mirror["output_port"]) for mirror in topology.mirrors}
    eligible = sorted(name for name, port in ports.items() if TAP_NAME.fullmatch(name)
                      and len(members(port["interfaces"])) == 1 and port["_uuid"] not in mirror_ports)
    configs, issues = {}, []
    for name, qos in policies.items():
        try:
            configs[name] = read_policy(name, qos, queues)
        except (KeyError, TypeError, ValueError):
            issues.append(f"{name}. Параметры OVSDB отличаются от профиля панели.")
    legacy_count = len(configs)
    tc_profiles = {}
    for name, port in ports.items():
        try:
            if item := ovs_tc.read_label(port):
                tc_profiles[name] = item
                configs[name] = dict(item["config"], goose_min_kbps=0)
                if name not in eligible:
                    issues.append(f"{name}. Профиль Linux ETS закреплён за недоступным TAP.")
                if optional(port["qos"]):
                    issues.append(f"{name}. На выходе одновременно заданы Linux ETS и OVSDB QoS.")
        except (KeyError, ValueError, TypeError) as error:
            issues.append(f"{name}. {error}")
    expected_flow = any(GOOSE_QUEUE in qos["queues"] for qos in policies.values())
    classifier_ok = (len(flow) == 1 and bool(re.search(
        rf"\bpriority=100,dl_type=0x88b8\s+actions=set_queue:{GOOSE_QUEUE},NORMAL$", flow[0]))
        if expected_flow else not flow)
    if not classifier_ok:
        issues.append("Классификатор GOOSE не соответствует профилю.")
    blocked = None
    if info["controller"] or other or not default_normal:
        blocked = "На мосту настроен внешний OpenFlow."
    elif any(not owned(row, bridge) for row in (*objects.values(), *queues.values())):
        blocked = "На мосту уже есть внешние настройки QoS или очередей."
    elif any(name not in eligible for name in policies) or sharing_issue(policies, ports):
        blocked = "Профиль QoS закреплён за недоступным портом или очереди используются совместно."
    elif legacy_count != len(policies) or not classifier_ok:
        blocked = "Состояние QoS на мосту расходится с профилями панели."
    revision = sha256(json.dumps([info, ports, objects, queues,
                                  [line.split("actions=", 1)[-1] for line in flow],
                                  eligible, blocked], sort_keys=True).encode()).hexdigest()
    # Keep the original single-port view for older callers and archived experiments.
    public = {"config": next(iter(configs.values()), dict(OFF)), "port_configs": configs,
              "profiles": [CISCO], "nps_presets": nps_presets(), "revision": revision, "ports": eligible, "blocked": blocked,
              "issues": issues, "classifier": expected_flow and classifier_ok, "queues": [],
              "tc_ets_supported": default_normal and not bool(info["controller"] or other), "tc_ets_schema": 2}
    if counters:
        public["classifier_rules"] = flow
        public["port_status"] = {}
        public["setting_sources"] = {name: {key: item[key] for key in ("buffer_source", "pcp_source")}
                                     for name, item in tc_profiles.items()}
        for name in configs:
            if name in tc_profiles:
                try:
                    status = ovs_tc.read_port_status(ports[name], tc_profiles[name])
                except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                    status = {"backend": ovs_tc.BACKEND, "verified": False, "queues": [],
                              "effective": {}, "drift": [str(error)]}
                if tc_profiles[name]["config"].get("offload_profile") == "measurement" and not openflow_normal:
                    status["drift"].append("openflow_normal")
                    status["verified"] = False
                if not status["verified"]:
                    issues.append(f"{name}. Linux ETS: {', '.join(status['drift'])}.")
            else:
                try:
                    status = port_counters(bridge, name, policies[name])
                except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                    status = {"backend": "ovsdb_linux_htb", "verified": False, "queues": [], "drift": [str(error)]}
                if not status["verified"]:
                    issues.append(f"{name}. OVSDB QoS: {', '.join(status['drift'])}.")
            public["port_status"][name] = status
        # A connected TAP without a panel policy can still have a Linux qdisc.
        # Preserve its observations without considering it a verified ETS profile.
        for name in sorted(set(eligible) - configs.keys()):
            status = {"backend": "unmanaged", "verified": False, "queues": [], "effective": {}}
            try:
                state = ovs_tc.read_state(name, tuple(ovs_tc.OFFLOAD_NAMES))
                status.update(kernel=state, state_revision=ovs_tc.state_revision(state))
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                status["observation_error"] = str(error)
            public["port_status"][name] = status
        for name, status in public["port_status"].items():
            status.update(ovs_qos=members(ports[name]["qos"]), openflow_normal=openflow_normal, openflow_rules=rules)
        if configs:
            public.update(next(iter(public["port_status"].values())))
    return Snapshot(info, ports, policies, public)


def port_counters(bridge, port, policy):
    stats = {}
    output = ofctl("queue-stats", bridge, port)
    for queue, size, packets, errors in re.findall(r"queue\s+(\d+):\s*bytes=(\d+|\?),\s*pkts=(\d+|\?),\s*errors=(\d+|\?)",
                                                   output):
        stats[int(queue)] = tuple(int(value) if value.isdigit() else None for value in (size, packets, errors))
    queues = [{"id": queue, "class": "goose" if queue == GOOSE_QUEUE else "default",
               **dict(zip(("bytes", "packets", "errors"), stats.get(queue, (None,) * 3)))}
              for queue in sorted(policy["queues"])]
    qdiscs = json.loads(remote_run(["sudo", "-n", "tc", "-s", "-j", "qdisc", "show", "dev", port]))
    drift = []
    if any(row["bytes"] is None or row["packets"] is None for row in queues):
        drift.append("счётчики очередей недоступны")
    if not any(row.get("root") and row["kind"] == "htb" for row in qdiscs):
        drift.append("корневая очередь HTB отсутствует")
    return {"backend": "ovsdb_linux_htb", "queues": queues, "linux_qdisc": qdiscs,
            "verified": not drift, "drift": drift}


def require_verified(public):
    issues = [item for item in (public["blocked"], *public["issues"]) if item]
    if issues:
        raise ValueError(" ".join(issues))


def restore_tc_policies(bridge, taps):
    with bridge_lock(bridge):
        current = read_qos(bridge)
        profiles = [name for name in current.ports if name in taps
                    and ovs_tc.TAG in current.ports[name]["external_ids"]]
        for name in profiles:
            row = current.ports[name]
            if (name not in current.public["ports"] or not current.public["tc_ets_supported"] or optional(row["qos"])):
                raise ValueError(f"{name}: не удалось восстановить Linux ETS, проверьте владельца порта и QoS.")
            try:
                saved = ovs_tc.read_label(row)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{name}: сохранённая политика Linux ETS недействительна.") from error
            sources = {key: saved[key] for key in ("buffer_source", "pcp_source")}
            change_qos_locked(bridge, saved["config"], current.public["revision"], port=name, preview=False,
                              template_sources=sources)
            current = read_qos(bridge)
        if profiles:
            require_verified(read_qos(bridge, counters=True).public)


def apply_template_policies(bridge, policies, *, sources=None):
    with bridge_lock(bridge):
        current = read_qos(bridge)
        target = dict(policies)
        for name, config in sorted(policies.items()):
            if config.get("backend") == ovs_tc.BACKEND:
                body = ovs_tc.config_for({key: value for key, value in config.items() if key != "goose_min_kbps"})
                target[name] = dict(body, goose_min_kbps=0)
                change_qos_locked(bridge, body, current.public["revision"], port=name, preview=False,
                                  template_sources=(sources or {}).get(name))
                current = read_qos(bridge)
        result = apply_port_policies(bridge, current, target)
        require_verified(result)
        if result["port_configs"] != target:
            raise ValueError("QoS нового коммутатора отличается от шаблона.")


def set_classifier(bridge, enabled):
    if enabled:
        ofctl("add-flow", bridge, CLASSIFIER)
    else:
        ofctl("del-flows", bridge, f"cookie={COOKIE}/-1")


def validate(desired, eligible):
    if not isinstance(desired, dict) or set(desired) not in (OFF.keys(), OFF.keys() | CISCO_FIELDS):
        raise ValueError("Ожидаются порт, выходной лимит и гарантированная скорость GOOSE.")
    limit, goose = desired["limit_kbps"], desired["goose_min_kbps"]
    if type(limit) is not int or type(goose) is not int or not 0 <= limit <= 10_000_000 or not 0 <= goose <= limit:
        raise ValueError("Укажите скорости в кбит/с. Гарантия GOOSE должна быть меньше лимита.")
    if limit == 0 and "profile_id" not in desired:
        return None
    if limit < 2 or goose == limit or desired["port"] not in eligible:
        raise ValueError("Проверьте выходной TAP, лимит и гарантию GOOSE.")
    if "profile_id" in desired:
        validate_profile(desired)
    return desired


def apply_settings(config, port, bridge, index):
    """Prepare OVSDB commands for one new managed profile."""
    labels = ["external_ids:owner=" + OWNER, "external_ids:bridge=" + bridge]
    values, bindings = [], []
    for queue_id, options in queue_options(config).items():
        alias = f"@q{index}_{queue_id}"
        values.extend(("--", f"--id={alias}", "create", "Queue", *labels,
                       *(f"other_config:{key}={value}" for key, value in options.items())))
        bindings.append(f"queues:{queue_id}={alias}")
    alias = f"@policy{index}"
    values.extend(("--", f"--id={alias}", "create", "QoS", "type=linux-htb", *labels,
                   f"other_config:max-rate={config['limit_kbps'] * 1000}", *bindings,
                   *(f"external_ids:{key}={config[key]}" for key in sorted(CISCO_FIELDS & config.keys())),
                   "--", "set", "Port", port["_uuid"], f"qos={alias}"))
    return values


def change_qos(bridge, desired, revision, *, port=None, preview=False, expected_state=None):
    # The inspector and CLI share a bridge lock on the VM.
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", bridge):
        raise ValueError("Некорректное имя моста OVS.")
    if preview:
        return change_qos_locked(bridge, desired, revision, port=port, preview=True, expected_state=expected_state)
    with bridge_lock(bridge):
        return change_qos_locked(bridge, desired, revision, port=port, preview=False, expected_state=expected_state)


def change_qos_locked(bridge, desired, revision, *, port, preview, expected_state=None, template_sources=None):
    initial = read_qos(bridge)
    if revision != initial.public["revision"]:
        raise ValueError("Конфигурация QoS изменилась. Перечитайте состояние.")
    if isinstance(desired, dict) and desired.get("backend") == ovs_tc.BACKEND:
        eligible = initial.public["ports"]
        if port not in eligible or desired.get("port") != port or not initial.public["tc_ets_supported"]:
            raise ValueError("Linux ETS требует собственный TAP и мост без внешнего OpenFlow.")
        policies = initial.policies
        if optional(initial.ports[port]["qos"]) and (port not in policies or initial.public["blocked"]):
            raise ValueError(f"{port}: внешний или неподтверждённый OVSDB QoS.")
        legacy_last = (port in policies and GOOSE_QUEUE in policies[port]["queues"] and
                       not any(GOOSE_QUEUE in value["queues"] for key, value in policies.items() if key != port))
        return ovs_tc.apply(bridge, initial.ports[port], desired, preview=preview, expected_state=expected_state,
                            remove_legacy_classifier=legacy_last, legacy_classifier=set_classifier,
                            template_sources=template_sources)
    if initial.public["blocked"]:
        raise ValueError(initial.public["blocked"])
    eligible = initial.public["ports"]
    config = validate(desired, eligible)
    before = initial.public["port_configs"]
    if port is None:
        if len(before) > 1:
            raise ValueError("Выберите порт для изменения.")
        target = {config["port"]: config} if config else {}
    else:
        if port not in eligible or (config and config["port"] != port):
            raise ValueError("Выбранный выходной порт недоступен.")
        target = dict(before)
        if config:
            target[port] = config
        else:
            target.pop(port, None)
    if preview:
        return {"before": before, "desired": target,
                "ovs": {"type": "linux-htb", "max_rate_bps": config["limit_kbps"] * 1000,
                        "queues": queue_options(config), "ethertype": "0x88b8" if config["goose_min_kbps"] else None}
                if config else None}
    return apply_port_policies(bridge, initial, target)


def apply_port_policies(bridge, initial, target):
    before = initial.public["port_configs"]
    protected = {name: p for name, p in before.items() if p.get("backend") == ovs_tc.BACKEND}
    if protected != {name: p for name, p in target.items() if p.get("backend") == ovs_tc.BACKEND}:
        raise ValueError("Порты Linux ETS настраиваются индивидуально через их собственный план.")
    before = {name: p for name, p in before.items() if name not in protected}
    target = {name: p for name, p in target.items() if name not in protected}
    if initial.public["blocked"]:
        raise ValueError(initial.public["blocked"])
    for name, policy in target.items():
        if not policy or policy.get("port") != name:
            raise ValueError("Некорректная привязка выходного QoS.")
        validate(policy, initial.public["ports"])
    touched = sorted(name for name in before.keys() | target.keys() if before.get(name) != target.get(name))
    if not touched:
        return read_qos(bridge, counters=True).public
    guard = ["--", "wait-until", "Bridge", initial.bridge["_uuid"], "controller=[]",
             "ports=" + as_set(members(initial.bridge["ports"]))]
    values = []
    for index, name in enumerate(touched):
        current = initial.ports[name]
        qdiscs = json.loads(remote_run(["sudo", "-n", "tc", "-j", "qdisc", "show", "dev", name]))
        if any(row.get("root") and
               not ((row["kind"] in {"noqueue", "fq", "fq_codel", "pfifo_fast"} and row["handle"] == "0:")
                    or (row["kind"] == "htb" and name in before)) for row in qdiscs):
            raise ValueError(f"{name}. На порту уже настроена внешняя выходная очередь.")
        guard.extend(("--", "wait-until", "Port", current["_uuid"], "qos=" + as_set(members(current["qos"]))))
        if name in target:
            values.extend(apply_settings(target[name], current, bridge, index))
        else:
            values.extend(("--", "clear", "Port", current["_uuid"], "qos"))
    old_flow = any(config["goose_min_kbps"] for config in before.values())
    new_flow = any(config["goose_min_kbps"] for config in target.values())
    ovs(*guard, *values)
    applied = None
    try:
        applied = read_qos(bridge)
        if old_flow != new_flow:
            set_classifier(bridge, new_flow)
        result = read_qos(bridge, counters=True).public
        port_status = [result["port_status"][name] for name in target if name not in protected]
        if (result["port_configs"] != (target | protected) or result["issues"] or result["blocked"]
                or any(queue["bytes"] is None for item in port_status
                       for queue in item["queues"])
                or any(not any(row.get("root") and row["kind"] == "htb" for row in item["linux_qdisc"])
                       for item in port_status)):
            raise ValueError("OVS и Linux не подтвердили действующие очереди.")
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        restore = []
        for name in touched:
            identifier = initial.ports[name]["_uuid"]
            if name in before:
                restore.extend(("--", "set", "Port", identifier, "qos=" + initial.policies[name]["_uuid"]))
            else:
                restore.extend(("--", "clear", "Port", identifier, "qos"))
        ovs(*restore)
        if old_flow != new_flow:
            set_classifier(bridge, old_flow)
        if applied:
            cleanup(applied.policies, touched)
        raise
    cleanup(initial.policies, touched)
    return result


def cleanup(policies, ports):
    for name in ports:
        if qos := policies.get(name):
            try:
                ovs("--", "destroy", "QoS", qos["_uuid"],
                    *(value for queue in qos["queues"].values() for value in ("--", "destroy", "Queue", queue)))
            except (OSError, subprocess.SubprocessError):
                logging.warning("Could not remove obsolete QoS objects for %s", qos["_uuid"])
