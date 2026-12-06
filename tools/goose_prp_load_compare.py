"""Compare completed PRP runs with the same GOOSE scenario and different background loads."""

import argparse
from collections import Counter, defaultdict
import csv
from hashlib import sha256
import io
from itertools import combinations
import json
import math
from pathlib import Path

from analyze_goose_capture import percentiles


FORMAT = "goose-prp-load-comparison/v1"
CONDITIONS = {"history": "Архив без фона", "none": "Контроль без фона", "lan-a": "Фон на A", "lan-ab": "Фон на A и B"}
MODES = {"none": set(), "lan-a": {"a"}, "lan-ab": {"a", "b"}}
LANES = ("a", "b")
COMPARISON_KEYS = ("scenario_sha256", "project", "topology", "fault_mechanism", "image", "publisher",
                   "subscribers", "stream", "phases")
RATE_MBIT_TOLERANCE = 0.20
RATE_RELATIVE_TOLERANCE = 0.05
TAP_KEYS = ("on_time", "late", "lost", "unknown", "omitted")
LOGICAL_KEYS = ("eligible", "on_time", "delivered", "late", "lost", "unknown", "late_or_unseen_at_100_ms",
                "unverified_at_100_ms", "extra_logical_copies", "ambiguous_dedup",
                "application_rejected_extra_copies", "application_unverified_extra_copies")
APP_LABEL = "nonincreasing_sequence"


def read_json(path):
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError(f"{path.name}: ожидался JSON-объект.")
    return result


def optional_json(path):
    return read_json(path) if path.is_file() else None


def exact_fraction(numerator, denominator, known):
    return 100 * numerator / denominator if denominator and known else None


def sample_summary(samples):
    return {"samples": len(samples), **percentiles(samples, (50, 99, 99.9)),
            "max_us": max(samples) / 1000 if samples else None}


class Measurements:
    def __init__(self):
        self.counts = Counter()
        self.delay_ns = []
        self.jitter_ns = []
        self.complete = True
        self.previous = None

    def record(self, delay, continuity):
        if delay is not None:
            if type(delay) is not int or delay < 0:
                raise ValueError("Задержка должна быть неотрицательной в целых наносекундах.")
            self.delay_ns.append(delay)
            if self.previous is not None and continuity:
                self.jitter_ns.append(abs(delay - self.previous))
        self.previous = delay if continuity else None

    def include(self, other):
        self.counts.update(other.counts)
        self.delay_ns.extend(other.delay_ns)
        self.jitter_ns.extend(other.jitter_ns)
        self.complete &= other.complete

    def summarize(self, physical=False):
        keys = TAP_KEYS if physical else LOGICAL_KEYS
        result = {key: self.counts[key] for key in keys}
        if physical:
            result["delivered"] = result["on_time"] + result["late"]
            result["eligible"] = sum(result[key] for key in TAP_KEYS[:-1])
            deadline_known = self.complete and not result["unknown"]
        else:
            deadline_known = self.complete and not result["unverified_at_100_ms"]
        full_delivery_known = self.complete and not result["unknown"]
        total = result["eligible"]
        return {**result, "cohort_complete": self.complete,
                "pdr_pct": exact_fraction(result["delivered"], total, full_delivery_known),
                "timely_pdr_pct": exact_fraction(result["on_time"], total, deadline_known),
                "loss_pct": exact_fraction(result["lost"], total, full_delivery_known),
                "delay": sample_summary(self.delay_ns), "jitter": sample_summary(self.jitter_ns)}


def duplicate_evidence(report, devices, samples):
    if report is None:
        for sample in samples.values():
            sample.counts["application_unverified_extra_copies"] = sample.counts["extra_logical_copies"]
        return None
    by_subscriber_phase = defaultdict(Counter)
    for row in report["duplicates"]:
        events = row.get("application_events")
        extras = row["copies"] - 1
        count = by_subscriber_phase[devices[row["node"]], row["phase_id"]]
        count["observed"] += extras
        rejected = sum(item["event"] == "MESSAGE_REJECTED" and item["reason"] == APP_LABEL for item in (events or ()))
        accepted = sum(item["event"] == "RX_FRAME_ACCEPTED" for item in (events or ()))
        if accepted == 1 and rejected == extras:
            count["application_rejected"] += extras
        else:
            count["application_unverified"] += extras
    total = Counter()
    if not by_subscriber_phase.keys() <= samples.keys():
        raise ValueError("Отчёт о дублях содержит постороннюю фазу или подписчика.")
    for key, sample in samples.items():
        count = by_subscriber_phase[key]
        if count["observed"] != sample.counts["extra_logical_copies"]:
            raise ValueError("Число дублей в сетевом отчёте и журнале различается для подписчика и фазы.")
        for name in ("application_rejected", "application_unverified"):
            sample.counts[name + "_extra_copies"] = count[name]
        total.update(count)
    if total["observed"] != report["excess_logical_copies"]:
        raise ValueError("Число дублей в отчёте не совпадает с перечнем кадров.")
    return {key: total[key] for key in ("observed", "application_rejected", "application_unverified")}


def logical_samples(frames, phases, devices):
    phases_by_id = {item["id"]: item for item in phases}
    data = {(name, item["id"]): Measurements() for name in devices.values() for item in phases}
    for (name, phase_id), sample in data.items():
        sample.complete = phases_by_id[phase_id]["network_asdr"]["cohort_complete"] is True
    prior = None
    for frame in frames:
        phase = phases_by_id[frame["phase_id"]]
        key = frame["tx_ns"], frame["tx_frame_number"]
        if prior is not None and key <= prior or not phase["start_ns"] <= key[0] < phase["end_ns"]:
            raise ValueError("Порядок кадров или границы фаз в сетевом отчёте не подтверждены.")
        prior = key
        if set(frame["per_subscriber"]) != set(devices):
            raise ValueError("В сетевом отчёте изменился состав подписчиков.")
        for node, peer in frame["per_subscriber"].items():
            sample = data[devices[node], phase["id"]]
            status = peer["logical_status"]
            timely = peer["timely"]
            if timely is not None and type(timely) is not bool:
                raise ValueError("Сетевой вердикт должен быть true, false или null.")
            sample.counts.update(eligible=1, on_time=int(timely is True), delivered=int(status in ("on_time", "late")),
                                 late=int(status == "late"), lost=int(status == "lost"),
                                 unknown=int(status not in ("on_time", "late", "lost")),
                                 late_or_unseen_at_100_ms=int(timely is False), unverified_at_100_ms=int(timely is None),
                                 extra_logical_copies=peer["logical_rx_copies"] - 1 if peer["dedup_status"] == "duplicate" else 0,
                                 ambiguous_dedup=int(peer["dedup_status"] == "unverified"))
            sample.record(peer["logical_delay_ns"] if status in ("on_time", "late") else None, sample.complete)
    return data


def physical_samples(report, frames, phases, devices):
    data = {(name, item["id"], lane): Measurements() for name in devices.values()
            for item in phases for lane in LANES}
    source_phases = {item["id"]: item for item in phases}
    for sample in data.values():
        sample.complete = report["summary"]["cohort_complete"] is True
    if len(report["frames"]) != len(frames):
        raise ValueError("Выборка TAP отличается от выборки исходных кадров.")
    for frame, source in zip(report["frames"], frames):
        phase = source_phases[frame["phase_id"]]
        primary = ("phase_id", "tx_frame_number", "tx_ns", "st_num", "sq_num")
        if any(frame[key] != source[key] for key in primary):
            raise ValueError("Отчёт TAP относится к иной последовательности исходных кадров.")
        for lane in LANES:
            path = frame["lanes"]["lan_" + lane]
            if path["active"] != phase[f"lan_{lane}_up"] or set(path["subscribers"]) != set(devices):
                raise ValueError("Состояние пути или состав подписчиков в отчёте TAP не совпадает.")
            for node, peer in path["subscribers"].items():
                sample = data[devices[node], frame["phase_id"], lane]
                status = peer["status"]
                if status not in TAP_KEYS or (status == "omitted") == path["active"]:
                    raise ValueError("Некорректный статус кадра в отчёте TAP.")
                sample.counts[status] += 1
                sample.record(peer["delay_ns"] if status in ("on_time", "late") else None, sample.complete)
    return data


def lane_copies(frames, phases, devices):
    data = {(name, item["id"], lane): Counter() for name in devices.values()
            for item in phases for lane in LANES}
    for frame in frames:
        for node, peer in frame["per_subscriber"].items():
            for lane in LANES:
                point = peer["lanes"]["lan_" + lane]
                result = data[devices[node], frame["phase_id"], lane]
                result["eligible"] += 1
                copies = (point["rx"] or {}).get("copies", 0)
                if (frame["ambiguous_tx"] or point["before_tx"] or point["arrivals"] != copies or
                        point["status"] not in ("expected", "duplicate", "unexpected", "missing", "absent")):
                    result["lane_duplication_unverified"] += 1
                else:
                    result["excess_lane_copies"] += max(0, copies - 1)
                    if not point["expected"]:
                        result["unexpected_lane_copies"] += copies
    return data


def packet_gate(asdr, label):
    counts = {key: asdr[key] for key in ("eligible", "on_time", "failed", "unknown")}
    if any(type(value) is not int or value < 0 for value in counts.values()) or counts["eligible"] != sum(
            counts[key] for key in ("on_time", "failed", "unknown")):
        raise ValueError(f"{label}: несогласованные результаты проверки порога.")
    return {**counts, "complete": asdr["cohort_complete"] is True}


def gates(network, checks, plan_size):
    section = checks["checks"]
    schedule, states = section["schedule"], section["tt6"]
    frame_asdr = network["network_asdr"]
    if (schedule["limit_ms"], network["network_limit_ms"], states["limit_ms"], network["correlation_horizon_ms"]) != (1, 100, 3, 5000):
        raise ValueError("Ожидаются пороги 1/100/3 мс и горизонт 5 с.")
    attached = section["network"].get("network_asdr")
    if attached is not None and attached != frame_asdr:
        raise ValueError("Оценки логической доставки в network.json и checks.json различаются.")
    late_steps = {(row["node"], row["step"]) for row in schedule["violations"] if row["kind"] == "lateness"}
    eligible, measured, failed = schedule["expected_steps"] or plan_size, schedule["measured_steps"], len(late_steps)
    if eligible != plan_size or not 0 <= failed <= measured <= eligible:
        raise ValueError("Число применённых шагов или просрочек не соответствует плану.")
    result = {"schedule_1_ms": {"eligible": eligible, "on_time": measured - failed, "failed": failed,
                                "unknown": eligible - measured, "complete": schedule["complete"] is True,
                                "worst_ns": schedule["worst_lateness_ns"]},
              "logical_100_ms_all_subscribers": packet_gate(frame_asdr, "100 мс"),
              "changed_state_tt6_3_ms_all_subscribers": packet_gate(states["state_asdr"], "TT6")}
    return result


def phase_gates(network, timing):
    steps = defaultdict(list)
    for step in timing["steps"]:
        steps[step.get("scheduled_phase") or "unassigned"].append(step)
    fault_phases = {phase["id"]: phase for phase in timing["fault_evidence"]["phases"]}
    result = {}
    for phase in network["phases"]:
        name = phase["id"]
        measured = []
        for step in steps[name]:
            if step["status"] == "applied":
                measured.append(step["apply_lateness_ns"][1])
            elif step["status"] == "no_change":
                measured.append(step["decision_lateness_ns"])
        on_time = sum(value <= 1_000_000 for value in measured)
        count = len(steps[name])
        app = fault_phases.get(name, {}).get("application", {}).get("state_asdr")
        result[name] = {"schedule_1_ms": {"eligible": count, "on_time": on_time, "failed": len(measured) - on_time,
                                           "unknown": count - len(measured), "complete": bool(count) and len(measured) == count,
                                           "worst_ns": max(measured, default=None)},
                        "logical_100_ms_all_subscribers": packet_gate(phase["network_asdr"], name),
                        "changed_state_tt6_3_ms_all_subscribers": packet_gate(app, name) if app is not None else None}
    return result


def subscriber_gates(section, devices):
    if section is None:
        return {}
    result = {}
    for node, row in section["subscribers"].items():
        result[devices[node]] = packet_gate({"eligible": row["changes"], "on_time": row["on_time"],
                                            "failed": row["late"] + row["not_observed"],
                                            "unknown": row["unverified"],
                                            "cohort_complete": section["state_asdr"]["cohort_complete"]}, "TT6")
    return result


def background(folder, manifest, manifest_hash, condition):
    profile = manifest.get("background")
    expected = "none" if condition == "history" else condition
    if profile != expected:
        raise ValueError(f"{folder.name}: манифест сообщает другой режим фона {profile!r}.")
    verified = optional_json(folder / "background-report.json")
    observed = verified or optional_json(folder / "background.json")
    if observed is None:
        return {"loaded_lanes": sorted(MODES[expected]), "evidence": "missing" if expected != "none" else "manifest"}
    if (observed.get("format") != "goose-prp-load/v1" or observed.get("mode") != expected.removeprefix("lan-")
            or set(observed.get("loaded_lanes", ())) != MODES[expected]
            or observed.get("manifest_sha256", manifest_hash) != manifest_hash):
        raise ValueError(f"{folder.name}: метаданные фона не совпадают с режимом.")
    measurable = []
    for lane in LANES:
        measured = observed.get("lanes", {}).get(lane, {}).get("measured") or {}
        rate = measured.get("mbps")
        if rate is not None and (type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0):
            raise ValueError(f"{folder.name}: некорректная измеренная скорость LAN {lane.upper()}.")
        measurable.append(rate is not None and measured.get("complete", True) is True)
    status = observed.get("status")
    evidence = "measured" if verified and all(measurable) and status in (None, "confirmed") else status or "planned"
    return {**observed, "evidence": evidence}


def qdisc_profile(counters):
    return {node: {lane: [{key: marker.get(key) for key in ("kind", "parent", "root", "options")}
                          for marker in point["qdisc"]] for lane, point in lanes.items()}
            for node, lanes in counters.items()}


def point_kind(point):
    interface = point.get("interface", "")
    return point.get("interface_kind") or ("tap" if interface.startswith("tap-") else None)


def offload_profile(value):
    if isinstance(value, str):
        return [line for line in value.splitlines() if not line.startswith("Features for ")]
    return value


def experiment_profiles(folder, manifest, network, host):
    experiment = optional_json(folder / "transport-experiment.json") or {}
    host_points = manifest.get("host_points", [])
    transport = experiment.get("transport", manifest.get("transport"))
    if transport is not None and transport not in ("ubridge", "ovs-veth", "linux-veth"):
        raise ValueError(f"{folder.name}: неизвестный транспорт PRP {transport!r}.")
    if transport is None:
        if any(point_kind(point) == "veth" for point in host_points):
            transport = "ovs-veth"
        elif manifest.get("topology_kind") == "gns3-cloud-tap" and all(point_kind(point) == "tap" for point in host_points):
            transport = "ubridge"
        else:
            transport = "unknown"
    roles = tuple(sorted((point["node"], point["role"]) for point in host_points if point_kind(point) == "veth"))
    by_name = {point["interface"]: (point["node"], point["role"]) for point in host_points}
    counters = optional_json(folder / "traffic-counters.json") or {}
    for node, lanes in counters.get("initial", {}).items():
        for lane, data in lanes.items():
            for link in data.get("link", []):
                by_name.setdefault(link["ifname"], (node, f"host_lan_{lane}"))
    qdiscs = [qdisc_profile(counters.get(edge, {})) or None for edge in ("initial", "final")]

    def effective(edge):
        topology = optional_json(folder / f"topology-{edge}.json") or {}
        ports = {bridge: sorted(by_name.get(port, (port, "")) for port in members)
                 for bridge, members in topology.get("bridge_ports", {}).items()}
        links = sorted((tuple(sorted((end["node_id"], end["adapter_number"], end["port_number"])
                                     for end in link["nodes"])), link.get("filters"))
                       for link in topology.get("links", []))
        observed_ports = {lane: [port.get("ovs"), port.get("interface_policing"),
                                 offload_profile(port.get("host_offloads")), offload_profile(port.get("node_offloads"))]
                          for lane, port in experiment.get(edge, {}).items()}
        return {"parents": topology.get("bridge_parents"), "ports": ports, "links": links,
                "device_configs": topology.get("device_configs"), "observed_ports": observed_ports}

    capture_stats_path = folder / "capture-stats.json"
    stats_rows = json.loads(capture_stats_path.read_bytes()) if capture_stats_path.is_file() else []
    capture_stats = {row["interface_id"]: row for row in stats_rows}
    point_sets = ("points", "host_points", "background_points")
    layouts = []
    for key in point_sets:
        layout = []
        for point in manifest.get(key, []):
            capture = capture_stats.get(point["interface_id"], {}).get("diagnostics", "")
            snaplen = capture.partition("snapshot length ")[2].partition(" bytes")[0] or None
            selected = point_kind(point) if key == "host_points" else point.get("interface")
            layout.append((point["node"], point["role"], point.get("direction"), selected,
                           point.get("fcs_included", False), snaplen))
        layouts.append(sorted(layout))
    complete = (network["network_asdr"]["cohort_complete"] is True
                and all(manifest.get(name) is True for key, name in zip(
                    point_sets, ("capture_complete", "host_capture_complete", "background_capture_complete"))
                        if manifest.get(key))
                and (not host_points or host is not None and host["summary"]["cohort_complete"] is True))
    return {"transport": transport, "transport_ports": roles, "capture_layout": layouts,
            "capture_complete": complete, "qdisc": qdiscs[0], "qdisc_after": qdiscs[1],
            "ovs": effective("before"), "ovs_after": effective("after"),
            "capture_window_profile": (manifest.get("active_after_last_change_ms"), manifest.get("capture_tail_ms")),
            "scheduler_traced": manifest.get("scheduler_trace_exit_code") is not None
            or (folder / "trace" / "scheduler.json").is_file()}


def measure_run(folder, condition):
    manifest_path = folder / "redundancy-manifest.json"
    manifest = read_json(manifest_path)
    manifest_hash = sha256(manifest_path.read_bytes()).hexdigest()
    scenario_path = folder / "scenario.json"
    plan = read_json(scenario_path)
    network, timing = (read_json(folder / name) for name in ("network.json", "checks.json"))
    host = optional_json(folder / "tap-delivery.json")
    detail = optional_json(folder / "delay-report.json")
    for report in (network, timing, host, detail):
        if report is not None and report["manifest_sha256"] != manifest_hash:
            raise ValueError(f"{folder.name}: результаты относятся к другому манифесту.")
    fault_mechanism = manifest.get("fault_mechanism", "carrier")
    if manifest["mode"] != "prp" or fault_mechanism not in ("gns3_link_suspend", "carrier"):
        raise ValueError(f"{folder.name}: нужен PRP-прогон с подтверждаемым способом отключения LAN.")
    if any(report[key] != manifest[key] for report in (network, timing) for key in ("mode", "publisher", "subscribers")):
        raise ValueError(f"{folder.name}: publisher, subscribers или режим отчёта отличаются от манифеста.")
    if manifest["stream"] != network["stream"]:
        raise ValueError(f"{folder.name}: поток и DataSet отличаются от манифеста.")
    inventory = read_json(folder / "devices.json")
    publisher = inventory[manifest["publisher"]]["name"]
    devices = {node: inventory[node]["name"] for node in manifest["subscribers"]}
    if len(set(devices.values())) != len(devices) or publisher in devices.values():
        raise ValueError(f"{folder.name}: нужны уникальные имена узлов.")
    phases, frames = network["phases"], network["frames"]
    by_phase = [(p["id"], p["lan_a_up"], p["lan_b_up"]) for p in phases]
    if by_phase != [(p["id"], p["lan_a_up"], p["lan_b_up"]) for p in manifest["phases"]]:
        raise ValueError(f"{folder.name}: фазы сетевого отчёта и манифеста различаются.")
    if len({phase[0] for phase in by_phase}) != len(by_phase):
        raise ValueError(f"{folder.name}: фазы прогона должны быть уникальными.")
    series = logical_samples(frames, phases, devices)
    tap = physical_samples(host, frames, phases, devices) if host else {}
    if host:
        if (host["limit_ms"], host["horizon_ms"]) != (100, 5000):
            raise ValueError(f"{folder.name}: пороги TAP отличаются от 100 мс и 5 с.")
        host_counts = Counter()
        for sample in tap.values():
            host_counts.update(sample.counts)
        if any(host_counts[key] != host["summary"][key] for key in TAP_KEYS):
            raise ValueError(f"{folder.name}: сводка TAP отличается от индивидуальных кадров.")
    counters = Counter()
    for sample in series.values():
        counters.update(sample.counts)
    duplicates = duplicate_evidence(detail, devices, series)
    if duplicates is not None and duplicates["observed"] != counters["extra_logical_copies"]:
        raise ValueError(f"{folder.name}: дубли в network.json и delay-report.json различаются.")
    totals = network["network_delivery"]
    if any(counters[key] != totals[alias] for key, alias in {
            "eligible": "eligible", "on_time": "on_time", "delivered": "delivered", "lost": "lost",
            "late": "late", "unknown": "delivery_unknown"}.items()):
        raise ValueError(f"{folder.name}: счётчики кадров не соответствуют сводке network.json.")
    manifest_points = manifest.get("host_points", [])
    phase_windows = {p["id"]: {"start_ns": p["start_ns"], "end_ns": p["end_ns"]} for p in phases}
    return {"name": folder.name, "condition": condition, "manifest_sha256": manifest_hash,
            "scenario_sha256": sha256(scenario_path.read_bytes()).hexdigest(), "project": manifest["project"],
            "topology": manifest.get("topology_kind", "prp"), "fault_mechanism": fault_mechanism,
            "image": manifest.get("image_id"), "publisher": publisher,
            "subscribers": sorted(devices.values()), "stream": manifest["stream"], "phases": by_phase,
            "phase_windows": phase_windows, "logical": series, "tap": tap, "lane_copies": lane_copies(frames, phases, devices),
            "background": background(folder, manifest, manifest_hash, condition),
            "gates": gates(network, timing, len(plan["actions"])), "phase_gates": phase_gates(network, timing),
            "tt6_by_subscriber": {"total": subscriber_gates(timing["checks"]["tt6"], devices),
                                  "phases": {p["id"]: subscriber_gates(p.get("application"), devices)
                                             for p in timing["fault_evidence"]["phases"]}},
            "duplicates": duplicates,
            "network_strict_status": network["status"], "host_capture_points": len(manifest_points),
            **experiment_profiles(folder, manifest, network, host)}


def pooled(source, physical=False):
    keys = dict.fromkeys(key for run in source for key in run)
    totals = {key: Measurements() for key in keys}
    flows, combined = defaultdict(Measurements), Measurements()
    for run in source:
        for key, sample in run.items():
            totals[key].include(sample)
            flows[(key[0], *key[2:])].include(sample)
            combined.include(sample)
    return {"total": combined.summarize(physical),
            "by_pair": [{"subscriber": key[0], **({"lane": key[1]} if physical else {}), **value.summarize(physical)}
                        for key, value in sorted(flows.items())],
            "by_phase": [{"subscriber": key[0], "phase": key[1], **({"lane": key[2]} if physical else {}),
                        **metric.summarize(physical)} for key, metric in totals.items()]}


def merge_gates(sections):
    result = {}
    for gate in dict.fromkeys(key for section in sections for key in section):
        values = [section[gate] for section in sections if section.get(gate) is not None]
        maximum = [item["worst_ns"] for item in values if item.get("worst_ns") is not None]
        result[gate] = {key: sum(item[key] for item in values) for key in ("eligible", "on_time", "failed", "unknown")}
        result[gate].update(complete=len(values) == len(sections) and all(item["complete"] for item in values),
                            worst_ns=max(maximum, default=None))
    return result


def pool_lane_copies(runs):
    phases, pairs, total = defaultdict(Counter), defaultdict(Counter), Counter()
    for run in runs:
        for (subscriber, phase, lane), values in run["lane_copies"].items():
            phases[subscriber, phase, lane].update(values)
            pairs[subscriber, lane].update(values)
            total.update(values)
    fields = ("eligible", "excess_lane_copies", "unexpected_lane_copies", "lane_duplication_unverified")
    def counts(row):
        return {key: row[key] for key in fields}
    return {"total": counts(total),
            "by_pair": [dict(subscriber=node, lane=lane, **counts(row)) for (node, lane), row in pairs.items()],
            "by_phase": [dict(subscriber=node, phase=phase, lane=lane, **counts(row))
                         for (node, phase, lane), row in phases.items()]}


def aggregate(runs):
    gates_summary = merge_gates([run["gates"] for run in runs])
    phases_summary = {phase: merge_gates([run["phase_gates"][phase] for run in runs]) for phase in runs[0]["phase_gates"]}
    duplicate_count = Counter()
    for run in runs:
        if run["duplicates"] is None:
            observed = sum(sample.counts["extra_logical_copies"] for sample in run["logical"].values())
            duplicate_count.update(observed=observed, application_unverified=observed)
        else:
            duplicate_count.update(run["duplicates"])
    with_tap = [run["tap"] for run in runs if run["tap"]]
    app = [run["tt6_by_subscriber"] for run in runs]
    app_total = merge_gates([run["total"] for run in app])
    app_phases = {phase: merge_gates([run["phases"].get(phase, {}) for run in app]) for phase in phases_summary}
    return {"runs": len(runs), "tap_runs": len(with_tap), "gates": gates_summary, "phase_gates": phases_summary,
            "logical": pooled([run["logical"] for run in runs]), "tap": pooled(with_tap, physical=True) if with_tap else None,
            "tt6_by_subscriber": {"total": app_total, "phases": app_phases}, "lane_copies": pool_lane_copies(runs),
            "duplicates": {key: duplicate_count[key] for key in ("observed", "application_rejected", "application_unverified")}}


def compare(settings):
    runs = []
    seen = set()
    for condition, sources in settings.items():
        for source in sources:
            folder = source.resolve(strict=True)
            if folder in seen:
                raise ValueError(f"Папка {folder.name} назначена дважды.")
            seen.add(folder)
            runs.append(measure_run(folder, condition))
    return compare_runs(runs)


def background_issues(left, right):
    problems = []

    def check(lane, phase, rates, source):
        first, second = (rate if type(rate) in (int, float) and math.isfinite(rate) and rate >= 0 else None
                         for rate in rates)
        context = dict(lane=lane, phase=phase, first=first, second=second, measurement=source)
        scope = f"в фазе {phase}" if phase else "за весь прогон"
        observation = "Фон генератора" if source == "sender" else "Фон на приёмном порту"
        label = f"{observation} LAN {lane.upper()} {scope}"
        if first is None or second is None:
            problems.append(dict(code="background_unknown", message=f"{label} измерен не полностью.", **context))
            return
        difference = abs(first - second)
        relative_limit = (first + second) / 2 * RATE_RELATIVE_TOLERANCE
        limit = relative_limit if phase else min(relative_limit, RATE_MBIT_TOLERANCE)
        if difference > limit and not math.isclose(difference, limit, rel_tol=0, abs_tol=1e-12):
            problems.append(dict(code="phase_rate" if phase else "background_rate",
                                 message=f"{label} вышел за допуск.", **context))

    for lane in LANES:
        lane_reports = [run["background"].get("lanes", {}).get(lane, {}) for run in (left, right)]
        observations = [row.get("measured") or {} for row in lane_reports]
        for phase in (None, *left["phase_windows"]):
            values = [item if phase is None else item.get("phases", {}).get(phase, {}) for item in observations]
            check(lane, phase, (row.get("mbps") if row.get("complete") is True else None for row in values), "receiver")
        if lane in left["background"]["loaded_lanes"]:
            rates = ((row.get("offered") or {}).get("mean_submitted_l2_mbps") for row in lane_reports)
            check(lane, None, rates, "sender")
    return problems


def pooling_issues(left, right):
    reasons = []

    def reason(code, message):
        reasons.append(dict(code=code, message=message))

    if left["transport"] == "unknown" or right["transport"] == "unknown":
        reason("transport", "Тип подключения не подтверждён.")
    elif (left["transport"], left["transport_ports"]) != (right["transport"], right["transport_ports"]):
        reason("transport", f"Типы или области подключения различаются ({left['transport']} / {right['transport']}).")
    if any(run["qdisc"] is None or run["qdisc"] != run["qdisc_after"] for run in (left, right)):
        reason("qdisc", "Стабильность очередей OVS и Linux не подтверждена снимками начала и конца.")
    elif left["qdisc"] != right["qdisc"]:
        reason("qdisc", "Фактические настройки очередей различаются.")
    if any(not run["ovs"]["ports"] or run["ovs"] != run["ovs_after"] for run in (left, right)):
        reason("ovs", "Стабильность конфигурации OVS и подключений не подтверждена снимками начала и конца.")
    elif left["ovs"] != right["ovs"]:
        reason("ovs", "Зафиксированные настройки OVS или состав его портов различаются.")
    if left["capture_layout"] != right["capture_layout"]:
        reason("capture_points", "Различаются точки съёма, типы интерфейсов или параметры захвата.")
    if left["capture_window_profile"] != right["capture_window_profile"]:
        reason("capture_window", "Различаются параметры активной фазы или дозаписи.")
    if not (left["capture_complete"] and right["capture_complete"]):
        reason("capture_coverage", "У одного из прогонов неполное покрытие захвата.")
    if left["scheduler_traced"] != right["scheduler_traced"]:
        reason("tracing", "Трассировка планировщика включена только в одном прогоне.")
    if left["background"]["loaded_lanes"] and right["background"]["loaded_lanes"] and any(
            left["background"].get(key) != right["background"].get(key)
            for key in ("frame_bytes", "ethertype", "rate_units")):
        reason("background_profile", "Различаются размер или тип фоновых кадров либо метод измерения нагрузки.")
    if left["condition"] == right["condition"] != "history":
        if all(run["background"]["evidence"] == "measured" for run in (left, right)):
            reasons.extend(background_issues(left, right))
        else:
            reason("background_unknown", "Условия фоновой нагрузки в одном из прогонов подтверждены не полностью.")
    elif {left["condition"], right["condition"]} - {"history", "none"} and any(
            run["background"]["evidence"] != "measured" for run in (left, right) if run["condition"] != "history"):
        reason("background_unknown", "Условия фоновой нагрузки в одном из прогонов подтверждены не полностью.")
    return reasons


def compatible_groups(runs):
    reasons_by_pair = {}
    separations = []
    for (a, left), (b, right) in combinations(enumerate(runs), 2):
        reasons_by_pair[a, b] = reasons = pooling_issues(left, right)
        if reasons:
            same_profile = left["condition"] == right["condition"]
            separations.append(dict(left=left["name"], right=right["name"], reasons=reasons,
                                    scope="pool" if same_profile else "comparison"))
    by_condition = defaultdict(list)
    for index, run in enumerate(runs):
        clusters = by_condition[run["condition"]]
        eligible = next((items for items in clusters if all(not reasons_by_pair[prior, index] for prior in items)), None)
        if eligible is None:
            clusters.append([index])
        else:
            eligible.append(index)
    return by_condition, separations


def compare_runs(runs):
    if not runs:
        raise ValueError("Укажите хотя бы одну папку готового прогона.")
    reference = runs[0]
    for run in runs[1:]:
        for key in COMPARISON_KEYS:
            if run[key] != reference[key]:
                raise ValueError(f"{run['name']} и {reference['name']}: различается {key}.")
    matched = [run for run in runs if run["condition"] != "history"]
    runs_by_condition, separations = compatible_groups(runs)
    comparable = {"scenario_sha256": reference["scenario_sha256"],
                  "same_host_tap_layout": bool(matched and matched[0]["host_capture_points"]) and all(
                      run["capture_layout"][1] == matched[0]["capture_layout"][1] for run in matched),
                  "same_tap_qdisc": bool(matched and matched[0]["qdisc"]) and all(
                      run["qdisc"] == matched[0]["qdisc"] for run in matched),
                  "no_scheduler_tracing": bool(matched) and all(not run["scheduler_traced"] for run in matched),
                  "background_measurements_complete": bool(matched) and all(run["background"]["evidence"] == "measured"
                      or run["condition"] == "none" for run in matched),
                  "separations": separations, "rate_tolerance": {"whole_mbps": RATE_MBIT_TOLERANCE,
                                                                  "relative": RATE_RELATIVE_TOLERANCE}}
    groups, membership = {}, {}
    for condition, base_label in CONDITIONS.items():
        clusters = runs_by_condition.get(condition, [])
        for index, cluster in enumerate(clusters, 1):
            group_id = condition if index == 1 else f"{condition}-{index}"
            group_runs = [runs[position] for position in cluster]
            transport = group_runs[0]["transport"]
            label = base_label if len(clusters) == 1 else f"{base_label} · группа {index}"
            groups[group_id] = dict(condition=condition, label=label, transport=transport,
                                    run_names=[run["name"] for run in group_runs], **aggregate(group_runs))
            membership.update((position, group_id) for position in cluster)
    sources = [{key: run[key] for key in ("name", "condition", "manifest_sha256", "phase_windows", "background",
                                         "network_strict_status", "host_capture_points", "scheduler_traced", "transport")}
               | ({"identifier": run["identifier"]} if "identifier" in run else {})
               | {"group_id": membership[position]} | aggregate([run]) for position, run in enumerate(runs)]
    return {"format": FORMAT, "stream": reference["stream"], "publisher": reference["publisher"],
            "topology": reference["topology"], "fault_mechanism": reference["fault_mechanism"],
            "subscribers": reference["subscribers"], "phases": reference["phases"], "comparability": comparable,
            "groups": groups, "runs": sources}


def csv_rows(report):
    sources = [("condition", key, "", group) for key, group in report["groups"].items()]
    sources.extend(("run", row["group_id"], row["name"], row) for row in report["runs"])
    for scope, group_id, name, source in sources:
        condition = source["condition"]
        fields = dict(scope=scope, condition=condition, group_id=group_id, transport=source["transport"],
                      run=name, runs=source["runs"], tap_runs=source["tap_runs"])
        for scope_name in ("logical", "tap"):
            if source[scope_name] is None:
                continue
            section = source[scope_name]
            for record in (section["total"], *section["by_pair"], *section["by_phase"]):
                output = {**fields, "measurement": scope_name, **{key: value for key, value in record.items()
                                                                  if key not in ("delay", "jitter")}}
                output.update({f"{metric}_{key}": value for metric in ("delay", "jitter")
                               for key, value in record[metric].items()})
                yield output
        for gate, values in source["gates"].items():
            yield {**fields, "measurement": gate, **values}
        for phase, gates in source["phase_gates"].items():
            for gate, values in gates.items():
                if values is not None:
                    yield {**fields, "phase": phase, "measurement": gate, **values}
        app = source["tt6_by_subscriber"]
        for phase, rows in (("", app["total"]), *app["phases"].items()):
            for subscriber, values in rows.items():
                yield {**fields, "phase": phase, "subscriber": subscriber, "measurement": "tt6_3_ms_subscriber", **values}
        copies = source["lane_copies"]
        for record in (copies["total"], *copies["by_pair"], *copies["by_phase"]):
            yield {**fields, "measurement": "copies_at_lan_ingress", **record}
        if scope == "run" and condition != "history":
            background = source["background"]
            loaded = set(background["loaded_lanes"])
            for lane in LANES:
                measured = background.get("lanes", {}).get(lane, {}).get("measured") or {}
                rate = background.get("offered_mbps_per_lane") if lane in loaded else 0
                windows = {"": measured, **measured.get("phases", {})}
                for phase, window in windows.items():
                    yield {**fields, "phase": phase, "lane": lane, "measurement": "background_l2",
                           "offered_mbps": rate, "measured_mbps": window.get("mbps"),
                           "measured_frames": window.get("frames"), "measured_bytes": window.get("bytes"),
                           "measured_duration_ns": window.get("duration_ns"), "complete": window.get("complete")}


def local_ms(us):
    return "—" if us is None else f"{us / 1000:.3f}".replace(".", ",")


def count_quota(row):
    return f"{row['on_time']}/{row['eligible']}"


def fraction(value):
    return "—" if value is None else f"{value:.3f}%".replace(".", ",")


def topline(label, source):
    checks, logical = source["gates"], source["logical"]["total"]
    schedule = checks["schedule_1_ms"]
    values = [count_quota(schedule), local_ms(schedule.get("worst_ns", 0) / 1000 if schedule.get("worst_ns") is not None else None),
              count_quota(checks["logical_100_ms_all_subscribers"]),
              count_quota(checks["changed_state_tt6_3_ms_all_subscribers"]), fraction(logical["pdr_pct"]),
              fraction(logical["timely_pdr_pct"]), f"{logical['late']}/{logical['lost']}/{logical['unknown']}",
              str(source["duplicates"]["observed"]),
              str(source["duplicates"]["application_rejected"])]
    return "| " + " | ".join([label, *values]) + " |"


def tapline(label, report):
    total = report["total"]
    return "| " + " | ".join([label, count_quota(total), str(total["late"]), str(total["lost"]), str(total["unknown"]),
                              str(total["omitted"]), local_ms(total["delay"]["p99_us"]),
                              local_ms(total["jitter"]["p99_us"])]) + " |"


def markdown(report):
    lines = ["# PRP в GNS3 при управляемой нагрузке", "",
             "1 мс — своевременное выполнение шагов КЦ. 100 мс — логический RX исходного кадра у всех УСО. "
             "TT6 3 мс — принятие нового состояния всеми УСО. PDR и потери ниже относятся к парам «исходный кадр × УСО». "
             "Поздний RX до горизонта 5 с входит в доставку. Архивные прогоны оставлены отдельной группой, поскольку менялось наблюдение.",
             "", "## Сравнение режимов", "",
             "| Режим или прогон | ≤1 мс | Макс. КЦ, мс | ≤100 мс у всех | TT6 ≤3 мс у всех | PDR | PDR ≤100 мс | Поздние / потери / неполные | Лишние RX | Отклонены приложением |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for group_id, group in report["groups"].items():
        lines.append(topline(f"**{group['label']} ({group['runs']})**", group))
        lines.extend(topline(f"`{source['name']}`", source) for source in report["runs"] if source["group_id"] == group_id)
    lines.extend(("", "## Логические задержка и джиттер по УСО", "",
                  "Джиттер — абсолютная разность задержек двух соседних TX для одной пары. "
                  "Между фазами, прогонами и пропусками разности не вычислялись. p99 рассчитывается по объединённым измерениям каждой пары, "
                  "а объёмы выборки приведены рядом.", "",
                  "| Режим | УСО | TX | В срок / всего | PDR | PLR | p99 задержки, мс (N) | p99 джиттера, мс (N) |",
                  "|---|---|---:|---:|---:|---:|---:|---:|"))
    for group in report["groups"].values():
        for row in group["logical"]["by_pair"]:
            lines.append(f"| {group['label']} | {row['subscriber']} | {row['eligible']} | {count_quota(row)} | "
                         f"{fraction(row['pdr_pct'])} | {fraction(row['loss_pct'])} | "
                         f"{local_ms(row['delay']['p99_us'])} ({row['delay']['samples']}) | "
                         f"{local_ms(row['jitter']['p99_us'])} ({row['jitter']['samples']}) |")
    lines.extend(("", "## TAP → TAP на активных путях", "",
                  "| Режим или прогон | ≤100 мс | Поздние | Потери | Неполные | Отключённый путь | p99 задержки, мс | p99 джиттера, мс |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"))
    for group_id, group in report["groups"].items():
        if group["tap"]:
            lines.append(tapline(f"**{group['label']} ({group['tap_runs']})**", group["tap"]))
            lines.extend(tapline(f"`{source['name']}`", source["tap"]) for source in report["runs"]
                         if source["group_id"] == group_id and source["tap"])
    lines.extend(("", "## Фактический фон", "",
                  "Скорость измерена по байтам Ethernet-кадров на входах УСО‑2 за активный интервал. "
                  "При запоздалом пробуждении генератор пропускает просроченные слоты. Эти слоты учитываются отдельно от потерь кадров GOOSE.",
                  "", "| Прогон | Задано на активную LAN, Мбит/с | Измерено A, Мбит/с | Измерено B, Мбит/с |",
                  "|---|---:|---:|---:|"))
    for source in report["runs"]:
        if source["condition"] == "history":
            continue
        background = source["background"]
        loaded = background["loaded_lanes"]
        offered = background.get("offered_mbps_per_lane", "—") if loaded else 0
        rates = [(background.get("lanes", {}).get(lane, {}).get("measured") or {}).get("mbps") for lane in LANES]
        fields = ["—" if item is None else f"{item:.3f}".replace(".", ",") for item in rates]
        lines.append(f"| `{source['name']}` | {offered} | {fields[0]} | {fields[1]} |")
    notes = report["comparability"]
    lines.extend(("", "## Сопоставимость", "", f"SHA-256 сценария `{notes['scenario_sha256']}`.",
                  f"Совпали точки TAP — {'да' if notes['same_host_tap_layout'] else 'не подтверждено'}. "
                  f"Совпали параметры qdisc — {'да' if notes['same_tap_qdisc'] else 'не подтверждено'}. "
                  f"Измерение новых прогонов без трассы планировщика — {'да' if notes['no_scheduler_tracing'] else 'не подтверждено'}. "
                  f"Фактический фон в нагрузочных прогонах — {'подтверждён' if notes['background_measurements_complete'] else 'не подтверждён'}.",
                  "Метки PCAP показывают время наблюдения в точках Linux. Внутренние задержки OVS нельзя однозначно выделить из совпавших меток. "
                  "Числа характеризуют записанные выборки. Для оценки устойчивости изменений нужны повторы.", ""))
    for separation in notes["separations"]:
        reasons = " ".join(item["message"] for item in separation["reasons"])
        lines.append(f"- `{separation['left']}` и `{separation['right']}`. {reasons}")
    lines.extend(("", "Детализация по фазам и всем парам — в `comparison.csv` и `comparison.json`.", ""))
    return "\n".join(lines)


def write_reports(out, report):
    rows = list(csv_rows(report))
    column_names = list(dict.fromkeys(["scope", "condition", "run", "measurement", "lane", "subscriber", "phase",
                                       *(key for row in rows for key in row)]))
    csv_content = io.StringIO(newline="")
    writer = csv.DictWriter(csv_content, fieldnames=column_names)
    writer.writeheader()
    writer.writerows(rows)
    out.mkdir(parents=True, exist_ok=True)
    (out / "comparison.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "comparison.csv").write_bytes(csv_content.getvalue().encode("utf-8-sig"))
    (out / "comparison.md").write_text(markdown(report), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, help="Folder containing completed older, background-free runs")
    parser.add_argument("--baseline", type=Path, action="append", default=[])
    parser.add_argument("--lan-a", type=Path, action="append", default=[])
    parser.add_argument("--lan-ab", type=Path, action="append", default=[])
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        old = sorted(path for path in args.history.iterdir() if (path / "checks.json").is_file()) if args.history else []
        if args.history and not old:
            raise ValueError("В --history нет завершённых прогонов.")
        report = compare({"history": old, "none": args.baseline, "lan-a": args.lan_a, "lan-ab": args.lan_ab})
        write_reports(args.output_dir, report)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.exit(1, f"PRP load comparison: {exc}\n")


if __name__ == "__main__":
    main()
