"""Report phased GOOSE schedule, network and application timing from an isolated run."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID

from dataset_summary import ASDR_METHOD, _asdr_cohort
from goose_timing import MS, TT6_LIMIT_NS, TT6_STREAM, tt6_delivery
from lab_delivery import stream_signature
from mandatory_checks import TAP_LIMIT_MS, combined_status, schedule_check
from reconcile_goose_capture import parse_log
from timed_scenario import analyze as analyze_plan


FORMAT = "goose-redundancy-timing/v1"
APP_LIMIT_MS = TT6_LIMIT_NS // MS
OUTCOMES = ("on_time", "late", "not_observed", "unverified")
EVIDENCE_ERRORS = (KeyError, TypeError, ValueError, OSError)


def read_json(path):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: ожидается JSON-объект.")
    return data


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def node_path(folder, node, suffix):
    if not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", node):
        raise ValueError(f"Недопустимый идентификатор устройства: {node!r}")
    return folder / (node + suffix)


def observation_bounds(manifest):
    bounds = manifest["observer_start_mono_ns"], manifest["observer_stop_mono_ns"]
    if not all(type(value) is int for value in bounds) or not 0 < bounds[0] < bounds[1]:
        raise ValueError("Некорректны границы наблюдения по CLOCK_MONOTONIC гостя.")
    return bounds


def fault_phases(faults, observation, *, mechanism="carrier"):
    """Use only intervals between link confirmations, excluding transition bounds."""
    if mechanism not in ("carrier", "gns3_link_suspend"):
        raise ValueError("Неизвестный механизм проверки отказа линии.")
    phases, transitions = [], []
    start, stop = observation
    previous = "baseline"
    ids = {previous}
    lanes = set()
    for fault in faults:
        lane, name = fault["lane"], fault["id"]
        if lane not in {"a", "b"} or not isinstance(name, str) or not name:
            raise ValueError("Некорректна идентификация ветви отказа.")
        restored = f"after_{name}"
        if name in ids or restored in ids:
            raise ValueError("Повторяется идентификатор фазы отказа.")
        down, up = fault["down"], fault["up"]
        down_before, down_after = down["before_ns"], down["after_ns"]
        up_before, up_after = up["before_ns"], up["after_ns"]
        stamps = (down_before, down_after, up_before, up_after)
        if (any(type(stamp) is not int for stamp in stamps)
                or not start < down_before <= down_after < up_before <= up_after < stop):
            raise ValueError(f"Фаза {name} не подтверждена упорядоченными границами переключения.")
        if mechanism == "gns3_link_suspend":
            UUID(fault["link_id"])
            if down["suspend"] is not True or up["suspend"] is not False:
                raise ValueError(f"Фаза {name} не подтверждена состояниями Suspend и Resume в GNS3.")
        elif (any(type(item["carrier"]) is not int for item in (down, up))
              or (down["carrier"], up["carrier"]) != (0, 1)):
            raise ValueError(f"Фаза {name} не подтверждена измерениями carrier.")
        phases.extend((dict(id=previous, start_ns=start, end_ns=down_before, lane_down=None),
                       dict(id=name, start_ns=down_after, end_ns=up_before, lane_down=lane)))
        transitions.extend((dict(fault=name, direction="down", bounds_ns=[down_before, down_after]),
                            dict(fault=name, direction="up", bounds_ns=[up_before, up_after])))
        start, previous = up_after, restored
        ids.update((name, restored))
        lanes.add(lane)
    phases.append(dict(id=previous, start_ns=start, end_ns=stop, lane_down=None))
    return dict(status="verified" if lanes == {"a", "b"} else "unverified", mechanism=mechanism,
                phases=phases, transitions=transitions, covered_lanes=sorted(lanes))


def phase_at(phases, start, end):
    return next((row["id"] for row in phases if row["start_ns"] <= start <= end < row["end_ns"]), None)


def read_plan(folder, devices):
    journal = folder / "timed-plan.jsonl"
    with journal.open(encoding="utf-8") as handle:
        created = json.loads(handle.readline())
    expected = created["targets"]
    logs = {}
    for node, target in expected.items():
        if any(devices[node][field] != target[field] for field in ("container", "run")):
            raise ValueError(f"{node}: цель плана и идентификаторы прогона расходятся.")
        path = node_path(folder, node, ".log")
        if path.is_file():
            logs[node] = path
    result = analyze_plan(journal, logs)
    if digest(folder / "scenario.json") != result["scenario_sha256"]:
        raise ValueError("Записанный сценарий отличается от сценария, загруженного в устройства.")
    return result, created


def clocks(folder, created, observation):
    before, after = (read_json(folder / name) for name in ("clock-before.json", "clock-after.json"))
    plan = created["clocks"]
    host = ("boot_id", "time_namespace", "monotonic_offset_ns")
    if (not before["boot_id"] or any(before[key] != last[key] for key in host for last in (after, plan))
            or type(before["monotonic_offset_ns"]) is not int):
        raise ValueError("Метки плана и прогона относятся к разным монотонным часам гостя.")
    if not (0 < before["mono_before_ns"] <= before["mono_after_ns"] <= observation[0]
            < observation[1] <= after["mono_before_ns"] <= after["mono_after_ns"]):
        raise ValueError("Снимки часов не охватывают подтверждённое окно наблюдения.")
    return before, after


def device_offset(node, device, first, last, plan=None):
    target = first["tap_clocks"][node]
    snapshots = (first, last) if plan is None else (first, last, plan)
    if (target["boot_id"] != first["boot_id"] or type(target["monotonic_offset_ns"]) is not int
            or any(row["tap_clocks"][node] != target or row["containers"][node] != device["container"]
                   for row in snapshots)):
        raise ValueError(f"{node}: привязка контейнера или его монотонные часы изменились.")
    return target["monotonic_offset_ns"] - first["monotonic_offset_ns"]


def measured_steps(plan, phases):
    steps = []
    for group in (plan or {}).get("groups", ()):
        deadline = group["host_deadline_ns"]
        for step in group["steps"]:
            row = dict(step, deadline_ns=deadline, scheduled_phase=phase_at(phases, deadline, deadline),
                       phase=None, assessment_phase=None)
            if "decision_lateness_ns" in step:
                row["decision_ns"] = deadline + step["decision_lateness_ns"]
            if row["status"] == "no_change":
                row["phase"] = phase_at(phases, row["decision_ns"], row["decision_ns"])
            if row["status"] == "applied":
                start, end = (deadline + late for late in step["apply_lateness_ns"])
                row["apply_ns"] = [start, end]
                row["phase"] = phase_at(phases, start, end)
                row["assessment_phase"] = phase_at(phases, start, end + TT6_LIMIT_NS)
            steps.append(row)
    return steps


def endpoint_log(folder, node, device):
    config = read_json(node_path(folder, node, ".config.json"))
    log, rx = parse_log(node_path(folder, node, ".log"), config, include_timing=True)
    if log["run"] != device["run"]:
        raise ValueError(f"{node}: журнал принадлежит другому запуску устройства.")
    timing = [row for row in log.pop("timing_events") if row["stream"] == TT6_STREAM]
    if (sum(row["event"] == "RX_FRAME_ACCEPTED" and row["stream"] == TT6_STREAM for row in rx)
            != sum(row["event"] == "RX_FRAME_ACCEPTED" for row in timing)):
        raise ValueError(f"{node}: неполны точные метки приёма в журнале.")
    return config, timing, log


def source_evidence(folder, publisher, device, identity, plan, created, steps, first, last):
    config, timing, log = endpoint_log(folder, publisher, device)
    matches = [row for row in config["publications"] if row["stream_id"] == TT6_STREAM]
    if len(matches) != 1:
        raise ValueError(f"В конфигурации издателя нужна одна публикация {TT6_STREAM}.")
    publication = matches[0]
    appid = identity["appid"]
    appid = int(appid, 0) if isinstance(appid, str) else appid
    wire_identity = dict(identity, appid=appid)
    if any(publication["goose"][key] != wire_identity[key]
           for key in ("appid", "gocb_ref", "dataset_ref", "conf_rev")):
        raise ValueError("Сигнатура GOOSE в манифесте расходится с конфигурацией издателя.")
    offset = device_offset(publisher, device, first, last, created["clocks"])
    source = [row for row in timing if row["event"] != "TIMED_ACTION" or row.get("plan") == plan["id"]]
    applied = [row for row in source if row["event"] == "TIMED_ACTION" and row["status"] == "applied"]
    actual = {row["step"]: [row["apply_before_ns"] - offset, row["apply_after_ns"] - offset] for row in applied}
    expected = {str(row["step"]): row["apply_ns"] for row in steps}
    if len(applied) != len(actual) or actual != expected:
        raise ValueError("Границы применения изменений не совпали с журналом сценария.")
    by_step = {action["step"]: action for action in applied}
    for row in steps:
        action = by_step[str(row["step"])]
        row.update(st_num=action["st"], revision=action["revision"], apply_log=[action["filename"], action["line"]])
        wake = action["loop_wake_ns"] - offset
        if 0 < wake <= row["decision_ns"]:
            row["loop_wake_ns"] = wake
    return config, publication, source, offset, log


def subscriber_evidence(folder, node, devices, source, observation, first, last, phases):
    source_config, publication, tx, source_offset, _ = source
    config, records, log = endpoint_log(folder, node, devices[node])
    matches = [row for row in config["subscriptions"] if row["stream_id"] == TT6_STREAM
               and row["publisher"] == source_config["device"]["device_id"]]
    if len(matches) != 1 or stream_signature(matches[0]) != stream_signature(publication):
        raise ValueError(f"{node}: подписка {TT6_STREAM} расходится с конфигурацией издателя.")
    offset = device_offset(node, devices[node], first, last)
    receive = [row for row in records if row["event"] == "RX_FRAME_ACCEPTED"
               and observation[0] <= row["accept_after_ns"] - offset <= observation[1]]
    metrics = tt6_delivery(tx, receive, (source_offset, offset), observation)
    transmitted = {(row["filename"], row["line"]): row for row in tx if row["event"] == "PUBLISH_ATTEMPT"}
    received = {(row["filename"], row["line"]): row for row in receive}
    for row in metrics["records"]:
        if "tx_log" in row:
            attempt = transmitted[tuple(row["tx_log"])]
            row["send_ns"] = [attempt[key] - source_offset for key in ("send_before_ns", "send_after_ns")]
        if "rx_log" in row:
            rx = received[tuple(row["rx_log"])]
            start, end = (rx[key] - offset for key in ("accept_before_ns", "accept_after_ns"))
            row.update(socket_read_ns=rx["socket_read_ns"] - offset, callback_ns=rx["callback_ns"] - offset,
                       accept_ns=[start, end], accept_phase=phase_at(phases, start, end))
    return metrics, log


def summarize_states(records, subscribers, *, complete, inventory_complete):
    by_subscriber = {}
    outcomes = []
    for name in subscribers:
        status = {row["step"]: row["subscribers"][name]["status"] for row in records}
        counts = Counter(status.values())
        verdict = ("failed" if counts["late"] or counts["not_observed"] else
                   "passed" if status and not counts["unverified"] and complete else "unverified")
        by_subscriber[name] = dict(status=verdict, changes=len(records), **{key: counts[key] for key in OUTCOMES})
        outcomes.append({step: True if value == "on_time" else False
                         for step, value in status.items() if value != "unverified"})
    cohort = (Counter(row["step"] for row in records), complete) if complete or records else None
    asdr = _asdr_cohort(cohort, outcomes, APP_LIMIT_MS, inventory_complete=inventory_complete, empty="no_events")
    return dict(status=combined_status(by_subscriber.values(), not (complete and inventory_complete)), limit_ms=APP_LIMIT_MS,
                subscribers=by_subscriber, state_asdr=dict(method=ASDR_METHOD, **asdr))


def network_check(network, manifest, manifest_sha):
    try:
        if (not network or network.get("version") != 1 or network.get("manifest_sha256") != manifest_sha
                or any(network.get(key) != manifest[key] for key in ("mode", "publisher", "subscribers", "stream"))):
            raise ValueError("Нет расчёта сетевой доставки для этого манифеста.")
        score = network["network_asdr"]
        counts = [score[key] for key in ("eligible", "on_time", "failed", "unknown")]
        if (score["limit_ms"] != TAP_LIMIT_MS or any(type(n) is not int or n < 0 for n in counts)
                or not counts[0] or counts[0] != sum(counts[1:])):
            raise ValueError("Неподтверждённая когорта логических сетевых кадров для 100 мс.")
        verdict = ("failed" if score["failed"] else "passed" if score["cohort_complete"] is True
                   and not score["unknown"] else "unverified")
        return dict(status=verdict, limit_ms=TAP_LIMIT_MS, network_asdr=score)
    except EVIDENCE_ERRORS as error:
        return dict(status="unverified", limit_ms=TAP_LIMIT_MS, reason=str(error))


def analyze_timing(folder, network=None):
    folder = Path(folder)
    path = folder / "redundancy-manifest.json"
    manifest = read_json(path)
    manifest_sha = digest(path)
    mode = manifest.get("mode")
    direct = mode in ("single", "direct")
    topology = manifest.get("topology_kind", mode)
    switch_failover = direct and topology in ("rstp", "lacp")
    if manifest.get("version") != 1 or not (direct or mode in ("prp", "hsr")):
        raise ValueError("Ожидается манифест прогона PRP, HSR или прямой линии версии 1.")
    publisher, subscribers = manifest["publisher"], manifest["subscribers"]
    if not isinstance(subscribers, list) or not subscribers:
        raise ValueError("Нужен однозначный список ожидаемых подписчиков.")
    for node in (publisher, *subscribers):
        node_path(folder, node, ".log")
    if len(set(subscribers)) != len(subscribers) or publisher in subscribers:
        raise ValueError("Нужен однозначный список ожидаемых подписчиков.")

    timing = created = devices = observation = source = common_clocks = None
    evidence = {}
    try:
        devices = read_json(folder / "devices.json")
        timing, created = read_plan(folder, devices)
        evidence["plan"] = {key: timing[key] for key in ("id", "scenario_sha256", "journal_sha256", "boot_id", "status")}
    except EVIDENCE_ERRORS as error:
        evidence["plan_error"] = str(error)
    try:
        observation = observation_bounds(manifest)
        events = manifest.get("faults", []) if direct else manifest["faults"]
        if direct and not switch_failover and events:
            raise ValueError("Для прямой линии в контрольном режиме ожидается наблюдение без отключений.")
        mechanism = manifest.get("fault_mechanism", "carrier")
        if mechanism == "gns3_link_suspend" and (mode, topology) != ("prp", "gns3-cloud-tap"):
            raise ValueError("GNS3 Suspend требует проверяемый проект PRP Cloud/TAP.")
        faults = fault_phases(events, observation, mechanism=mechanism)
        if switch_failover and topology == "rstp" and {event["lane"] for event in events} == {"a"}:
            faults["status"] = "verified"
        elif direct and not switch_failover:
            faults["status"] = "not_applicable"
    except EVIDENCE_ERRORS as error:
        faults = dict(status="unverified", phases=[], transitions=[], reason=str(error))

    try:
        if created is None or observation is None:
            raise ValueError("Нет журнала плана или границ наблюдения.")
        common_clocks = clocks(folder, created, observation)
    except EVIDENCE_ERRORS as error:
        evidence["clock_error"] = str(error)

    phases = faults["phases"]
    if common_clocks is None:
        faults["phase_assignment_error"] = "Метки исполнения не привязаны к монотонным часам событий отказа."
        phases = []
    steps = measured_steps(timing, phases)
    actions = [row for row in steps if row["node"] == publisher and row["stream"] == TT6_STREAM]
    records = [dict(row, subscribers={}) for row in actions if row["status"] == "applied"]
    complete = timing is not None and timing["status"] == "complete"
    try:
        if not complete:
            raise ValueError("Нужен полностью исполненный сценарий.")
        if common_clocks is None:
            raise ValueError(evidence["clock_error"])
        first, last = common_clocks
        source = source_evidence(folder, publisher, devices[publisher], manifest["stream"], timing, created,
                                 records, first, last)
        evidence["publisher_log"] = source[4]
    except EVIDENCE_ERRORS as error:
        evidence["source_error"] = str(error)

    evidence["subscribers"] = {}
    for node in subscribers:
        by_step = {}
        try:
            if source is None:
                raise ValueError(evidence["source_error"])
            result, log = subscriber_evidence(folder, node, devices, source, observation, first, last, phases)
            evidence["subscribers"][node] = log
            by_step = {row["step"]: row for row in result["records"]}
        except EVIDENCE_ERRORS as error:
            evidence["subscribers"][node] = {"error": str(error)}
        for row in records:
            reason = evidence["subscribers"][node].get("error") or "В журнале нет однозначного изменения."
            row["subscribers"][node] = by_step.get(str(row["step"]), dict(status="unverified", reason=reason))

    inventory_complete = devices is not None and set(devices) == {publisher, *subscribers}
    if not inventory_complete:
        evidence["subscriber_inventory_error"] = "Список устройств манифеста расходится с перечнем запусков."
    cohort_complete = complete and source is not None
    tt6 = summarize_states(records, subscribers, complete=cohort_complete, inventory_complete=inventory_complete)
    if complete and not records and source is not None:
        tt6["status"] = "not_applicable"
    for phase in faults["phases"]:
        cohort = [row for row in records if row["assessment_phase"] == phase["id"]]
        phase["application"] = summarize_states(cohort, subscribers, complete=cohort_complete and bool(phases),
                                                inventory_complete=inventory_complete)
    faults["unassigned_changes"] = [row["step"] for row in records if row["assessment_phase"] is None]
    faults["single_path_application"] = combined_status(
        [phase["application"] for phase in faults["phases"] if phase["lane_down"] is not None],
        faults["status"] != "verified" or bool(faults["unassigned_changes"]))
    if faults["status"] == "not_applicable":
        faults["single_path_application"] = "not_applicable"
    return dict(format=FORMAT, mode=mode, topology_kind=topology, manifest_sha256=manifest_sha,
                observation_mono_ns=observation,
                publisher=publisher, subscribers=subscribers,
                stream=TT6_STREAM, dataset_ref=manifest["stream"]["dataset_ref"], evidence=evidence,
                checks=dict(schedule=schedule_check(timing), network=network_check(network, manifest, manifest_sha), tt6=tt6),
                fault_evidence=faults, steps=steps, changes=records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--network-report", type=Path, help="include the independently calculated network report")
    parser.add_argument("--output", type=Path, help="write the timing report to this JSON file")
    args = parser.parse_args()
    try:
        network = read_json(args.network_report) if args.network_report else None
        report = analyze_timing(args.folder, network)
        data = json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) + "\n"
        if args.output:
            args.output.write_text(data, encoding="utf-8")
        else:
            print(data, end="")
    except EVIDENCE_ERRORS as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
