"""Project-wide readback and transactional QoS changes for the two NPS stands."""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import NamedTemporaryFile

from lab_ovs import apply_bridge, bridge_lock, read_bridge, validate_config
from lab_qos import change_qos_locked, read_qos
from ovs_profiles import nps_presets, nps_project_ports
from ovs_tc import base_tree, config_for, requested_config
from ovs_templates import read_template, remap_mirror


_SIGNING_KEY = secrets.token_bytes(32)
ERRORS = (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError)


class ProjectConflict(ValueError):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = {"error": str(message), **details}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def state_path(panel):
    return panel.args.state / panel.args.project / "project-qos.json"


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def durable_json(path, data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(dir=path.parent,delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(canonical(data))
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(temp,path)
            sync_directory(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def clear_journal(path):
    path.unlink()
    sync_directory(path.parent)


def default_intent():
    return {"version": 1, "profile_id": "nps-100", "policies": {}, "exceptions": {}, "bridges": {}, "original_bridges": {}}


def profile_config(profile_id, port):
    for preset in nps_presets():
        if preset["id"] == profile_id:
            return config_for(dict(preset["config"], port=port))
    raise ValueError(f"Неизвестный профиль проекта: {profile_id}")


def intent_for(panel):
    try:
        intent = json.loads(state_path(panel).read_bytes())
    except FileNotFoundError:
        return default_intent()
    if (not isinstance(intent, dict) or set(intent) - {"common_config"} != set(default_intent()) or intent["version"] != 1
            or ("common_config" in intent and not isinstance(intent["common_config"], dict))
            or intent["profile_id"] not in {p["id"] for p in nps_presets()}
            or any(not isinstance(intent[k], dict) for k in ("policies", "exceptions", "bridges","original_bridges"))):
        raise ValueError("Повреждён сохранённый профиль проекта.")
    return intent


def expected(intent, port):
    fallback = inherited(intent, port)
    cfg = intent["exceptions"].get(port, intent["policies"].get(port, fallback))
    if cfg is None:
        return None
    if cfg.get("port") != port:
        raise ValueError(f"{port}: неверная привязка сохранённой политики.")
    return config_for(cfg)


def inherited(intent, port):
    if "common_config" in intent:
        return config_for(dict(intent["common_config"], port=port))
    return profile_config(intent["profile_id"], port)


def read_config(public, port):
    config = public["port_configs"].get(port)
    if config is None:
        return None
    return {k: v for k, v in config.items() if k != "goose_min_kbps" or config.get("backend") != "tc-ets"}


def policy_fields(config):
    # These three fields are model references, independent of Linux forwarding.
    return {k: v for k, v in (config or {}).items() if k not in {"profile_id", "media", "speed_mbps"}}


def hard_drift(status):
    problems = list(status.get("drift", []))
    if status.get("verified") is not True:
        problems.append("kernel_unverified")
    kernel = status.get("kernel", {})
    offload = kernel.get("offload", {})
    for key in ("rx", "tx", "gro", "tso", "gso"):
        if offload.get(key, {}).get("enabled") is not False:
            problems.append("offload_" + key)
    if any(entry.get("kind") == "fq_codel" for entry in kernel.get("qdiscs", [])):
        problems.append("fq_codel")
    if status.get("effective", {}).get("ovs_priority_tags", {}).get("value") != "always":
        problems.append("priority_tags")
    if status.get("ovs_qos") != []:
        problems.append("Port.qos")
    if status.get("openflow_normal") is not True:
        problems.append("actions=NORMAL")
    return list(dict.fromkeys(problems))


def inventory(panel):
    nodes = panel.request("nodes")
    bridges = panel.scenario_bridges(nodes)
    snapshots, members = panel.scenario_ports(nodes, bridges)
    mappings = panel.switch_mappings(nodes)
    names = {node["node_id"]: node["name"] for node in nodes}
    peers, ordinals = {}, {}
    for (node_id, ordinal), port in mappings.items():
        ordinals[port] = [node_id, ordinal]
    for link in panel.request("links"):
        end, port = panel.switch_end(link, mappings)
        if port:
            others = [names.get(n["node_id"]) for n in link["nodes"] if n != end]
            if len(others) == 1:
                peers[port] = others[0]
    link = panel.kernel_link(nodes, bridges)
    if link:
        for end, other in (link["ends"], link["ends"][::-1]):
            peers[end["tap"]] = other["name"]
    return snapshots, members, peers, ordinals


def collect(panel, intent=None):
    project = panel.args.project
    wiring = nps_project_ports(project)
    if not wiring:
        raise LookupError("Проектный профиль доступен для звезды и каскада НПС.")
    issues, ports, revisions, configurations, topology_issues = [], [], {}, {}, []
    manifest = {port: bridge for bridge, names in wiring.items() for port in names}
    if intent is None:
        intent = intent_for(panel)
    unknown = (set(intent["policies"]) | set(intent["exceptions"])) - set(manifest)
    if unknown:
        issues.append("Неизвестные порты в ожидаемой конфигурации: " + ", ".join(sorted(unknown)))
    snapshots, members, peers, ordinals = inventory(panel)
    if members != manifest or set(snapshots) != set(wiring):
        topology_issues.append("Состав рабочих портов GNS3/OVS отличается от каталога НПС.")
    for bridge, names in wiring.items():
        if bridge not in snapshots:
            topology_issues.append(f"{bridge}: отсутствует мост проекта.")
            continue
        top = snapshots[bridge]
        qos = read_qos(bridge, counters=True).public
        revisions[bridge] = [top.revision, qos["revision"]]
        configurations[bridge] = top.config
        if bridge in intent["bridges"] and top.config != intent["bridges"][bridge]:
            issues.append(f"{bridge}: VLAN, policing или зеркало отличаются от сохранённого шаблона.")
        if qos.get("blocked"):
            topology_issues.append(f"{bridge}: {qos['blocked']}")
        issues.extend(f"{bridge}: {v}" for v in qos.get("issues", []))
        if set(qos["ports"]) != set(names):
            topology_issues.append(f"{bridge}: состав доступных выходов OVS отличается от каталога.")
        for port in names:
            cfg = read_config(qos, port)
            target = expected(intent, port)
            status = qos.get("port_status", {}).get(port, {})
            drift = hard_drift(status)
            if not cfg or cfg.get("offload_profile") != "measurement":
                drift.append("measurement_profile")
            if policy_fields(cfg) != policy_fields(target):
                drift.append("configured_policy")
            if not peers.get(port):
                drift.append("missing_peer")
                topology_issues.append(f"{port}: не найден узел на рабочем подключении.")
            issues.extend(f"{port}: {v}" for v in drift)
            ports.append({"port":port, "bridge":bridge, "peer":peers.get(port), "ordinal":ordinals.get(port),
                          "config":cfg, "expected":target, "verified":not drift, "drift":drift,
                          "exception":port in intent["exceptions"], "status":status,
                          "identity":{"bridge_uuid":top.bridge["_uuid"], "port_uuid":top.ports.get(port,{}).get("_uuid"),
                                      "boot_id":status.get("kernel",{}).get("boot_id"),
                                      "ifindex":status.get("kernel",{}).get("ifindex")},
                          "sources":qos.get("setting_sources", {}).get(port)})
    issues.extend(topology_issues)
    stable = [project, intent, revisions, members, ordinals, peers, sorted(issues),
              [[r["port"],r["status"].get("state_revision"),r["status"].get("openflow_normal")] for r in ports]]
    sample_port = next(iter(manifest))
    common = {key: value for key, value in inherited(intent, sample_port).items() if key != "port"}
    return {"project_id":project, "profile_id":intent["profile_id"], "profiles":nps_presets(),
            "common_config":common, "common_write":"/common-qos",
            "templates":panel.list_switch_templates()["templates"], "ports":ports,
            "preflight":{"passed":not issues, "violations":issues},
            "revision":sha256(canonical(stable)).hexdigest(), "bridge_revisions":revisions, "topology_issues":topology_issues,
            "bridge_configs":configurations, "intent":intent}


def get(panel):
    if not nps_project_ports(panel.args.project):
        raise LookupError("Проектный профиль доступен для звезды и каскада НПС.")
    try:
        matrix = collect(panel)
        journal = state_path(panel).with_suffix(".pending.json")
        if journal.exists():
            matrix["preflight"]["passed"] = False
            matrix["preflight"]["violations"].append("Не подтверждено завершение транзакции проектного QoS.")
            matrix["pending"] = json.loads(journal.read_bytes())
        return matrix
    except ERRORS as error:
        return {"project_id":panel.args.project, "revision":None, "profile_id":None, "profiles":nps_presets(),
                "ports":[], "templates":[], "preflight":{"passed":False, "violations":[str(error)]}}


def extra_ordinal(mappings):
    return max((p["port_number"] for p in mappings), default=-1) + 1


def read_view(panel, mode, snapshots):
    if mode not in ("summary", "full"):
        raise ValueError("Режим чтения QoS должен быть summary или full.")
    project = panel.args.project
    if not nps_project_ports(project):
        raise LookupError("Проектный профиль доступен для звезды и каскада НПС.")
    key = (project, "project-qos")
    if mode == "full":
        def observe():
            result = get(panel)
            return dict(result, readback_at=datetime.now(timezone.utc).isoformat())
        return snapshots.read(key, observe, fresh=True)
    intent = intent_for(panel)
    readback = snapshots.peek(key)
    if readback is not None and readback.get("intent") != intent:
        readback = None
    return {"project_id": project, "intent": intent, "intent_revision": sha256(canonical(intent)).hexdigest(),
            "revision": readback.get("revision") if readback else None,
            "readback_at": readback.get("readback_at") if readback else None, "readback": readback}


def template_plan(panel, matrix, intent, request):
    template = read_template(panel.switch_templates, request["template_id"], presets=panel.switch_presets)
    target = request.get("bridge")
    configs = matrix["bridge_configs"]
    if "bridge" in request and target not in configs:
        raise ValueError("Шаблон указывает недоступный мост проекта.")
    sources, mapping = {}, {}
    for bridge in ([target] if target else sorted(configs)):
        rows = [r for r in matrix["ports"] if r["bridge"] == bridge]
        native = [(r["ordinal"][1],r["port"]) for r in rows if r["ordinal"]]
        direct = [r["port"] for r in rows if not r["ordinal"]]
        if len(direct) == 1:
            native.append((extra_ordinal([{"port_number":i} for i,_ in native]),direct[0]))
        specifications = template["ports"]
        repeat = (len(specifications) != len(rows) and specifications and template.get("mirror") is None
                  and len({canonical({k:v for k,v in spec.items() if k != "label"}) for spec in specifications}) == 1)
        if ((len(specifications) != len(rows) and not repeat) or len(native) != len(rows)
                or len({i for i,_ in native}) != len(rows) or set(configs[bridge]["ports"]) != {p for _,p in native}):
            raise ValueError(f"{bridge}: шаблон содержит {len(template['ports'])} портов, проект содержит {len(rows)}; "
                             "требуется однозначное соответствие всех порядковых портов.")
        mapping[bridge] = []
        dest = deepcopy(configs[bridge])
        ports = {rank: p for rank, (_, p) in enumerate(sorted(native))}
        try:
            dest["mirror"] = remap_mirror(template["mirror"], ports)
        except (KeyError, TypeError) as error:
            raise ValueError(f"{bridge}: зеркало ссылается на отсутствующий порт шаблона.") from error
        if dest["mirror"] and dest["mirror"]["output"] in ports.values():
            raise ValueError(f"{bridge}: зеркало отведёт обязательный рабочий выход под мониторинг.")
        for i, spec in enumerate([specifications[0]] * len(rows) if repeat else specifications):
            port = ports[i]
            row = next(r for r in rows if r["port"] == port)
            mapping[bridge].append({"ordinal":i,"template_ordinal":0 if repeat else i,
                                    "replicated":bool(repeat),"label":spec["label"],"port":port})
            if spec["qos"] is not None and (not isinstance(spec["qos"],dict) or spec["qos"].get("backend") != "tc-ets"):
                raise ValueError(f"{port}: шаблон использует отдельный backend OVSDB. "
                                 "Проектная транзакция поддерживает Linux ETS и снятие политики.")
            if spec["settings"] is not None:
                # Legacy templates may precede the priority_tags field. Keep the existing setting in that case.
                dest["ports"][port] = dict(dest["ports"][port], **spec["settings"])
            cfg = spec["qos"]
            intent["policies"][port] = (config_for(dict({k:v for k,v in cfg.items() if k != "goose_min_kbps"},port=port))
                                        if cfg else None)
            if (cfg and cfg.get("offload_profile") == "measurement"
                    and dest["ports"][port].get("priority_tags") != "always"):
                raise ValueError(f"{port}: два поля шаблона противоречат друг другу: measurement и priority-tags.")
            intent["exceptions"].pop(port,None)
            if "qos_sources" in spec:
                sources[port] = spec["qos_sources"]
        if errors := validate_config(dest, configs[bridge]):
            raise ValueError(" ".join(errors))
        intent["original_bridges"].setdefault(bridge,deepcopy(configs[bridge]))
        intent["bridges"][bridge] = dest
    return mapping, sources


def update_common(intent, current, request):
    if set(request) != {"config", "overwrite_exceptions"} or type(request["overwrite_exceptions"]) is not bool:
        raise ValueError("Нужны общий config и явный выбор overwrite_exceptions.")
    body = request["config"]
    if not isinstance(body, dict) or set(body) & {"port", "profile_id", "media", "speed_mbps"}:
        raise ValueError("Общий профиль содержит индивидуальные реквизиты порта.")
    if not current:
        raise ValueError("В проекте отсутствуют рабочие выходы.")
    port = next(iter(current))
    config = requested_config(dict(body, port=port), inherited(intent, port))
    if config["limit_kbps"] <= 0:
        raise ValueError("Общему сетевому профилю нужна положительная скорость.")
    # Keep explicit exceptions and legacy template-specific settings, including an unmanaged output.
    # Common QoS never writes a bridge's VLAN or mirror configuration.
    preserved = {}
    if not request["overwrite_exceptions"]:
        for name in current:
            target = expected(intent, name)
            if (name in intent["exceptions"] or policy_fields(target) != policy_fields(inherited(intent, name))):
                preserved[name] = target
    intent["exceptions"] = preserved
    intent["policies"] = {}
    intent["common_config"] = {k:v for k,v in config.items() if k != "port"}
    # Preserve the older preset representation if the requested policy matches it.
    for preset in nps_presets():
        if profile_config(preset["id"], port) == config:
            intent["profile_id"] = preset["id"]
            del intent["common_config"]
            break


def make_plan(panel, matrix, request, *, common=False):
    intent = deepcopy(matrix["intent"])
    current = {row["port"]:row for row in matrix["ports"]}
    mapping, sources = {}, {}
    if common:
        if any(matrix["bridge_configs"].get(b) != cfg for b,cfg in intent["bridges"].items()):
            raise ProjectConflict("VLAN или зеркало изменились. Сверьте мосты перед общей настройкой очередей.")
        update_common(intent, current, request)
    elif set(request) == {"profile_id"}:
        if request["profile_id"] not in {p["id"] for p in nps_presets()}:
            raise ValueError("Неизвестный профиль проекта.")
        restore = deepcopy(intent["original_bridges"])
        intent = default_intent()
        intent["bridges"] = restore
        intent["profile_id"] = request["profile_id"]
    elif set(request) in ({"template_id"}, {"template_id","bridge"}):
        mapping, sources = template_plan(panel, matrix, intent, request)
    elif set(request) in ({"port","exception"}, {"port","exception","config"}):
        port = request["port"]
        if port not in current or type(request["exception"]) is not bool:
            raise ValueError("Укажите рабочий порт проекта и явный режим исключения.")
        if request["exception"]:
            cfg = request.get("config")
            if not isinstance(cfg,dict) or cfg.get("port",port) != port:
                raise ValueError("Порт и конфигурация исключения должны совпадать.")
            desired = requested_config(dict(cfg,port=port), current[port]["config"] or {})
            baseline = intent["policies"].get(port, inherited(intent,port))
            if policy_fields(desired) == policy_fields(baseline):
                intent["exceptions"].pop(port,None)
            else:
                intent["exceptions"][port] = desired
        elif "config" in request:
            raise ValueError("При снятии исключения действует профиль проекта.")
        else:
            intent["exceptions"].pop(port,None)
    else:
        raise ValueError("Укажите профиль, сохранённый шаблон или явное исключение порта.")
    diff = []
    for port,row in current.items():
        target = expected(intent, port)
        if target and port not in intent["policies"]:
            if "common_config" in intent and "offload_profile" not in target:
                target = dict(target,offload_profile=None)
            target = requested_config(target,row["config"] or {})
        if (not common and "template_id" not in request and port in intent["exceptions"]
                and (not target or target.get("offload_profile") != "measurement" or target["limit_kbps"] <= 0)):
            raise ValueError(f"{port}: рабочему выходу нужен положительный лимит и измерительный offload.")
        fields = sorted(k for k in set(target or {}) | set(row["config"] or {})
                        if (target or {}).get(k) != (row["config"] or {}).get(k))
        diff.append({"bridge":row["bridge"],"port":port,"before":row["config"],"after":target,
                     "changes":fields,"kernel_drift":hard_drift(row["status"]),
                     "state_revision":row["status"].get("state_revision")})
    bridges = {b:{"before":matrix["bridge_configs"][b],"after":v}
               for b,v in intent["bridges"].items() if v != matrix["bridge_configs"][b]}
    digest = hmac.new(_SIGNING_KEY, canonical([matrix["revision"],request,intent,mapping,sources]),sha256).hexdigest()
    warnings=[f"{row['port']}: без измерительного профиля preflight отклонит запуск."
              for row in diff if (row["after"] or {}).get("offload_profile") != "measurement"]
    return {"preview":True,"token":digest,"revision":matrix["revision"],"diff":diff,"bridge_changes":bridges,
            "measurement_warnings":warnings,
            "mapping":mapping,"sources":sources,"intent":intent}


def set_port(bridge, port, desired, kernel_revision, sources=None):
    current = read_qos(bridge).public
    previous = read_config(current,port)
    if not desired and not previous:
        return
    if previous and previous.get("backend") != "tc-ets":
        raise ValueError(f"{port}: транзакция не управляет отдельной политикой OVSDB.")
    if desired:
        body = dict(desired)
        for key in ("profile_id", "media", "speed_mbps", "offload_profile"):
            body.setdefault(key,None)
    else:
        body = {"port":port,"backend":"tc-ets","limit_kbps":0}
    change_qos_locked(bridge,body,current["revision"],port=port,preview=False,
                      expected_state=kernel_revision,template_sources=sources)


def set_bridge(bridge, desired):
    initial = read_bridge(bridge)
    if errors := validate_config(desired,initial.config):
        raise ValueError(" ".join(errors))
    if len(initial.mirrors) != int(initial.mirror is not None):
        raise ValueError(f"{bridge}: внешнее зеркало не принадлежит шаблону.")
    apply_bridge(initial,desired)
    if read_bridge(bridge).config != desired:
        raise ValueError(f"{bridge}: OVS не подтвердил VLAN, policing или зеркало.")


def verify_rollback_identity(bridge, rows):
    observed = read_bridge(bridge)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    for row in rows:
        identity = row["identity"]
        iface = Path("/sys/class/net") / row["port"] / "ifindex"
        if (identity["bridge_uuid"] != observed.bridge["_uuid"] or
                identity["port_uuid"] != observed.ports.get(row["port"],{}).get("_uuid") or
                identity["boot_id"] != boot or not iface.exists() or identity["ifindex"] != int(iface.read_text())):
            raise ValueError(f"{row['port']}: изменился экземпляр OVS или Linux, откат на новый интерфейс запрещён.")


def rollback(panel, before, undo, report):
    errors = []
    for kind, name, data in reversed(undo):
        try:
            if kind == "port":
                row = data
                verify_rollback_identity(row["bridge"],[row])
                set_port(row["bridge"],name,row["config"],None,row["sources"])
            else:
                verify_rollback_identity(name,[r for r in before["ports"] if r["bridge"]==name])
                set_bridge(name,data)
            report.append({"action":"rollback","target":name,"ok":True})
        except ERRORS as error:
            errors.append(f"{name}: {error}")
            report.append({"action":"rollback","target":name,"ok":False,"error":str(error)})
    try:
        restored = collect(panel,before["intent"])
        if restored["revision"] != before["revision"]:
            errors.append("Итоговые ревизии OVS, ядра или портов отличаются от исходных.")
    except ERRORS as error:
        errors.append(str(error))
    return errors


def reversible(row):
    status = row["status"]
    if status.get("ovs_qos") != [] or status.get("openflow_normal") is not True:
        return False
    cfg = row["config"]
    if cfg is None:
        kernel = status.get("kernel",{})
        return bool(status.get("state_revision") and "qdiscs" in kernel and base_tree(kernel))
    if cfg.get("backend") != "tc-ets" or status.get("verified") is not True:
        return False
    return cfg.get("offload_profile") != "measurement" or not hard_drift(status)


def operational_errors(matrix, intent):
    problems = list(matrix.get("topology_issues",[]))
    for row in matrix["ports"]:
        wanted = expected(intent,row["port"])
        if not reversible(row) or policy_fields(row["config"]) != policy_fields(wanted):
            problems.append(row["port"])
    problems.extend(b for b,cfg in intent["bridges"].items() if matrix["bridge_configs"].get(b) != cfg)
    return problems


def recovery_values(matrix):
    return {r["port"]:{"bridge":r["bridge"],"config":r["config"],"sources":r["sources"],
                        "kernel_revision":r["status"].get("state_revision"),
                        "kernel_drift":hard_drift(r["status"]),
                        "offload":{k:v.get("enabled") for k,v in r["status"].get("kernel",{}).get("offload",{}).items()},
                        "ovs_qos":r["status"].get("ovs_qos"),
                        "priority_tags":r["status"].get("effective",{}).get("ovs_priority_tags",{}).get("value")}
            for r in matrix["ports"]}


def reconcile(panel, current):
    """Only callers holding the scenario, topology and all bridge locks may clear this journal."""
    path = state_path(panel).with_suffix(".pending.json")
    if not path.exists():
        return None
    data = json.loads(path.read_bytes())
    if current["intent"] == data["intent_before"] and current["revision"] == data["revision"]:
        clear_journal(path)
        return "original_verified"
    planned = data["plan"]["intent"]
    if (current["intent"] == planned and current["revision"] == data.get("verified_revision")
            and not operational_errors(current,planned)):
        clear_journal(path)
        return "commit_verified"
    observed = recovery_values(current)
    saved = data.get("ports_before",{})
    target = {r["port"]:r["after"] for r in data["plan"]["diff"]}
    ports = {p:{"original":saved.get(p),"observed":observed.get(p),"planned":target.get(p)}
             for p in sorted(set(saved)|set(observed)) if saved.get(p) != observed.get(p)}
    original_bridges = data.get("bridges_before",{})
    bridges = {b:{"original":original_bridges.get(b),"observed":current["bridge_configs"].get(b),
                  "planned":planned["bridges"].get(b)}
               for b in sorted(set(original_bridges)|set(current["bridge_configs"]))
               if original_bridges.get(b) != current["bridge_configs"].get(b)}
    raise ProjectConflict("После прерывания доказано частичное состояние. Сверьте перечисленные порты и настройки "
                          "мостов с исходной конфигурацией, затем повторите preview и apply.",
                          recovery={"journal":str(path),"writes":data.get("writes",[]),"ports":ports,
                                    "bridges":bridges,"topology_issues":current.get("topology_issues",[]),
                                    "original_revision":data["revision"],"observed_revision":current["revision"],
                                    "original_intent":data["intent_before"],"observed_intent":current["intent"]})


def commit(panel, before, plan):
    rows = {r["port"]:r for r in before["ports"]}
    undo, report = [], []
    state = state_path(panel)
    journal = state.with_suffix(".pending.json")
    if journal.exists():
        raise ProjectConflict("Есть незавершённая транзакция QoS.", recovery=json.loads(journal.read_bytes()))
    # Unknown or broken state cannot be restored exactly after a later write fails.
    # An intentional profile difference may be adopted, but a broken kernel readback is never a baseline.
    if before.get("topology_issues") or any(not reversible(row) for row in rows.values()) or set(rows) != {
            p for ports in nps_project_ports(panel.args.project).values() for p in ports}:
        raise ProjectConflict("Сначала восстановите подтверждённое исходное состояние всех выходов.",
                              preflight=before["preflight"])
    had_intent = state.exists()
    journal_state = {"revision":before["revision"],"intent_before":before["intent"],"plan":plan,
                     "ports_before":recovery_values(before),"bridges_before":before["bridge_configs"],"writes":[]}
    durable_json(journal,journal_state)
    def starting(kind, name):
        journal_state["writes"].append({"kind":kind,"target":name})
        durable_json(journal,journal_state)
    try:
        for bridge in plan["intent"]["bridges"]:
            undo.append(("bridge",bridge,before["bridge_configs"][bridge]))
        for record in plan["diff"]:
            port = record["port"]
            row = rows[port]
            source_change = port in plan["sources"] and row["sources"] != plan["sources"][port]
            if not (record["changes"] or source_change):
                report.append({"action":"unchanged","target":port,"ok":True})
                continue
            undo.append(("port",port,row))
            starting("port",port)
            set_port(row["bridge"],port,record["after"],record["state_revision"],plan["sources"].get(port))
            report.append({"action":"apply","target":port,"ok":True})
        # Releasing an ETS measurement label may restore its original priority-tags.
        # Apply the explicit VLAN/mirror settings only after the QoS transition.
        for bridge, target in plan["intent"]["bridges"].items():
            if read_bridge(bridge).config != target:
                starting("bridge",bridge)
                set_bridge(bridge,target)
                report.append({"action":"apply","target":bridge,"ok":True})
        after = collect(panel,plan["intent"])
        if mismatch := operational_errors(after,plan["intent"]):
            raise ValueError("Итоговый readback не подтвердил план. " + ", ".join(mismatch))
        journal_state["verified_revision"] = after["revision"]
        durable_json(journal,journal_state)
        durable_json(state,plan["intent"])
    except ERRORS as failure:
        report.append({"action":"failed","error":str(failure),"target":undo[-1][1] if undo else None})
        recovery_errors = rollback(panel,before,undo,report)
        try:
            if not had_intent and state.exists():
                clear_journal(state)
            elif had_intent and intent_for(panel) != before["intent"]:
                durable_json(state,before["intent"])
            if collect(panel)["revision"] != before["revision"]:
                recovery_errors.append("Фактические состояние и сохранённый intent не совпадают с исходными.")
        except ERRORS as error:
            recovery_errors.append(str(error))
        if not recovery_errors:
            clear_journal(journal)
        else:
            durable_json(journal,dict(journal_state,report=report,recovery_errors=recovery_errors))
        raise ProjectConflict(f"Применение не завершилось: {failure}",applied=False,report=report,
                              rollback_verified=not recovery_errors,rollback_errors=recovery_errors) from failure
    clear_journal(journal)
    return dict(after,applied=True,report=report)


def post(panel, body, terminal, *, common=False):
    if type(body.get("preview")) is not bool:
        raise ValueError("Требуется preview: true либо preview: false с токеном проверки.")
    is_preview = body["preview"]
    token = body.get("token")
    if ("token" in body if is_preview else not isinstance(token,str) or len(token) != 64):
        raise ValueError("Проверьте план и передайте его токен.")
    request = {k:v for k,v in body.items() if k not in {"preview","token"}}
    if is_preview:
        return make_plan(panel,collect(panel),request,common=common)
    with ExitStack() as locks:
        for lock in (panel.scenario_runs.lock,panel.topology_lock,panel.ovs_lock):
            locks.enter_context(lock)
        if (active := panel.scenario_runs.status()) and active["status"] not in terminal:
            raise ProjectConflict("Дождитесь завершения прогона перед изменением OVS.")
        for bridge in sorted(nps_project_ports(panel.args.project)):
            locks.enter_context(bridge_lock(bridge))
        current = collect(panel)
        recovered = reconcile(panel,current)
        plan = make_plan(panel,current,request,common=common)
        if not hmac.compare_digest(token,plan["token"]):
            raise ProjectConflict("Тело команды, шаблон или исходное состояние изменились. Повторите preview.",
                                  recovery=recovered)
        return dict(commit(panel,current,plan),recovery=recovered)
