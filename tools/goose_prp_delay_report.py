"""Explain PRP timing exceptions and duplicates using one recorded experiment."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path
import subprocess

from goose_redundancy_analysis import capture_epoch_ns, integer
from goose_redundancy_timing import device_offset, digest, node_path, read_json
from reconcile_goose_capture import alignment


NS_PER_MS = 1_000_000
RX_EVENTS = {"RX_FRAME_ACCEPTED", "MESSAGE_REJECTED"}
STATES = ("running", "runnable_off_cpu", "blocked", "unverified")
SCHED_EVENTS = {"switch_in", "switch_out", "wakeup"}


def time_difference(end, start):
    if end is None or start is None:
        return None
    return end - start


def clock_mapping(first, last, node, device, stamps):
    """Translate PCAP UTC to host monotonic within the sampled offset envelope."""
    offset = device_offset(node, device, first, last)
    low, high = alignment(first, last, node, min(stamps), max(stamps))
    return low + offset, high + offset


def clock_interval(stamp, offsets):
    return [stamp - offsets[1], stamp - offsets[0]]


def timeline(events, start, end):
    cursor, state = start, "unverified"
    stamps, values = [start], [state]
    for event in events:
        stamp, kind = event["t_ns"], event["kind"]
        if stamp < cursor or stamp > end:
            raise ValueError("События трассы не упорядочены или выходят за пределы записи.")
        cursor = stamp
        if kind == "switch_in":
            state = "running"
        elif kind == "switch_out":
            previous = event.get("state", "")
            state = "runnable_off_cpu" if previous.startswith("R") else "blocked" if previous else "unverified"
        elif kind == "wakeup" and state != "running":
            state = "runnable_off_cpu"
        else:
            continue
        stamps.append(stamp)
        values.append(state)
    return stamps, values


def state_totals(trace, start, phases, end):
    totals = Counter(dict.fromkeys(STATES, 0))
    index = bisect_right(trace, start)
    cursor = start
    while index < len(trace) and trace[index] < end:
        totals[phases[index - 1]] += trace[index] - cursor
        cursor = trace[index]
        index += 1
    totals[phases[index - 1]] += end - cursor
    return totals


def sched_breakdown(scheduler, node, start, end):
    if scheduler is None or start is None or end is None or node not in scheduler.get("nodes", {}):
        return {"status": "unverified", "reason": "no_matching_trace"}
    begin, finish = scheduler["coverage_ns"]
    lo, hi = start
    if not begin <= lo <= hi <= end <= finish:
        return {"status": "unverified", "reason": "outside_trace_coverage"}
    thread = scheduler["nodes"][node]
    stamps, states = thread["timeline"]
    lower = state_totals(stamps, hi, states, end)
    upper = state_totals(stamps, lo, states, end)
    status = "verified" if not upper["unverified"] else "partial" if upper["unverified"] < end - lo else "unverified"
    return {"status": status, "tid": thread["tid"], "resolution_ns": scheduler.get("resolution_ns"),
            "ns": {key: [lower[key], upper[key]] for key in STATES}}


def scheduler_input(path, first, ready_path=None):
    if not path.is_file():
        return None, "Трасса планировщика для этого прогона отсутствует."
    try:
        trace = read_json(path)
        if trace["valid"] is not True or trace["clock"] != "monotonic" or trace["boot_id"] != first["boot_id"]:
            raise ValueError("Не подтверждены полнота трассы и единые монотонные часы.")
        begin, end = trace["coverage_ns"]
        if not 0 < begin < end:
            raise ValueError("Некорректный интервал трассы.")
        if ready_path is not None and ready_path.is_file():
            expected = {node: row["host_tid"] for node, row in read_json(ready_path)["devices"].items()}
            actual = {node: row["tid"] for node, row in trace["nodes"].items()}
            if expected != actual:
                raise ValueError("Трасса относится к другим экземплярам процессов GOOSE.")
        for thread in trace["nodes"].values():
            events = thread["events"]
            thread["timeline"] = timeline((event for event in events if event["kind"] in SCHED_EVENTS
                                           and begin <= event["t_ns"] <= end), begin, end)
    except (KeyError, TypeError, ValueError, OSError) as error:
        return None, str(error)
    return trace, None


def socket_trace(scheduler, node, rx, read, unique_rx):
    if not scheduler or not rx or read is None:
        return None
    thread = scheduler["nodes"].get(node)
    coverage = scheduler["coverage_ns"]
    if not thread or not coverage[0] <= rx[0] <= read <= coverage[1]:
        return None
    resolution = scheduler.get("resolution_ns", 0)
    fd = thread.get("socket", {}).get("fd")
    if fd is None:
        return None
    exits = [event for event in thread["events"] if event["kind"] == "recv_exit" and event.get("fd") == fd
             and rx[0] - resolution <= event["t_ns"] <= read]
    if not exits or exits[-1].get("ret", 0) <= 0 or len(exits) > 1 and exits[-1]["t_ns"] == exits[-2]["t_ns"]:
        return {"status": "unverified_recvmsg"}
    last = exits[-1]
    enter, exited = last["enter_ns"], last["t_ns"]
    if not coverage[0] <= enter <= exited:
        return {"status": "unverified_recvmsg"}
    result = {"status": "recvmsg_observed", "fd": fd, "tid": thread["tid"], "resolution_ns": resolution,
              "recv_enter_ns": enter, "recv_exit_ns": exited, "recv_bytes": last["ret"],
              "recv_exit_to_socket_read_ns": [max(0, read - exited - resolution), read - exited]}
    if not thread.get("socket_valid") or not unique_rx:
        return result
    socket_start, socket_end = thread["socket_coverage_ns"]
    if socket_start <= rx[0] <= exited <= socket_end:
        result["socket_ready_candidates_ns"] = [event["t_ns"] for event in thread["events"]
                                                 if event["kind"] == "socket_ready"
                                                 and rx[0] - resolution <= event["t_ns"] <= exited]
        result["socket_ready_link_to_packet"] = "timestamp_only"
    return result


def frame_map(network):
    frames = defaultdict(list)
    for row in network["frames"]:
        if not row["ambiguous_tx"]:
            frames[row["st_num"], row["sq_num"]].append(row)
    return frames


def correlate_frames(result, index, node, devices, anchors):
    send = result.get("send_ns")
    read = result.get("socket_read_ns")
    candidates = index.get((result.get("st_num"), result.get("sq_num")), ())
    if not candidates or not send:
        return None, None, "no_packet_or_confirmed_send"
    first, last = anchors
    matches = []
    for candidate in candidates:
        member = candidate["per_subscriber"].get(node, {})
        observed = member.get("logical_rx_matching_frames", [])
        if not observed and member.get("logical_rx_ns") is not None:
            observed = [{"at_ns": member["logical_rx_ns"], "frame_number": member["logical_rx_frame_number"]}]
        wall_times = [candidate["tx_ns"], *(row["at_ns"] for row in observed)]
        try:
            offsets = clock_mapping(first, last, node, devices[node], wall_times)
        except (KeyError, ValueError):
            continue
        tx = clock_interval(candidate["tx_ns"], offsets)
        if send[0] <= tx[1] and tx[0] <= send[1]:
            receivers = [{**row, "mono_ns": clock_interval(row["at_ns"], offsets)} for row in observed]
            matches.append((candidate, tx, [row for row in receivers if read is None or row["mono_ns"][0] <= read]))
    if len(matches) != 1:
        reason = "ambiguous_packet_match" if matches else "clock_or_time_relation_unverified"
        return None, None, reason
    candidate, tx, receivers = matches[0]
    member = candidate["per_subscriber"].get(node, {})
    rx = [min(row["mono_ns"][0] for row in receivers), max(row["mono_ns"][1] for row in receivers)] if receivers else None
    return ({"tx": candidate["tx_frame_number"], "rx": receivers[0]["frame_number"] if len(receivers) == 1 else None,
             "rx_capture_candidates": receivers, "first_logical_rx": member.get("logical_rx_frame_number"),
             "logical_tx_mono_ns": tx, "logical_rx_mono_ns": rx, "network_ns": member.get("logical_delay_ns"),
             "physical_lanes": member.get("lanes"), "publisher_lanes": candidate["publisher_lanes"],
             "physical_to_logical_timestamp_delta_ns": member.get("wire_to_logical_timestamp_delta_ns")}, rx,
            None if len(receivers) == 1 else "ambiguous_logical_rx" if receivers else "unconfirmed_logical_rx")


def receive_stages(step, result, node, devices, anchors, index, scheduler):
    applied = step.get("apply_ns")
    send = result.get("send_ns")
    read, callback, accept = (result.get(key) for key in ("socket_read_ns", "callback_ns", "accept_ns"))
    packet, rx, reason = correlate_frames(result, index, node, devices, anchors)
    rx_before_read = [max(0, read - rx[1]), read - rx[0]] if rx and read is not None else None
    tx = packet["logical_tx_mono_ns"] if packet else None
    segments = {
        "apply_end_to_send_begin_ns": send[0] - applied[1] if applied and send else None,
        "send_call_duration_ns": send[1] - send[0] if send else None,
        "send_begin_to_logical_tx_ns": [max(0, tx[0] - send[0]), min(tx[1], send[1]) - send[0]] if tx else None,
        "logical_tx_to_logical_rx_ns": packet["network_ns"] if packet else None,
        "logical_rx_timestamp_to_socket_read_ns": rx_before_read,
        "socket_read_to_callback_ns": time_difference(callback, read),
        "callback_to_accept_ns": [value - callback for value in accept] if accept and callback is not None else None,
        "deadline_to_accept_ns": [value - step["deadline_ns"] for value in accept] if accept else None,
    }
    before_read = [min(stamp, read) for stamp in rx] if rx and read is not None else None
    return {**result, "segments": segments, "packet": packet, "packet_match_error": reason,
            "scheduler_between_rx_timestamp_and_read": sched_breakdown(scheduler, node, before_read, read),
            "socket_trace": socket_trace(scheduler, node, before_read, read, reason is None)}


def late_steps(checks, devices, anchors, index, scheduler):
    schedule = checks["checks"]["schedule"]
    violations = {(row["node"], str(row["step"])): row for row in schedule["violations"]
                  if row["kind"] == "lateness"}
    changes = {(row["node"], str(row["step"])): row for row in checks["changes"]}
    results = []
    for row in checks["steps"]:
        identity = row["node"], str(row["step"])
        change = changes.get(identity, row)
        subscriber_rows = change.get("subscribers", {})
        violation = violations.get(identity)
        if violation is None and all(value["status"] == "on_time" for value in subscriber_rows.values()):
            continue
        start, applied = change.get("apply_ns", (None, None))
        wake, decision, deadline = (change.get(key) for key in ("loop_wake_ns", "decision_ns", "deadline_ns"))
        stages = {"deadline_to_loop_wake_ns": time_difference(wake, deadline),
                  "loop_wake_to_decision_ns": time_difference(decision, wake),
                  "decision_to_apply_begin_ns": time_difference(start, decision),
                  "apply_duration_ns": time_difference(applied, start)}
        sched_end = max(wake, deadline) if wake is not None else None
        results.append({**change, "schedule_violation": violation, "publisher_segments": stages,
                        "scheduler_between_deadline_and_loop_wake": (
                            sched_breakdown(scheduler, row["node"], [deadline, deadline], sched_end)),
                        "subscribers": {node: receive_stages(change, evidence, node, devices, anchors, index, scheduler)
                                        for node, evidence in subscriber_rows.items()}})
    return results


def host_observations(folder, manifest, tshark):
    points = {point["interface_id"]: (point["node"], point["role"]) for point in manifest["host_points"]}
    if (len(points) != len(manifest["host_points"]) or len(set(points.values())) != len(points)
            or any(type(identity) is not int or identity < 0 for identity in points)):
        raise ValueError("Некорректная идентификация дополнительных TAP в манифесте.")
    capture = (folder / manifest["capture"]).resolve()
    if not capture.is_relative_to(folder.resolve()):
        raise ValueError("Захват TAP должен находиться в папке прогона.")
    interfaces = ",".join(str(identity) for identity in points)
    stream = manifest["stream"]
    selected = f"frame.interface_id in {{{interfaces}}} && prp && goose.appid == {integer(stream['appid'])}"
    selected += f" && goose.gocbRef == {json.dumps(stream['gocb_ref'])}"
    fields = ("frame.interface_id", "frame.number", "frame.time_epoch", "goose.stNum", "goose.sqNum",
              "prp.trailer.prp_sequence_nr", "prp.trailer.prp_lan")
    command = [str(tshark), "-r", "-", "-n", "-Y", selected, "-T", "fields", "-E", "occurrence=f"]
    for name in fields:
        command.extend(("-e", name))
    with capture.open("rb") as source:
        response = subprocess.run(command, stdin=source, capture_output=True, text=True, encoding="utf-8", timeout=120)
    if response.returncode:
        raise ValueError(response.stderr.strip() or "TShark не смог разобрать наблюдения TAP.")
    matching = defaultdict(list)
    for line in response.stdout.splitlines():
        identity, number, time, st_num, sq_num, sequence, lan_id = line.split("\t")
        node, role = points[int(identity)]
        if role not in {"host_lan_a", "host_lan_b"} or integer(lan_id) != (10 if role == "host_lan_a" else 11):
            continue
        key = node, role, integer(st_num), integer(sq_num), integer(sequence)
        matching[key].append({"at_ns": capture_epoch_ns(time), "frame_number": int(number), "interface_id": int(identity)})
    return matching


def tap_segments(packet, publisher, node, result, host):
    if not packet:
        return None
    stages = {}
    for lane, target in packet["physical_lanes"].items():
        sender, receiver = packet["publisher_lanes"][lane]["tx"], target["rx"]
        if (sender is None or receiver is None or sender["wire_sequence"] != receiver["wire_sequence"]
                or sender["copies"] != 1 or receiver["copies"] != 1):
            stages[lane] = {"status": "unverified", "reason": "missing_or_ambiguous_endpoint_frames"}
            continue
        key = "host_" + lane, result["st_num"], result["sq_num"], sender["wire_sequence"]
        bounds = sender["at_ns"], receiver["at_ns"]
        from_kc = [row for row in host[publisher, *key] if bounds[0] <= row["at_ns"] <= bounds[1]]
        at_uso = [row for row in host[node, *key] if bounds[0] <= row["at_ns"] <= bounds[1]]
        if len(from_kc) != 1 or len(at_uso) != 1 or from_kc[0]["at_ns"] > at_uso[0]["at_ns"]:
            stages[lane] = {"status": "unverified", "reason": "nonunique_or_unordered_tap_observations",
                            "kc_tap_candidates": from_kc, "uso_tap_candidates": at_uso}
            continue
        first, last = from_kc[0], at_uso[0]
        stages[lane] = {"status": "matched", "kc_tap": first, "uso_tap": last,
                        "kc_eth_to_kc_tap_ns": first["at_ns"] - bounds[0],
                        "kc_tap_to_uso_tap_ns": last["at_ns"] - first["at_ns"],
                        "uso_tap_to_uso_eth_ns": bounds[1] - last["at_ns"]}
    return stages


def application_events(path, wanted, device, stream, evidence):
    matches = defaultdict(list)
    try:
        if evidence.get("run") != device["run"] or evidence.get("sha256") != digest(path):
            return None
        with path.open(encoding="utf-8") as source:
            for number, line in enumerate(source, 1):
                event = line.partition(" ")[0].removeprefix("event=")
                if event not in RX_EVENTS:
                    continue
                head, delimiter, body = line.partition(" detail=")
                fields = dict(part.split("=", 1) for part in head.split())
                if not delimiter or fields.get("stream") != stream or fields.get("run") != device["run"]:
                    continue
                st, sq = (fields.get(key) for key in ("stNum", "sqNum"))
                if not st or not sq or not st.isdecimal() or not sq.isdecimal():
                    continue
                identity = int(st), int(sq)
                if identity not in wanted:
                    continue
                details = dict(part.split("=", 1) for part in body.split() if "=" in part)
                matches[identity].append({"event": event, "log": [path.name, number],
                                          "mono_ms": int(fields["mono_ms"]), "reason": details.get("reason")})
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return matches


def delivery_exceptions(network, folder, devices, anchors, checks):
    duplicates = []
    failures = []
    identities = Counter((row["st_num"], row["sq_num"]) for row in network["frames"])
    wanted = defaultdict(set)
    dedup_counts = defaultdict(Counter)
    for frame in network["frames"]:
        identity = frame["st_num"], frame["sq_num"]
        meta = {key: frame[key] for key in ("phase_id", "tx_frame_number", "tx_ns", "st_num", "sq_num")}
        for node, result in frame["per_subscriber"].items():
            key = frame["phase_id"], node
            dedup_counts[key][result["dedup_status"]] += 1
            if result["timely"] is not True:
                failures.append({**meta, "node": node, "status": result["logical_status"],
                                 "deadline_passed": result["timely"], "delay_ns": result["logical_delay_ns"],
                                 "logical_rx_frame": result["logical_rx_frame_number"], "physical_lanes": result["lanes"]})
            if result["dedup_status"] == "duplicate":
                duplicates.append({**meta, "node": node, "copies": result["logical_rx_copies"],
                                   "logical_rx_frames": result["logical_rx_matching_frames"], "physical_lanes": result["lanes"],
                                   "publisher_lanes": frame["publisher_lanes"]})
                if identities[identity] == 1:
                    wanted[node].add(identity)
    evidence = checks["evidence"]["subscribers"]
    journal = {node: application_events(node_path(folder, node, ".log"), values, devices[node], checks["stream"],
                                        evidence.get(node, {}))
               for node, values in wanted.items()}
    first, last = anchors
    for duplicate in duplicates:
        node = duplicate["node"]
        key = duplicate["st_num"], duplicate["sq_num"]
        entries = journal.get(node)
        duplicate["application_events"] = None
        if entries is None or identities[key] != 1:
            continue
        stamps = [row["at_ns"] for row in duplicate["logical_rx_frames"]]
        try:
            low, high = alignment(first, last, node, min(stamps), max(stamps))
        except (KeyError, ValueError):
            continue
        beginning_ms = (min(stamps) - high) // NS_PER_MS
        end_ms = (max(stamps) - low) // NS_PER_MS + network["correlation_horizon_ms"]
        duplicate["application_events"] = [entry for entry in entries.get(key, ())
                                           if beginning_ms <= entry["mono_ms"] <= end_ms]
    return failures, duplicates, [{"phase": phase, "node": node, **counts} for (phase, node), counts in dedup_counts.items()]


def analyze(folder, scheduler_path, tshark="tshark", *, checks=None, network=None):
    anchors = tuple(read_json(folder / f"clock-{edge}.json") for edge in ("before", "after"))
    devices = read_json(folder / "devices.json")
    checks = read_json(folder / "checks.json") if checks is None else checks
    network = read_json(folder / "network.json") if network is None else network
    manifest_path = folder / "redundancy-manifest.json"
    manifest_hash = digest(manifest_path)
    manifest = read_json(manifest_path)
    if any(row["manifest_sha256"] != manifest_hash or row["mode"] != "prp" for row in (checks, network)):
        raise ValueError("Отчёты не относятся к этому PRP-захвату.")
    scheduler, scheduler_error = scheduler_input(scheduler_path, anchors[0], folder / "run-ready.json")
    violations = late_steps(checks, devices, anchors, frame_map(network), scheduler)
    missing, duplicates, totals = delivery_exceptions(network, folder, devices, anchors, checks)
    host_capture_error = None
    if manifest.get("host_points") and violations:
        try:
            host = host_observations(folder, manifest, tshark)
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
            host_capture_error = str(error)
        else:
            for step in violations:
                for node, result in step["subscribers"].items():
                    result["host_tap_segments"] = tap_segments(result["packet"], manifest["publisher"], node, result, host)
    return {"format": "goose-prp-delay-report/v1", "manifest_sha256": manifest_hash,
            "checks": checks["checks"], "network_quality": network["status"], "network_missed_or_unverified": missing,
            "clock_mapping": "endpoint_sampled_offset_envelope", "scheduler_error": scheduler_error,
            "host_capture_error": host_capture_error,
            "device_names": {node: row.get("name", node) for node, row in devices.items()},
            "steps": violations, "duplicates": duplicates, "dedup_per_phase": totals,
            "excess_logical_copies": sum(row["copies"] - 1 for row in duplicates),
            "notes": ["Метки логического RX и промежуточного TAP могут наследовать метку кадра в Linux. "
                      "Разность меток TAP характеризует точки наблюдения.",
                      "Пробуждение и переключение потока показывают состояние TID в этом интервале. "
                      "Для привязки пробуждения к конкретному кадру нужна отметка готовности его сокета.",
                      "Длительность вызова send учитывается отдельно. Логический TX может произойти до возврата."]}


def milliseconds(value):
    if value is None:
        return "—"
    if isinstance(value, list):
        return "–".join(milliseconds(part) for part in value)
    return f"{value / NS_PER_MS:.3f}".replace(".", ",")


def markdown(report):
    checks, names = report["checks"], report["device_names"]
    schedule_counts = checks["schedule"]
    network_counts = checks["network"].get("network_asdr", {})
    state_counts = checks["tt6"].get("state_asdr", {})
    labels = {"passed": "выполнен", "failed": "нарушен", "unverified": "не подтверждён",
              "not_applicable": "не применим"}
    lines = ["# Разбор задержек PRP", "", "| Порог | Результат | Наблюдение |", "|---|---|---|"]
    lines.append(f"| 1 мс · расписание КЦ | {labels[schedule_counts['status']]} | "
                 f"Измерено {schedule_counts['measured_steps']}/{schedule_counts['expected_steps']} шагов. "
                 f"Максимум {milliseconds(schedule_counts.get('worst_lateness_ns'))} мс |")
    for key, name, counts in (("network", "кадр у всех УСО", network_counts),
                              ("tt6", "новое состояние у всех УСО", state_counts)):
        check = checks[key]
        lines.append(f"| {check['limit_ms']} мс · {name} | {labels[check['status']]} | "
                     f"В срок {counts.get('on_time', '—')}/{counts.get('eligible', '—')} |")
    lines.extend(("", "## Опоздания и неполное наблюдение", ""))
    if report["scheduler_error"]:
        lines.extend((report["scheduler_error"], ""))
    if report["host_capture_error"]:
        lines.extend((report["host_capture_error"], ""))
    if not report["steps"]:
        lines.extend(("Выявленных отклонений расписания и TT6 нет.", ""))
    for step in report["steps"]:
        lines.extend((f"### Шаг {step['step']} · {step['phase'] or 'фаза не подтверждена'}", ""))
        schedule = step["schedule_violation"]
        if schedule:
            times = [milliseconds(value) for value in step["publisher_segments"].values()]
            lines.extend((f"От дедлайна до применения на КЦ прошло до {milliseconds(schedule['measured_ns'])} мс.",
                          f"Дедлайн → пробуждение → решение → начало применения → применение. {', '.join(times)} мс."))
            sched = step["scheduler_between_deadline_and_loop_wake"].get("ns", {})
            if sched:
                lines.append(f"До пробуждения поток КЦ был готов к CPU {milliseconds(sched['runnable_off_cpu'])} мс, "
                             f"заблокирован {milliseconds(sched['blocked'])} мс и выполнялся {milliseconds(sched['running'])} мс.")
            lines.append("")
        lines.extend(("| УСО | TT6, мс | Применение → отправка | Отправка → TX | TX → RX | Метка RX → чтение | Чтение → callback | Callback → принято | Готов к CPU до чтения |",
                      "|---|---|---|---|---|---|---|---|---|"))
        for node, evidence in step["subscribers"].items():
            pieces = evidence["segments"]
            stages = [pieces[key] for key in ("apply_end_to_send_begin_ns", "send_begin_to_logical_tx_ns",
                       "logical_tx_to_logical_rx_ns", "logical_rx_timestamp_to_socket_read_ns",
                       "socket_read_to_callback_ns", "callback_to_accept_ns")]
            ready = evidence["scheduler_between_rx_timestamp_and_read"].get("ns", {}).get("runnable_off_cpu")
            label = milliseconds(evidence["latency_ns"]) if "latency_ns" in evidence else evidence["status"]
            values = " | ".join(milliseconds(value) for value in (*stages, ready))
            lines.append(f"| {names[node]} | {label} | {values} |")
        lines.append("")
        for node, evidence in step["subscribers"].items():
            for lane, tap in (evidence.get("host_tap_segments") or {}).items():
                if tap["status"] != "matched":
                    continue
                fields = ("kc_eth_to_kc_tap_ns", "kc_tap_to_uso_tap_ns", "uso_tap_to_uso_eth_ns")
                values = " → ".join(milliseconds(tap[key]) for key in fields)
                lines.append(f"- {names[node]} · {lane.upper()} · eth КЦ → TAP КЦ → TAP УСО → eth УСО. {values} мс.")
    good = sum(row.get("once", 0) + row.get("duplicate", 0) for row in report["dedup_per_phase"])
    unknown = sum(row.get("unverified", 0) for row in report["dedup_per_phase"])
    lines.extend(("## Дубли и сетевые исключения", "",
                  f"Лишних логических копий — {report['excess_logical_copies']} на {good} подтверждённых пар «исходный кадр — УСО». "
                  f"Дедупликация не подтверждена для {unknown} пар.", ""))
    for row in report["duplicates"]:
        frames = ", ".join(str(frame["frame_number"]) for frame in row["logical_rx_frames"])
        wire = [lane["rx"]["wire_sequence"] for lane in row["physical_lanes"].values() if lane.get("rx")]
        sequence = f" RCT sequence {', '.join(str(value) for value in wire)}." if wire else ""
        events = row["application_events"]
        details = "нет подтверждённого сопоставления с журналом" if events is None else ", ".join(
            f"{event['event']} ({event['reason']})" if event["reason"] else event["event"] for event in events) or "записей журнала нет"
        lines.append(f"- {names[row['node']]} · {row['phase_id']} · stNum {row['st_num']} · sqNum {row['sq_num']}. "
                     f"Кадры PCAPNG № {frames}.{sequence} Приложение — {details}.")
    exceptions = report["network_missed_or_unverified"]
    lines.extend(("", f"Записей сети с пропуском порога или неполным доказательством — {len(exceptions)}.", ""))
    for row in exceptions[:20]:
        paths = [f"{name.upper()} {milliseconds(lane['physical_delay_ns'])} мс" for name, lane in row["physical_lanes"].items()
                 if lane["physical_delay_ns"] is not None]
        lanes = f" Физические участки — {', '.join(paths)}." if paths else ""
        lines.append(f"- {names[row['node']]} · {row['phase_id']} · TX № {row['tx_frame_number']} · {row['status']}. "
                     f"Логический TX→RX {milliseconds(row['delay_ns'])} мс.{lanes}")
    if len(exceptions) > 20:
        lines.append("Полный перечень сетевых исключений сохранён в JSON-отчёте.")
    lines.extend(("", *report["notes"], ""))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--scheduler", type=Path, help="trace/scheduler.json по умолчанию")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--markdown", type=Path)
    parser.add_argument("--tshark", default="tshark", help="исполняемый файл для разбора дополнительных TAP")
    args = parser.parse_args()
    try:
        report = analyze(args.folder, args.scheduler or args.folder / "trace" / "scheduler.json", args.tshark)
        payload = json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) + "\n"
        if args.output:
            args.output.write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
        if args.markdown:
            args.markdown.write_text(markdown(report), encoding="utf-8")
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
