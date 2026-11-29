"""Calculate delivery from the capture and evidence saved by a scenario run."""

import argparse
from collections import Counter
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
from goose_receive import MS, join_events
from goose_timing import ClockBatches, TT6_LIMIT_NS, TT6_STREAM, correlate, tt6_delivery
from lab_delivery import Attachment, expected_pairs
from lab_devices import write_json
from lab_metrics import VM_RESOURCES
from reconcile_goose_capture import alignment, monotonic_offset, parse_log


FORMAT = "goose-scenario-delivery/v2"
TT6_METHOD = "goose-changed-state-tt6/v1"
WAIT_MS = 100
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
INPUTS = ("devices.json", "clock-before.json", "clock-after.json", "capture-clock.jsonl", "capture.pcapng",
          "delay-check.json", "continuity.json")
TOPOLOGY_INPUTS = ("topology.json", "ovs.json")
REVIEW_INPUTS = ("delivery.json", "timing.json", "qos-before.json", "qos-after.json", "switch-model-before.json",
                 "switch-model-after.json", "traffic.jsonl", VM_RESOURCES)
MANUAL_JOURNAL = "manual-actions.jsonl"
CONFIG_EPOCHS = "config-epochs.jsonl"


def read_json(path):
    return json.loads(path.read_bytes())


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
        expected = sum(step["node"] == pair.source.node and step["stream"] == TT6_STREAM
                       and step["status"] == "applied" for group in plan["groups"] for step in group["steps"])
        if expected != sum(row["event"] == "TIMED_ACTION" and row["status"] == "applied" for row in logs[0]):
            raise ValueError("Число применённых изменений не совпало с журналом сценария.")
        # Use only the interval guaranteed to lie inside the capture on the monotonic axis.
        observation = (clock.wall_to_mono(capture["start_ns"])[1], clock.wall_to_mono(capture["end_ns"])[0])
        limits = (clock.wall_to_mono(selection[0])[1], clock.wall_to_mono(selection[1])[0]) if selection else None
        return tt6_delivery(*logs, offsets, observation, limits)
    except (KeyError, OSError, ValueError) as error:
        return {"status": "unverified", "limit_ns": TT6_LIMIT_NS, "reason": str(error)}


def pair_rows(pairs, metadata, frames, numbers, folder, configs, devices, before, after, selection, epoch,
              timing_clock=None, timing_plan=None):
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
        if selection is not None and window["window_available"]:
            start, end = selection
            window["partial_coverage"] = start < window["start_ns"] or end > window["end_ns"] - WAIT_MS * MS
            window["start_ns"] = max(start, window["start_ns"])
            window["send_end_ns"] = end
            window["window_available"] = window["start_ns"] < min(end, window["end_ns"])
        row = dict(pair.label(), window=window)
        if epoch:
            row.update(id=f"{row['id']}@{epoch['version']}", epoch=epoch["version"],
                       configuration_sha256=epoch["configuration_sha256"])
        yield row
        if pair.stream_id == TT6_STREAM and timing_plan is not None and not epoch:
            capture = observation_window(metadata[source.tap], metadata[target.tap], 3)
            row["tt6"] = pair_tt6(folder, pair, configs, devices, timing_clock, capture, selection,
                                  timing_logs, timing_plan)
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
        evidence = [] if numbers is not None else None
        stream_key = (mac, *pair.frame_stream[1:])
        network = measure_stream(frames.get(stream_key, {}), source.tap, target.tap, window, WAIT_MS,
                                 matches=matched, evidence=evidence)
        row["tap_delivery"] = network
        if evidence is not None:
            row["frames"] = [dict(st_num=key[-2], sq_num=key[-1], tx_ns=tx, rx_ns=rx,
                                   tx_numbers=numbers.get((stream_key, source.tap, key, tx), []),
                                   rx_numbers=numbers.get((stream_key, target.tap, key, rx), []))
                             for key, tx, rx in evidence]
        if network["quality_ok"] and network["eligible"]:
            row["application"] = application_result(folder, pair, configs[target.node], devices[target.node],
                                                    before, after, window, matched, logs)
            if evidence is not None:
                row["scheduled_timing"] = scheduled_timing(folder, pair, configs, devices, timing_clock,
                                                           row["frames"], timing_logs)


def delivery(folder, run, *, input_hashes=None, selection_ns=None, offsets_ns=None,
             decoded_cache=None, include_frames=False):
    report = {"format": FORMAT, "run": run, "network_wait_ms": WAIT_MS,
              "application_wait_ms": WAIT_MS, "status": "unavailable", "pairs": []}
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
        if any(bounds.get("dropped", ())) and (continuity_error or not (folder / "clock-after.json").is_file()):
            drops = dict(zip(clock[0].get("taps", ()), bounds["dropped"]))
            report["capture_drops"] = drops
            raise ValueError("Зафиксированы потери сборщика захвата. Метрики недостоверны.")
        if continuity_error and not continuity_check.get("config_changed"):
            raise ValueError(continuity_error)
        if offsets_ns is not None:
            start, end = offsets_ns
            selection_ns = (bounds["start_ns"] + start,
                            bounds["end_ns"] if end is None else bounds["start_ns"] + end)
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
        timing_path = folder / "timing.json"
        timing_plan = read_json(timing_path) if timing_path.is_file() else None
        if timing_plan is not None:
            report["tt6_method"] = TT6_METHOD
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
        report.update(pcapng_sha256=digest, interfaces=metadata)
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
        if gaps:
            report.update(epochs=[], config_transitions=gaps)
        for epoch, configuration, runtimes in epochs:
            identities = {name: item for name, item in attached.items() if item.node in runtimes}
            pairs = expected_pairs(identities, {name: configuration[item.node] for name, item in identities.items()})
            selected = selection_ns
            if epoch:
                epoch_start, epoch_end = epoch["start_ns"], epoch["end_ns"]
                epoch["configuration_sha256"] = sha256(json.dumps(
                    configuration, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
                report["epochs"].append(dict(epoch, pairs=len(pairs)))
                selected = max(limits[0], epoch_start), min(limits[1], epoch_end)
                if selected[0] >= selected[1]:
                    continue
                if selected == (epoch_start, epoch_end):
                    selected = None
            report["pairs"].extend(pair_rows(pairs, metadata, frames, numbers, folder, configuration, runtimes,
                                             before, after, selected, epoch, timing_clock=timing_clock,
                                             timing_plan=timing_plan))
        valid = sum(bool(row.get("tap_delivery") and row["tap_delivery"]["quality_ok"]
                         and row["tap_delivery"]["eligible"]) for row in report["pairs"])
        report["status"] = ("available" if valid and valid == len(report["pairs"]) and not unmapped
                            else "partial" if valid else "unavailable")
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        report.update(status="unavailable", reason=str(error), pairs=[])
    if input_hashes is not None:
        report["input_sha256"] = input_hashes
    return report


@contextmanager
def open_archive(archive):
    archive = Path(archive)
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
            if name not in INPUTS + TOPOLOGY_INPUTS + REVIEW_INPUTS + (MANUAL_JOURNAL, CONFIG_EPOCHS) and not re.fullmatch(
                    r"[0-9a-f-]{36}(?:\.config\.json|(?:\.dev-[1-9][0-9]*-[0-9]+)?\.log)", name):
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
    args = parser.parse_args()
    write_json(args.output, from_archive(args.archive))


if __name__ == "__main__":
    main()
