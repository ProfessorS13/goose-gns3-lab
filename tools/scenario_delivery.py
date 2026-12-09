"""Calculate delivery from the capture and evidence saved by a scenario run."""

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from decimal import Decimal
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from analyze_goose_capture import measure_stream, observation_window, read_observations
from capture_goose_taps import clock_discontinuity
from compact_run import MANIFEST as COMPACT_MANIFEST, read_compact_into
from dataset_summary import asdr_publications, summarize_asdr
from goose_receive import MS, join_events
from goose_timing import ClockBatches, TT6_LIMIT_NS, correlate, tt6_delivery
from lab_delivery import Attachment, expected_pairs, stream_signature
from lab_devices import write_json
from lab_metrics import VM_RESOURCES
from mandatory_checks import TAP_LIMIT_MS as WAIT_MS, TAP_METHOD, TT6_METHOD, mandatory_checks
from reconcile_goose_capture import alignment, monotonic_offset, parse_log


FORMAT = "goose-scenario-delivery/v2"
TRAFFIC_PHASES = "traffic-phases.json"
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
INPUTS = ("devices.json", "clock-before.json", "clock-after.json", "capture-clock.jsonl", "capture.pcapng",
          "delay-check.json", "continuity.json", "tap-counters.json", TRAFFIC_PHASES)
TOPOLOGY_INPUTS = ("topology.json", "ovs.json")
REVIEW_INPUTS = ("delivery.json", "timing.json", "qos-before.json", "qos-after.json", "switch-model-before.json",
                 "switch-model-after.json", "traffic.jsonl", "qos-active-end.json", "qos-drain-end.json", VM_RESOURCES)
MANUAL_JOURNAL = "manual-actions.jsonl"
CONFIG_EPOCHS = "config-epochs.jsonl"


def read_json(path):
    return json.loads(path.read_bytes())


def object_value(value):
    return value if isinstance(value, dict) else {}


def optional_snapshot(path):
    try:
        return object_value(read_json(path))
    except (OSError, ValueError):
        return {}


def active_tx_end(folder, start, end, *, clock=None):
    """Return the monitored active TX cutoff, or the physical capture end in an older run."""
    path = folder / TRAFFIC_PHASES
    if not path.is_file():
        return end
    phase = object_value(read_json(path))
    boundary = phase.get("active_end_ns")
    stop = phase.get("active_end_mono_ns")
    drain = phase.get("drain_observed_end_mono_ns")
    requested = phase.get("capture_tail_requested_ms")
    sample = object_value(phase.get("active_end_clock"))
    wall_ns, mono_before = sample.get("wall_ns"), sample.get("mono_before_ns")
    bracket = phase.get("active_stop_bounds_mono_ns")
    error = "Граница активной фазы не подтверждена. Выберите явное окно TX для диагностики."
    if (phase.get("format") != "goose-traffic-phases/v1" or phase.get("status") != "verified"
            or not phase.get("boot_id") or (clock is not None and phase["boot_id"] != clock[0].get("boot_id"))
            or any(type(value) is not int for value in (boundary, stop, drain, requested, wall_ns, mono_before))
            or not isinstance(bracket, list) or len(bracket) != 2 or any(type(value) is not int for value in bracket)
            or not 0 < bracket[0] <= bracket[1] <= stop
            or not bracket[1] <= mono_before <= stop or sample.get("mono_after_ns") != stop or wall_ns + 1 != boundary
            or not start < boundary < end or phase.get("capture_end_ns") != end
            or stop <= 0 or requested < 0 or (requested == 0 and object_value(phase.get("window")).get("rx_tail_s") != 0)
            or drain - stop < requested * MS):
        raise ValueError(error)
    if clock is not None:
        host = optional_snapshot(folder / "clock-before.json")
        host_offset = host.get("monotonic_offset_ns")
        if host.get("boot_id") != phase["boot_id"] or type(host_offset) is not int:
            raise ValueError(error)
        capture_offset = monotonic_offset(clock[0].get("timens_offsets", ())) - host_offset
        if not any(batch.get("event") == "capture_batch" and batch["end_ns"] <= end
                   and batch["before_wall_ns"] - capture_offset == drain for batch in clock):
            raise ValueError(error)
    return boundary


def event_tx_start(folder, phase, clock):
    """Convert the planned event origin to the earliest compatible TAP timestamp in its batch."""
    origin = phase["measure_start_mono_ns"]
    last = phase.get("measure_end_mono_ns")
    if type(origin) is not int or type(last) is not int or not 0 < origin <= last <= phase["active_end_mono_ns"]:
        raise ValueError("Не подтверждены монотонные границы событийного сценария.")
    host = read_json(folder / "clock-before.json")
    origin += monotonic_offset(clock[0]["timens_offsets"]) - host["monotonic_offset_ns"]
    for batch in clock:
        if (batch.get("event") == "capture_batch"
                and batch["start_before_wall_ns"] <= origin <= batch["end_mono_ns"]):
            offset = min(batch["start_ns"] - batch["start_mono_ns"], batch["end_ns"] - batch["end_mono_ns"])
            return max(batch["start_ns"], origin + offset)
    raise ValueError("Начало измерения не покрыто часами захвата.")


def tap_counter_result(snapshots, taps, *, staged=False):
    final_phase = "drain_after" if staged else "after"
    snapshots = [object_value(snapshots.get(phase)) for phase in ("before", final_phase)]
    old_boot, new_boot = (snapshot.get("boot_id") for snapshot in snapshots)
    before, after = (object_value(snapshot.get("taps")) for snapshot in snapshots)
    result = {}
    for name in taps:
        first, last = (object_value(taps.get(name)) for taps in (before, after))
        old, new = first.get("rx_dropped"), last.get("rx_dropped")
        if not old_boot or not new_boot or not first.get("ifindex") or type(old) is not int or type(new) is not int:
            result[name] = {"status": "unavailable"}
        elif old_boot != new_boot or first["ifindex"] != last.get("ifindex") or not 0 <= old <= new:
            result[name] = {"status": "discontinuous"}
        else:
            result[name] = {"status": "available", "rx_dropped_delta": new - old,
                            "ifindex": first["ifindex"]}
    return result


def observation_bounds(snapshot, key):
    bounds = snapshot.get(key)
    if (isinstance(bounds, list) and len(bounds) == 2
            and all(type(value) is int for value in bounds) and 0 <= bounds[0] <= bounds[1]):
        return bounds
    return None


def observed_htb_limit(port):
    """Read the one rate=ceil HTB class of a verified output from the kernel snapshot."""
    if port.get("verified") is not True or port.get("backend") != "tc-ets":
        return None
    classes = object_value(port.get("kernel")).get("classes")
    if not isinstance(classes, list):
        return None
    classes = [row for row in classes if object_value(row).get("class") == "htb"]
    if len(classes) == 1:
        htb = classes[0]
        rate = htb.get("rate")
        if htb.get("root") and htb.get("handle") == "1:1" and type(rate) is int and rate > 0 and rate == htb.get("ceil"):
            return rate * 8  # tc -j class supplies this value in bytes/s.
    return None


def egress_utilization(tap, before, after, qos_before, qos_after):
    policy_before, policy_after = (object_value(qos.get("port_configs")).get(tap) for qos in (qos_before, qos_after))
    port_before, port_after = (object_value(object_value(qos.get("port_status")).get(tap))
                               for qos in (qos_before, qos_after))
    limit = observed_htb_limit(port_before)
    if not policy_before or policy_before != policy_after or limit != observed_htb_limit(port_after):
        limit = None
    result = {"status": "counters_unavailable", "source": "tap_tx_bytes",
              "limit_bps": limit, "tx_bps": None, "rx_bps": None, "utilization_pct": None}
    old, new = (object_value(object_value(snapshot.get("taps")).get(tap)) for snapshot in (before, after))
    mono_before, mono_after = (observation_bounds(snapshot, "monotonic_ns") for snapshot in (before, after))
    wall_before, wall_after = (observation_bounds(snapshot, "observed_ns") for snapshot in (before, after))
    boot = before.get("boot_id")
    index = old.get("ifindex")
    fields = ("tx_bytes", "rx_bytes", "tx_packets", "rx_packets", "tx_dropped", "rx_dropped")
    counters = {key for key in fields if type(old.get(key)) is int and type(new.get(key)) is int}
    if not boot or not index or not counters or not all((mono_before, mono_after, wall_before, wall_after)):
        return result
    duration_ns = (sum(mono_after) - sum(mono_before)) // 2
    start, end = sum(wall_before) // 2, sum(wall_after) // 2
    offset_before = wall_before[0] - mono_before[1], wall_before[1] - mono_before[0]
    offset_after = wall_after[0] - mono_after[1], wall_after[1] - mono_after[0]
    clock_step = max(offset_after[0] - offset_before[1], offset_before[0] - offset_after[1]) > 1_000_000
    if (boot != after.get("boot_id") or index != new.get("ifindex")
            or mono_before[1] >= mono_after[0] or wall_before[1] >= wall_after[0] or clock_step
            or any(not 0 <= old[key] <= new[key] for key in counters)):
        return dict(result, status="discontinuous", limit_bps=None)
    deltas = {key: new[key] - old[key] for key in fields if key in counters}
    for direction in ("tx", "rx"):
        if direction + "_bytes" in deltas:
            result[direction + "_bps"] = deltas[direction + "_bytes"] * 8_000_000_000 / duration_ns
    result.update(ifindex=index, counter_deltas=deltas,
                  window={"start_ns": str(start), "end_ns": str(end), "duration_s": duration_ns / 1_000_000_000,
                          "monotonic_start_ns": str(sum(mono_before) // 2),
                          "monotonic_end_ns": str(sum(mono_after) // 2)})
    tx_bps = result["tx_bps"]
    if tx_bps is None:
        return result
    if (not policy_before and not policy_after
            and all(isinstance(qos.get("port_configs"), dict) and isinstance(qos.get("ports"), list)
                    and tap in qos["ports"] and not qos.get("blocked")
                    for qos in (qos_before, qos_after))):
        return dict(result, status="no_egress_limit")
    initial, final = (object_value(port.get("kernel")) for port in (port_before, port_after))
    initial_wall, final_wall = (observation_bounds(kernel, "observed_ns") for kernel in (initial, final))
    if (limit is None or not port_before.get("state_revision")
            or port_before["state_revision"] != port_after.get("state_revision")
            or any(kernel.get("boot_id") != boot or kernel.get("ifindex") != index for kernel in (initial, final))
            or not initial_wall or not final_wall or initial_wall[1] > wall_before[0] or final_wall[0] < wall_after[1]):
        return dict(result, status="limit_unverified", limit_bps=None)
    return dict(result, status="available", utilization_pct=100 * tx_bps / limit)


def link_utilization(folder, snapshots, pairs):
    before, after = (object_value(snapshots.get(phase)) for phase in ("before", "after"))
    qos_before, qos_after = (optional_snapshot(folder / f"qos-{phase}.json") for phase in ("before", "after"))
    taps = set(object_value(before.get("taps"))) | set(object_value(after.get("taps"))) | {row["target_tap"] for row in pairs}
    phase_windows = (folder / TRAFFIC_PHASES).is_file()
    drain = object_value(snapshots.get("drain_after"))
    result = {}
    for tap in sorted(taps):
        metric = egress_utilization(tap, before, after, qos_before, qos_after)
        metric["counter_scope"] = "active" if phase_windows else "recorded_snapshot_interval"
        if phase_windows:
            observed = egress_utilization(tap, after, drain, {}, {})
            metric["drain_counters"] = {
                "status": ("available" if "counter_deltas" in observed else observed["status"]),
                "window": observed.get("window"), "counter_deltas": observed.get("counter_deltas"),
            }
        result[tap] = metric
    return result


def offset(value):
    value = value.replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
        raise ValueError("Используйте миллисекунды, до шести знаков после точки.")
    return int(Decimal(value) * 1_000_000)


def supported(pair):
    net = pair.get("tap_delivery", {})
    return net if net.get("quality_ok") and net.get("eligible", 0) > 0 else None


def compare_reports(reference, candidate):
    def index(report):
        return {(pair["publisher"], pair["subscriber"], pair["stream"], pair.get("epoch", 0)): pair
                for pair in report["pairs"]}

    left, right = index(reference), index(candidate)
    same_method = all(reference[key] == candidate[key] for key in ("format", "network_wait_ms"))
    same_project = reference.get("project") == candidate.get("project")
    rows = []
    for key in sorted(left.keys() | right.keys()):
        first, second = left.get(key), right.get(key)
        row = dict(zip(("publisher", "subscriber", "stream", "epoch"), key))
        for side, pair in (("baseline", first), ("candidate", second)):
            if pair:
                row[side] = {name: pair.get(name) for name in ("id", "tap_delivery", "reason", "application")}
        if first is None or second is None:
            row["reason"] = "Пара есть только в одном прогоне"
        elif not same_project or not same_method or any(first[tap] != second[tap]
                                                         for tap in ("source_tap", "target_tap")):
            row["reason"] = "Различаются проекты, точки измерения или методика"
        elif first.get("configuration_sha256") != second.get("configuration_sha256"):
            row["reason"] = "Версии содержат разные конфигурации"
        elif (a := supported(first)) is None or (b := supported(second)) is None:
            row["reason"] = "Недостаточно пригодных кадров для сравнения"
        else:
            def difference(section, field):
                old, new = a[section][field], b[section][field]
                return new - old if old is not None and new is not None else None

            row.update(baseline_frames=a["eligible"], candidate_frames=b["eligible"],
                       baseline_p50_us=a["delay"]["p50_us"], candidate_p50_us=b["delay"]["p50_us"],
                       delta_p50_us=difference("delay", "p50_us"), delta_p95_us=difference("delay", "p95_us"),
                       delta_jitter_p95_us=difference("jitter_abs", "p95_us"),
                       delta_delivery_pp=(b["delivery_ratio"] - a["delivery_ratio"]) * 100)
        rows.append(row)
    return rows


def read_manual_actions(path):
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.endswith("\n")]


def attachments(devices, configs, before, after):
    stable = {}
    for tap, container in before["containers"].items():
        if after["containers"].get(tap) == container:
            stable.setdefault(container, []).append(tap)
    attached = {}
    unmapped = []
    for node, device in devices.items():
        name = configs[node]["device"]["device_id"]
        if name in attached or name in unmapped:
            raise ValueError(f"Повторяющийся ID устройства: {name}.")
        taps = stable.get(device["container"], ())
        if len(taps) != 1:
            unmapped.append(name)
            continue
        mac = (device.get("mac") or "").lower()
        attached[name] = Attachment(node, name, "", taps[0], 0, mac if MAC.fullmatch(mac) else "",
                                    device["container"], configs[node]["experiment"]["experiment_id"])
    return attached, unmapped


def device_observations(frames, tap, mac, selection_ns):
    first, last = selection_ns
    for stream, interfaces in frames.items():
        direction = "tx" if mac and stream[0] == mac else "rx" if mac else "unknown"
        for identity, timestamps in interfaces.get(tap, {}).items():
            for timestamp in timestamps:
                if first <= timestamp < last:
                    yield direction, stream, identity, timestamp


def application_result(folder, pair, config, device, before, after, window, matched, cache):
    try:
        target = pair.target
        run = device["run"]
        key = target.node, run
        if key not in cache:
            provenance, events = parse_log(folder / device.get("archive_log", f"{target.node}.log"), config)
            if provenance["run"] != run:
                raise ValueError("Журнал относится к другому запуску устройства.")
            cache[key] = events
        start, end = window["start_ns"], window["end_ns"]
        wait = WAIT_MS * MS
        evidence_end = min(end + wait, window.get("epoch_end_ns", end + wait))
        low, high = alignment(before, after, target.tap, start, evidence_end)
        rx = [row for row in cache[key] if row["stream"] == pair.stream_id
              and row["event"] == "RX_FRAME_ACCEPTED"]
        if not rx:
            return {"status": "unavailable", "reason": "В журнале нет подтверждений приёма этого потока."}
        events = [row for row in rx if row["mono_ms"] * MS + low <= evidence_end
                  and (row["mono_ms"] + 1) * MS + high > start]
        if "epoch_start_ns" in window:
            events = [row for row in events if window["epoch_start_ns"] <= row["mono_ms"] * MS + low
                      and (row["mono_ms"] + 1) * MS + high <= evidence_end]
        return {"status": "available", "clock_alignment_width_ns": high - low,
                **join_events(matched, events, (low, high), wait)}
    except (KeyError, OSError, ValueError) as error:
        return {"status": "unavailable", "reason": str(error)}


def config_epochs(folder, start, end, configs, devices):
    transitions = read_manual_actions(folder / CONFIG_EPOCHS)
    if not transitions:
        return [(None, configs, devices)], []
    epochs, gaps = [], []
    initial = devices
    for index, change in enumerate(transitions, 1):
        first, last, updates = change["start_ns"], change["end_ns"], change["updates"]
        if not start <= first < last <= end or not updates or not updates.keys() <= initial.keys():
            raise ValueError("Границы или состав смены конфигурации не подтверждены.")
        epochs.append(({"version": index, "start_ns": start, "end_ns": first}, configs, devices))
        gap = {"start_ns": first, "end_ns": last, "devices": []}
        configs, devices = configs.copy(), devices.copy()
        for node, update in updates.items():
            target, config = update["target"], update["config"]
            run = target["run"]
            if (config["device"]["device_id"] != target["name"] or target["container"] != initial[node]["container"]
                    or target["name"] != initial[node]["name"]
                    or (run is None) == bool(config["publications"] or config["subscriptions"])
                    or (run is not None and not re.fullmatch(r"dev-[1-9][0-9]*-[0-9]+", run))):
                raise ValueError("Не подтверждена идентичность новой конфигурации устройства.")
            if run:
                devices[node] = dict(target, archive_log=f"{node}.{run}.log")
                configs[node] = config
            else:
                devices.pop(node, None)
                configs.pop(node, None)
            gap["devices"].append(target["name"])
        gaps.append(gap)
        start = last
    epochs.append(({"version": len(transitions) + 1, "start_ns": start, "end_ns": end}, configs, devices))
    return epochs, gaps


def pair_timing_logs(folder, pair, configs, devices, cache):
    logs = []
    for endpoint in (pair.source, pair.target):
        node = endpoint.node
        device = devices[node]
        path = folder / device.get("archive_log", f"{node}.log")
        if path not in cache:
            provenance, _ = parse_log(path, configs[node], include_timing=True)
            if provenance["run"] != device["run"]:
                raise ValueError("Журнал относится к другому запуску устройства.")
            cache[path] = provenance["timing_events"]
        logs.append([event for event in cache[path] if event["stream"] == pair.stream_id])
    return logs


def scheduled_timing(folder, pair, configs, devices, clock, frames, cache):
    try:
        if clock is None:
            raise ValueError("В архиве нет подтверждённой привязки шкал времени.")
        offsets = clock.relative_offsets(pair.source.tap, pair.target.tap)
        logs = pair_timing_logs(folder, pair, configs, devices, cache)
        records = correlate(*logs, frames, clock, *offsets, WAIT_MS * MS)
        if not records:
            raise ValueError("В интервале нет однозначно сопоставленных назначенных изменений.")
        return {"records": records}
    except (KeyError, OSError, ValueError) as error:
        return {"reason": str(error), "records": []}


def pair_tt6(folder, pair, configs, devices, clock, capture, selection, cache, plan):
    try:
        if not plan or plan["status"] != "complete":
            raise ValueError("Исполнение сценария не подтверждено полностью.")
        if clock is None or not capture["capture_counters_clean"]:
            raise ValueError("Нужен непрерывный захват без потерь с подтверждённой шкалой времени.")
        offsets = clock.relative_offsets(pair.source.tap, pair.target.tap)
        logs = pair_timing_logs(folder, pair, configs, devices, cache)
        logs[0] = [row for row in logs[0] if row["event"] != "TIMED_ACTION" or row.get("plan") == plan["id"]]
        expected = {str(step["step"]): (group["host_deadline_ns"] + step["apply_lateness_ns"][0],
                                        group["host_deadline_ns"] + step["apply_lateness_ns"][1])
                    for group in plan["groups"] for step in group["steps"]
                    if step["node"] == pair.source.node and step["stream"] == pair.stream_id
                    and step["status"] == "applied"}
        actions = [row for row in logs[0] if row["event"] == "TIMED_ACTION" and row["status"] == "applied"]
        actual = {row["step"]: (row["apply_before_ns"] - offsets[0], row["apply_after_ns"] - offsets[0])
                  for row in actions}
        if expected != actual or len(actions) != len(actual):
            raise ValueError("Применённые изменения не совпали с журналом сценария.")
        # Use only the interval guaranteed to lie inside the capture on the monotonic axis.
        observation = (clock.wall_to_mono(capture["start_ns"])[1], clock.wall_to_mono(capture["end_ns"])[0])
        limits = (clock.wall_to_mono(selection[0])[1], clock.wall_to_mono(selection[1])[0]) if selection else None
        return tt6_delivery(*logs, offsets, observation, limits)
    except (KeyError, OSError, ValueError) as error:
        return {"status": "unverified", "limit_ns": TT6_LIMIT_NS, "reason": str(error)}


def source_frame_cohorts(configs, identities, metadata, frames, limits):
    cohorts = {}
    for config in configs.values():
        publisher = config["device"]["device_id"]
        source = identities.get(publisher)
        if source is None:
            continue
        source_meta = metadata[source.tap]
        start, end = source_meta["start_ns"], source_meta["end_ns"]
        if start is None or end is None:
            continue
        complete = (start <= limits[0] < limits[1] <= end and source_meta["dropped"] == 0
                    and not source_meta["undecoded_goose"])
        for publication in config["publications"]:
            signature = stream_signature(publication)
            if source.mac:
                stream_key = (source.mac, *signature)
            else:
                options = [key for key, by_tap in frames.items() if key[1:] == signature and by_tap.get(source.tap)]
                if len(options) != 1:
                    continue
                stream_key = options[0]
            members = Counter((key, timestamp) for key, timestamps in frames.get(stream_key, {}).get(source.tap, {}).items()
                              for timestamp in timestamps if max(start, limits[0]) <= timestamp < min(end, limits[1]))
            cohorts[publisher, publication["stream_id"]] = members, complete
    return cohorts


def source_state_cohorts(plan, clock, configs, limits):
    """Use the timestamped publisher steps as the denominator even when a receiver log is missing."""
    if not plan or plan.get("status") != "complete" or clock is None or plan.get("boot_id") != clock.before["boot_id"]:
        return {}
    try:
        first, last = (clock.wall_to_mono(boundary) for boundary in limits)
    except ValueError:
        return {}
    publications = {(node, pub["stream_id"]): (config["device"]["device_id"], pub["stream_id"])
                    for node, config in configs.items() for pub in config["publications"]}
    members, uncertain = defaultdict(Counter), set()
    for group in plan["groups"]:
        for step in group["steps"]:
            key = step["node"], step["stream"]
            if key not in publications or step["status"] != "applied":
                continue
            before, after = (group["host_deadline_ns"] + late for late in step["apply_lateness_ns"])
            if after < first[0] or before >= last[1]:
                continue
            if first[1] <= before <= after < last[0]:
                members[key][str(step["step"])] += 1
            else:
                uncertain.add(key)
    return {publication: (members[key], key not in uncertain) for key, publication in publications.items()}


def pair_rows(pairs, metadata, frames, numbers, folder, configs, devices, before, after, selection, epoch,
              timing_clock=None, timing_plan=None, horizon_ms=None):
    candidates = {}
    for pair in pairs:
        if not pair.source.mac:
            keys = candidates.setdefault(pair.source.node, set())
            keys.update(key[0] for key, by_tap in frames.items()
                        if key[1:] == pair.frame_stream[1:] and by_tap.get(pair.source.tap))
    logs, timing_logs = {}, {}
    for pair in pairs:
        source, target = pair.source, pair.target
        window = observation_window(metadata[source.tap], metadata[target.tap], WAIT_MS)
        if epoch and window["window_available"]:
            first, last = epoch["start_ns"], epoch["end_ns"]
            # Keep earlier TX identities for ambiguity detection, and bound eligible TX and RX to this epoch.
            window.update(epoch_start_ns=first, epoch_end_ns=last,
                          start_ns=max(first, window["start_ns"]),
                          end_ns=min(last - 1, window["end_ns"]),
                          source_end_ns=min(last - 1, window["source_end_ns"]))
            window["window_available"] = window["start_ns"] < window["end_ns"]
        if window["window_available"]:
            capture_start, capture_end = window["start_ns"], window["end_ns"]
            start, end = selection or (capture_start, capture_end)
            effective_start = max(start, capture_start)
            # Nanosecond timestamps at capture_end - wait still have the full required follow-up.
            effective_end = min(end, capture_end - WAIT_MS * MS + 1)
            window.update(requested_tx_start_ns=start, requested_tx_end_ns=end,
                          effective_tx_start_ns=effective_start,
                          effective_tx_end_ns=max(effective_start, effective_end),
                          rx_observation_end_ns=capture_end,
                          partial_coverage=selection is not None and (effective_start != start or effective_end != end))
            if selection is not None:
                window.update(start_ns=effective_start, send_end_ns=end,
                              window_available=effective_start < min(end, capture_end))
        row = dict(pair.label(), window=window)
        if epoch:
            row.update(id=f"{row['id']}@{epoch['version']}", epoch=epoch["version"],
                       configuration_sha256=epoch["configuration_sha256"])
        yield row
        if timing_plan is not None and not epoch:
            capture = observation_window(metadata[source.tap], metadata[target.tap], 3)
            row["tt6"] = pair_tt6(folder, pair, configs, devices, timing_clock, capture, selection,
                                  timing_logs, timing_plan)
            row["_asdr_state"] = {str(record["step"]): record["status"] == "on_time"
                                  for record in row["tt6"].get("records", ())
                                  if record["status"] in {"on_time", "late", "not_observed"}}
        identities = candidates.get(source.node, set())
        if not source.mac and len(identities) != 1:
            row["reason"] = "В архиве нет однозначного MAC издателя."
            continue
        if not window["window_available"]:
            row["reason"] = "Нет полного общего окна наблюдения двух TAP."
            continue
        mac = source.mac or next(iter(identities))
        row.update(source_mac=mac, mac_source="snapshot" if source.mac else "capture")
        matched = []
        evidence = []
        stream_key = (mac, *pair.frame_stream[1:])
        by_tap = frames.get(stream_key, {})
        network = measure_stream(by_tap, source.tap, target.tap, window, WAIT_MS,
                                 matches=matched, evidence=evidence)
        network["delivered_by_ms"] = {
            str(limit): sum(rx is not None and 0 <= rx - tx <= limit * MS for _, tx, rx in evidence)
            if network["quality_ok"] and WAIT_MS >= limit else None for limit in (3, 10, 20, 100)
        }
        row["tap_delivery"] = network
        if network["quality_ok"]:
            row["_asdr_frame"] = {(key, tx): rx is not None and rx - tx <= WAIT_MS * MS for key, tx, rx in evidence}
        if horizon_ms is not None:
            fixed = measure_stream(by_tap, source.tap, target.tap, window, WAIT_MS, horizon_ms=horizon_ms)
            start = window["effective_tx_start_ns"]
            requested_end = window["requested_tx_end_ns"]
            horizon_ns = horizon_ms * MS
            end = max(start, min(requested_end, window["end_ns"] - horizon_ns + 1))
            partial = end == start or bool(fixed["excluded_at_edges"]) or (selection is not None and (
                start != window["requested_tx_start_ns"] or end != requested_end))
            fixed.update(horizon_ms=horizon_ms, effective_tx_start_ns=start, effective_tx_end_ns=end,
                         rx_observation_end_ns=min(window["end_ns"], requested_end + horizon_ns),
                         partial_coverage=partial)
            if end == start:
                fixed["reason"] = "Захват не покрывает выбранный горизонт ни для одной отметки TX в окне."
            elif not fixed["eligible"]:
                fixed["reason"] = "В окне нет однозначных отправок с подтверждённым полным горизонтом."
            row["tap_fixed_horizon"] = fixed
        if numbers is not None:
            row["frames"] = [dict(st_num=key[-2], sq_num=key[-1], tx_ns=tx, rx_ns=rx,
                                   tx_numbers=numbers.get((stream_key, source.tap, key, tx), []),
                                   rx_numbers=numbers.get((stream_key, target.tap, key, rx), []))
                             for key, tx, rx in evidence]
        if network["quality_ok"] and network["eligible"]:
            row["application"] = application_result(folder, pair, configs[target.node], devices[target.node],
                                                    before, after, window, matched, logs)
            if numbers is not None:
                row["scheduled_timing"] = scheduled_timing(folder, pair, configs, devices, timing_clock,
                                                           row["frames"], timing_logs)


def delivery(folder, run, *, input_hashes=None, selection_ns=None, offsets_ns=None,
             decoded_cache=None, include_frames=False, horizon_ms=None):
    if horizon_ms is not None and (type(horizon_ms) is not int or horizon_ms < WAIT_MS):
        raise ValueError(f"Горизонт наблюдения должен быть целым числом не менее {WAIT_MS} мс.")
    report = {"format": FORMAT, "tap_method": TAP_METHOD, "run": run, "network_wait_ms": WAIT_MS,
              "application_wait_ms": WAIT_MS, "status": "unavailable", "pairs": []}
    if horizon_ms is not None:
        report["network_horizon_ms"] = horizon_ms
    counters = optional_snapshot(folder / "tap-counters.json")
    group_rows = []
    asdr_inventory_complete = False
    timing_plan = None
    timing_path = folder / "timing.json"
    if timing_path.is_file():
        try:
            timing = read_json(timing_path)
            if not isinstance(timing, dict):
                raise ValueError("Требуется объект отчёта расписания.")
            timing_plan = timing
            report["tt6_method"] = TT6_METHOD
        except (OSError, ValueError) as error:
            report["timing_error"] = str(error)
    try:
        continuity = folder / "continuity.json"
        continuity_check = read_json(continuity) if continuity.is_file() else {}
        continuity_error = continuity_check.get("error")
        delay_check = folder / "delay-check.json"
        if delay_check.is_file():
            interventions = read_json(delay_check)
            report["delay_check"] = interventions
            if interventions.get("before") or interventions.get("after"):
                raise ValueError("Зафиксирована добавленная задержка на пути захвата.")
        clock = [json.loads(line) for line in (folder / "capture-clock.jsonl").read_text(encoding="utf-8").splitlines()
                 if line.lstrip().startswith("{")]
        if any(row.get("clock_step") or row.get("capture_gap")
               or (row["event"] == "capture_batch" and clock_discontinuity(row)) for row in clock):
            raise ValueError("В шкале времени захвата обнаружен разрыв. Метрики недостоверны.")
        if (not clock or clock[0].get("event") != "capture_started"
                or clock[-1].get("event") != "capture_finished"):
            raise ValueError("Захват прерван или не подтверждён как завершённый. Метрики недостоверны.")
        bounds = clock[-1]
        report["capture_window_ns"] = [bounds["start_ns"], bounds["end_ns"]]
        physical = bounds["start_ns"], bounds["end_ns"]
        active_end = physical[1]
        if (folder / TRAFFIC_PHASES).is_file():
            phases = optional_snapshot(folder / TRAFFIC_PHASES)
            report["traffic_phases"] = phases
            try:
                active_end = active_tx_end(folder, *physical, clock=clock)
                active_start = event_tx_start(folder, phases, clock) if "measure_start_mono_ns" in phases else physical[0]
                report["active_window_ns"] = [active_start, active_end]
                report["capture_tail_confirmed_ms"] = (
                    phases["drain_observed_end_mono_ns"] - phases["active_end_mono_ns"]) // MS
            except (OSError, ValueError) as error:
                report["active_window_error"] = str(error)
                if selection_ns is None and (offsets_ns is None or offsets_ns[1] is None):
                    raise
        if any(bounds.get("dropped", ())) and (continuity_error or not (folder / "clock-after.json").is_file()):
            drops = dict(zip(clock[0].get("taps", ()), bounds["dropped"]))
            report["capture_drops"] = drops
            raise ValueError("Зафиксированы потери сборщика захвата. Метрики недостоверны.")
        if continuity_error and not continuity_check.get("config_changed"):
            raise ValueError(continuity_error)
        if offsets_ns is not None:
            start, end = offsets_ns
            selection_ns = (bounds["start_ns"] + start,
                            active_end if end is None else bounds["start_ns"] + end)
        report["tx_selection_mode"] = ("explicit" if selection_ns is not None else
                                       "active" if "active_window_ns" in report else "capture")
        if selection_ns is None and "active_window_ns" in report:
            selection_ns = tuple(report["active_window_ns"])
        if selection_ns is not None:
            first, last = selection_ns
            if not bounds["start_ns"] <= first < last <= bounds["end_ns"]:
                raise ValueError("Интервал должен целиком находиться в границах захвата.")
            report["selection_ns"] = [first, last]
        devices = read_json(folder / "devices.json")
        before = read_json(folder / "clock-before.json")
        after = read_json(folder / "clock-after.json")
        configs = {node: read_json(folder / f"{node}.config.json") for node in devices}
        if before["boot_id"] != after["boot_id"] or clock[0].get("boot_id") != before["boot_id"]:
            raise ValueError("В шкале времени захвата обнаружен разрыв или смена загрузки ВМ.")
        timing_clock = None
        if include_frames or timing_plan is not None:
            try:
                timing_clock = ClockBatches(clock, before, after, monotonic_offset(clock[0]["timens_offsets"]))
            except (KeyError, ValueError):
                pass  # Earlier archives can still be used for TAP delivery and application confirmation.
        attached, unmapped = attachments(devices, configs, before, after)
        report["unmapped_devices"] = unmapped
        if not attached:
            raise ValueError("В захвате нет устройств с подтверждённой привязкой к TAP.")
        taps = sorted({item.tap for item in attached.values()})
        cache_key = (folder, include_frames)
        if decoded_cache is not None and cache_key in decoded_cache:
            digest, metadata, frames, numbers = decoded_cache[cache_key]
        else:
            numbers = {} if include_frames else None
            digest, metadata, frames = read_observations(folder / "capture.pcapng", taps, None,
                                                         include_hash=True, timeout=90, frame_numbers=numbers)
            if decoded_cache is not None:
                decoded_cache[cache_key] = digest, metadata, frames, numbers
        report.update(pcapng_sha256=digest, interfaces=metadata, tap_counters=tap_counter_result(
            counters, taps, staged="traffic_phases" in report))
        report["devices"] = []
        limits = selection_ns or (bounds["start_ns"], bounds["end_ns"])
        for name, item in sorted(attached.items()):
            totals = Counter(direction for direction, *_ in device_observations(frames, item.tap, item.mac, limits))
            report["devices"].append({"id": item.node, "name": name, "tap": item.tap, "mac": item.mac,
                                      "tx": totals["tx"], "rx": totals["rx"], "unknown": totals["unknown"],
                                      "dropped": metadata[item.tap]["dropped"],
                                      "undecoded": metadata[item.tap]["undecoded_goose"]})
        if continuity_error:
            raise ValueError(continuity_error)
        epochs, gaps = config_epochs(folder, bounds["start_ns"], bounds["end_ns"], configs, devices)
        asdr_inventory_complete = not any(gap["start_ns"] < limits[1] and limits[0] < gap["end_ns"] for gap in gaps)
        if gaps:
            report.update(epochs=[], config_transitions=gaps)
        for epoch, configuration, runtimes in epochs:
            identities = {name: item for name, item in attached.items() if item.node in runtimes}
            pairs = expected_pairs(identities, {name: configuration[item.node] for name, item in identities.items()})
            selected = selection_ns
            epoch_limits = limits
            if epoch:
                epoch_start, epoch_end = epoch["start_ns"], epoch["end_ns"]
                epoch["configuration_sha256"] = sha256(json.dumps(
                    configuration, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
                report["epochs"].append(dict(epoch, pairs=len(pairs)))
                selected = epoch_limits = max(limits[0], epoch_start), min(limits[1], epoch_end)
                if selected[0] >= selected[1]:
                    continue
                if selected == (epoch_start, epoch_end):
                    selected = None
            measurements = list(pair_rows(pairs, metadata, frames, numbers, folder, configuration, runtimes,
                                          before, after, selected, epoch, timing_clock=timing_clock,
                                          timing_plan=timing_plan, horizon_ms=horizon_ms))
            state_applicable = epoch is None and not (folder / MANUAL_JOURNAL).is_file()
            group_rows.extend(asdr_publications(
                configuration, measurements, source_frame_cohorts(configuration, identities, metadata, frames, epoch_limits),
                source_state_cohorts(timing_plan, timing_clock, configuration, epoch_limits) if state_applicable else {},
                frame_limit_ms=WAIT_MS, state_limit_ms=TT6_LIMIT_NS // MS, epoch=epoch["version"] if epoch else None,
                unmapped_devices=unmapped, inventory_complete=bool(configuration), state_applicable=state_applicable))
            for pair in measurements:
                pair.pop("_asdr_frame", None)
                pair.pop("_asdr_state", None)
            report["pairs"].extend(measurements)
        valid = sum(bool(row.get("tap_delivery") and row["tap_delivery"]["quality_ok"]
                         and row["tap_delivery"]["eligible"]) for row in report["pairs"])
        partial = any(row["window"].get("partial_coverage") or row.get("tap_delivery", {}).get("quality_notes")
                      for row in report["pairs"])
        report["status"] = ("available" if valid and valid == len(report["pairs"]) and not unmapped and not partial
                            else "partial" if valid else "unavailable")
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        report.update(status="unavailable", reason=str(error), pairs=[])
        group_rows.clear()
        asdr_inventory_complete = False
    report["asdr"] = summarize_asdr(group_rows, frame_limit_ms=WAIT_MS, state_limit_ms=TT6_LIMIT_NS // MS,
                                    inventory_complete=asdr_inventory_complete)
    report["link_utilization"] = link_utilization(folder, counters, report["pairs"])
    for row in report["pairs"]:
        row["egress"] = report["link_utilization"][row["target_tap"]]
    report["mandatory_checks"] = mandatory_checks(timing_plan, report)
    if input_hashes is not None:
        report["input_sha256"] = input_hashes
    return report


@contextmanager
def open_archive(archive):
    archive = Path(archive)
    if archive.name == COMPACT_MANIFEST and archive.is_file():
        archive = archive.parent

    def wanted(name):
        return name in INPUTS + TOPOLOGY_INPUTS + REVIEW_INPUTS + (MANUAL_JOURNAL, CONFIG_EPOCHS) or bool(re.fullmatch(
            r"[0-9a-f-]{36}(?:\.config\.json|(?:\.dev-[1-9][0-9]*-[0-9]+)?\.log)", name))

    # A full recording can contain an engineering run.json beside the ZIP manifest.
    if archive.is_dir() and not (archive / "manifest.json").is_file() and (archive / COMPACT_MANIFEST).is_file():
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            manifest, inputs, digest = read_compact_into(archive, folder, wanted)
            yield folder, manifest, inputs, digest
        return
    if archive.is_dir() and not (archive / "manifest.json").is_file() and (archive / "run.zip").is_file():
        archive = archive / "run.zip"
    with ExitStack() as stack:
        folder = Path(stack.enter_context(TemporaryDirectory()))
        if archive.is_dir():
            def open_member(name):
                path = archive / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"{name}: требуется обычный файл архива.")
                return path.open("rb")
        else:
            package = stack.enter_context(ZipFile(archive))
            open_member = package.open
        with open_member("manifest.json") as source:
            manifest_bytes = source.read()
        manifest = json.loads(manifest_bytes)
        if manifest["format"] != "goose-scenario-run/v1" or not re.fullmatch(r"[0-9a-f]{32}", manifest["id"]):
            raise ValueError("ZIP не соответствует формату прогона или его ID.")
        inputs = {}
        for entry in manifest["files"]:
            name = entry["file"]
            if not wanted(name):
                continue
            if name in inputs:
                raise ValueError(f"{name}: некорректная запись манифеста.")
            path = folder / name
            with open_member(name) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target)
            if path.stat().st_size != entry["bytes"]:
                raise ValueError(f"{name}: размер отличается от манифеста.")
            with path.open("rb") as data:
                digest = file_digest(data, "sha256").hexdigest()
            if digest != entry["sha256"]:
                raise ValueError(f"{name}: SHA-256 отличается от манифеста.")
            inputs[name] = digest
        yield folder, manifest, inputs, sha256(manifest_bytes).hexdigest()


def from_archive(archive, **options):
    with open_archive(archive) as (folder, manifest, inputs, manifest_digest):
        report = delivery(folder, manifest["id"], input_hashes=inputs, **options)
        report["project"] = manifest["project"]
        report["manifest_sha256"] = manifest_digest
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--t1-ms", help="Начало окна в миллисекундах от начала захвата (включительно).")
    parser.add_argument("--t2-ms", help="Конец окна TX от начала захвата (исключительно). По умолчанию конец активной фазы.")
    parser.add_argument("--horizon-ms", type=int, help=f"Дополнительный горизонт ожидания RX от каждого TX, не менее {WAIT_MS} мс.")
    args = parser.parse_args()
    if args.horizon_ms is not None and args.horizon_ms < WAIT_MS:
        parser.error(f"Горизонт наблюдения должен быть не менее {WAIT_MS} мс.")
    try:
        offsets = ((offset(args.t1_ms or "0"), offset(args.t2_ms) if args.t2_ms is not None else None)
                   if args.t1_ms is not None or args.t2_ms is not None else None)
    except ValueError as error:
        parser.error(str(error))
    write_json(args.output, from_archive(args.archive, offsets_ns=offsets, horizon_ms=args.horizon_ms))


if __name__ == "__main__":
    main()
