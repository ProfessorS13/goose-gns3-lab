"""Reconcile a completed multi-TAP GOOSE capture with subscriber logs from the same VM."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import time

from analyze_goose_capture import measure_stream, observation_window, read_observations
from goose_receive import EVENTS, MS, join_events, receive_event
from goose_timing import timing_event
from lab_delivery import stream_signature


def monotonic_offset(lines):
    for line in lines:
        fields = line.split()
        if len(fields) == 3 and fields[0] == "monotonic":
            seconds, nanos = map(int, fields[1:])
            if 0 <= nanos < 1_000_000_000:
                return seconds * 1_000_000_000 + nanos
    raise ValueError("Не удалось прочитать сдвиг CLOCK_MONOTONIC из timens_offsets.")


def clock_snapshot(containers):
    if any(not re.fullmatch(r"[0-9a-fA-F]{12,64}", cid) for cid in containers.values()):
        raise ValueError("Ожидается Docker ID контейнера подписчика.")
    taps = {}
    for tap, cid in containers.items():
        lines = subprocess.check_output(
            ["docker", "exec", cid, "sh", "-c",
             "cat /proc/sys/kernel/random/boot_id; readlink /proc/self/ns/time; cat /proc/self/timens_offsets"],
            text=True, timeout=6).splitlines()
        if len(lines) < 3:
            raise ValueError(f"{tap}: неполные сведения о часах подписчика.")
        taps[tap] = {"boot_id": lines[0], "time_namespace": lines[1],
                     "monotonic_offset_ns": monotonic_offset(lines[2:])}
    namespace = str(Path("/proc/self/ns/time").readlink())
    local_offset = monotonic_offset(Path("/proc/self/timens_offsets").read_text().splitlines())
    before = time.monotonic_ns()
    wall = time.time_ns()
    after = time.monotonic_ns()
    return {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "time_namespace": namespace, "monotonic_offset_ns": local_offset,
            "tap_time_namespaces": {tap: row["time_namespace"] for tap, row in taps.items()},
            "tap_clocks": taps, "containers": containers,
            "wall_ns": wall, "mono_before_ns": before, "mono_after_ns": after}


def alignment(first, last, tap, start, end):
    if first["boot_id"] != last["boot_id"]:
        raise ValueError("ВМ перезапускалась между синхронизациями.")
    offsets = []
    namespace_offsets = []
    for clock in (first, last):
        if not 0 <= clock["mono_after_ns"] - clock["mono_before_ns"] <= MS:
            raise ValueError("Снимок часов недостаточно точен.")
        target = clock.get("tap_clocks", {}).get(tap)
        if target:
            if target["boot_id"] != clock["boot_id"]:
                raise ValueError(f"{tap}: подписчик и TAP находятся на разных загрузках Linux.")
            relative_offset = target["monotonic_offset_ns"] - clock["monotonic_offset_ns"]
        elif clock["time_namespace"] == clock["tap_time_namespaces"].get(tap):
            relative_offset = 0
        else:
            raise ValueError(f"{tap}: нужны измеренные сдвиги монотонных часов подписчика.")
        namespace_offsets.append(relative_offset)
        offsets.extend(clock["wall_ns"] - clock[key] - relative_offset
                       for key in ("mono_before_ns", "mono_after_ns"))
    if namespace_offsets[0] != namespace_offsets[1]:
        raise ValueError(f"{tap}: сдвиг монотонных часов подписчика изменился во время захвата.")
    if first["time_namespace"] != last["time_namespace"] or first["wall_ns"] > start or last["wall_ns"] < end:
        raise ValueError("Снимки часов должны охватывать всё анализируемое окно.")
    low, high = min(offsets), max(offsets)
    if high - low > MS:
        raise ValueError("Смещение часов изменилось более чем на 1 мс.")
    return low, high


def parse_log(path, config, *, include_timing=False):
    data = path.read_bytes()
    events = []
    identity = None
    timing = []
    for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.startswith("event="):
            continue
        head, delimiter, detail = line.partition(" detail=")
        fields = dict(item.split("=", 1) for item in head.split())
        key = fields["experiment"], fields["device"], fields["run"]
        if (not delimiter or key[:2] != (config["experiment"]["experiment_id"], config["device"]["device_id"])
                or (identity is not None and key != identity)):
            raise ValueError(f"{path.name}: ожидается файл одного запуска указанного подписчика.")
        identity = key
        if include_timing and (record := timing_event(fields, detail, number, path.name)):
            record["text"] = line
            timing.append(record)
        if fields["event"] not in EVENTS:
            continue
        events.append(receive_event(fields))
    if identity is None or not data.endswith(b"\n"):
        raise ValueError(f"{path.name}: пустой или незавершённый файл журнала.")
    provenance = {"name": path.name, "sha256": sha256(data).hexdigest(), "run": identity[2]}
    if include_timing:
        provenance["timing_events"] = timing
    return provenance, events




def reconcile(args):
    subscribers = sorted(args.subscriber_config)
    if set(subscribers) != set(args.logs) or args.publisher_tap in subscribers:
        raise ValueError("Нужны конфигурация и журналы для каждого TAP подписчика.")
    first, last = [json.loads(path.read_bytes()) for path in args.clocks]
    digest, metadata, groups = read_observations(args.capture, [args.publisher_tap, *subscribers],
                                                {args.source_mac}, include_hash=True)
    report = {"format": "goose-subscription-reconciliation/v1", "pcapng_sha256": digest,
              "publisher_tap": args.publisher_tap, "source_mac": args.source_mac,
              "network_wait_ms": args.wait_ms, "application_wait_ms": args.application_wait_ms,
              "clock_snapshots": [first, last], "capture_interfaces": metadata, "pairs": []}
    for tap in subscribers:
        config_path = args.subscriber_config[tap]
        config_bytes = config_path.read_bytes()
        config = json.loads(config_bytes)
        runs = []
        events = []
        for path in args.logs[tap]:
            provenance, records = parse_log(path, config)
            if any(run["run"] == provenance["run"] for run in runs):
                raise ValueError(f"{tap}: повторяющийся журнал запуска {provenance['run']}.")
            runs.append(provenance)
            events.extend(records)
        window = observation_window(metadata[args.publisher_tap], metadata[tap], args.wait_ms)
        requested = getattr(args, "window_ns", None)
        if requested:
            start, end = requested
            if (not window["window_available"] or start < window["start_ns"] or end > window["end_ns"]
                    or end - start < args.wait_ms * MS):
                raise ValueError(f"{tap}: запрошенное окно должно находиться внутри общего захвата.")
            window.update(start_ns=start, end_ns=end)
        pair = {"subscriber": config["device"]["device_id"], "tap": tap, "window": window,
                "config_sha256": sha256(config_bytes).hexdigest(), "logs": runs, "streams": []}
        report["pairs"].append(pair)
        if not window["window_available"]:
            continue
        start, end = window["start_ns"], window["end_ns"]
        app_wait = args.application_wait_ms * MS
        low, high = alignment(first, last, tap, start, end + app_wait)
        pair["wall_minus_mono_ns"] = [low, high]
        for subscription in config["subscriptions"]:
            if subscription["publisher"] != args.publisher:
                continue
            wire = (args.source_mac, *stream_signature(subscription))
            frames = groups.get(wire, {})
            name = subscription["stream_id"]
            candidates = [row for row in events if row["stream"] == name
                          and row["mono_ms"] * MS + low <= end + app_wait
                          and (row["mono_ms"] + 1) * MS + high > start]
            matches = []
            network = measure_stream(frames, args.publisher_tap, tap, window, args.wait_ms, matches=matches)
            observed = [row for row in candidates if row["event"] == "RX_FRAME_ACCEPTED"]
            support = any(row["event"] == "RX_FRAME_ACCEPTED" and row["stream"] == name for row in events)
            application = {"status": "available" if network["quality_ok"] and support else
                           "invalid_capture" if not network["quality_ok"] else "no_acceptance_evidence"}
            if application["status"] == "available":
                application.update(join_events(matches, observed, (low, high), app_wait))
            transitions = [row for row in candidates if row["event"] != "RX_FRAME_ACCEPTED"
                           and row["mono_ms"] * MS + high < end and row["mono_ms"] * MS + low >= start]
            pair["streams"].append({"stream": name, "publisher": subscription["publisher"],
                                    "tap_delivery": network, "application": application, "transitions": transitions})
    return report


def assignments(values):
    pairs = [value.split("=", 1) for value in values]
    if any(len(pair) != 2 or not all(pair) for pair in pairs):
        raise ValueError("Ожидается аргумент TAP=значение.")
    return pairs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    clock = sub.add_parser("clock", help="снять опорные часы хоста GNS3")
    clock.add_argument("--container", action="append", required=True, metavar="TAP=ID")
    report = sub.add_parser("report", help="сверить PCAPNG и файлы запусков")
    report.add_argument("capture", type=Path)
    report.add_argument("--clock", dest="clocks", type=Path, nargs=2, required=True)
    report.add_argument("--publisher-tap", required=True)
    report.add_argument("--publisher", required=True, help="ID издателя из конфигурации")
    report.add_argument("--source-mac", required=True)
    report.add_argument("--subscriber-config", required=True, action="append", metavar="TAP=JSON")
    report.add_argument("--subscriber-log", required=True, action="append", metavar="TAP=LOG")
    report.add_argument("--wait-ms", type=int, default=100)
    report.add_argument("--application-wait-ms", type=int, default=100)
    report.add_argument("--window-ns", nargs=2, type=int, metavar=("START", "END"),
                        help="сверить точное окно онлайн-отчёта в наносекундах Unix")
    args = parser.parse_args()
    try:
        if args.command == "clock":
            result = clock_snapshot(dict(assignments(args.container)))
        else:
            args.source_mac = args.source_mac.lower()
            if min(args.wait_ms, args.application_wait_ms) <= 0 or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", args.source_mac):
                raise ValueError("Нужны корректный MAC и положительные таймауты.")
            configs = assignments(args.subscriber_config)
            args.subscriber_config = {tap: Path(path) for tap, path in configs}
            if len(args.subscriber_config) != len(configs):
                raise ValueError("Допускается один снимок конфигурации подписчика на TAP.")
            args.logs = defaultdict(list)
            for tap, path in assignments(args.subscriber_log):
                args.logs[tap].append(Path(path))
            result = reconcile(args)
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
