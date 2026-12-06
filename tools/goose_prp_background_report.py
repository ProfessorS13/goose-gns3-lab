"""Verify a controlled PRP background stream at the configured capture points."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile

from goose_redundancy_analysis import MANIFEST, capture_epoch_ns, capture_metadata, integer, timestamp_ns


FORMAT = "goose-prp-load/v1"
LANES = ("a", "b")
MODES = {"none": [], "a": ["a"], "ab": ["a", "b"]}
MULTICAST = dict(zip(LANES, ("03:77:50:52:50:01", "03:77:50:52:50:02")))
ETHERTYPE = 0x88B5
FIELDS = ("frame.interface_id", "frame.time_epoch", "frame.len", "eth.dst", "eth.type",
          "vlan.etype", "vlan.id", "vlan.priority")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def windows(manifest):
    phases = {}
    for phase in manifest["phases"]:
        start = timestamp_ns(phase["start_ns"])
        end = timestamp_ns(phase["end_ns"])
        identity = phase["id"]
        if start is None or end is None or start >= end or identity in phases:
            raise ValueError("В манифесте повреждены границы фаз фоновой нагрузки.")
        if phases and start < next(reversed(phases.values()))[1]:
            raise ValueError("Фазы фоновой нагрузки перекрываются.")
        phases[identity] = (start, end)
    if not phases:
        raise ValueError("В манифесте нет фаз для расчёта нагрузки.")
    start = next(iter(phases.values()))[0]
    end = timestamp_ns(manifest["measurement_end_ns"])
    last = next(reversed(phases))
    last_start, last_end = phases[last]
    # Phases use a sampled monotonic-to-UTC offset, while active stop has a direct UTC sample.
    if end is None or end <= last_start or last_end - end > 1_000_000:
        raise ValueError("Конец измерения предшествует последней фазе.")
    phases[last] = last_start, min(last_end, end)
    return (start, end), phases


def background_points(manifest, statistics, metadata):
    by_lane, used_ids = {}, {integer(point["interface_id"]) for field in ("points", "host_points")
                             for point in manifest.get(field, ())}
    stats_by_id = {}
    for row in statistics:
        index = integer(row["interface_id"])
        if index in stats_by_id:
            raise ValueError(f"Повторная статистика точки захвата {index}.")
        stats_by_id[index] = row
    capture_start = timestamp_ns(manifest.get("capture_start_ns"))
    capture_stop = timestamp_ns(manifest.get("capture_stop_ns"))
    for point in manifest.get("background_points", ()):
        role = point["role"]
        lane = role.removeprefix("background_")
        index = integer(point["interface_id"])
        if (lane not in LANES or role != f"background_{lane}" or lane in by_lane or index in used_ids
                or not 0 <= index < len(metadata) or point["node"] not in manifest["subscribers"]
                or point["direction"] not in ("in", "out")):
            raise ValueError(f"Некорректная точка захвата фона {point!r}.")
        used_ids.add(index)
        stats = stats_by_id.get(index, {})
        complete = (stats.get("interface") == point["interface"] and stats.get("role") == role
                    and stats.get("exit_code") == 0 and stats.get("dropped_by_kernel") == 0
                    and stats.get("dropped_by_interface", 0) == 0 and metadata[index].get("dropped") in (None, 0)
                    and point.get("capture_complete", True) is True
                    and manifest.get("background_capture_complete", True) is True)
        by_lane[lane] = dict(point, interface_id=index, capture_complete=complete,
                             capture_start_ns=timestamp_ns(point.get("capture_start_ns", capture_start)),
                             capture_stop_ns=timestamp_ns(point.get("capture_stop_ns", capture_stop)),
                             captured=stats.get("captured"),
                             dropped_by_kernel=stats.get("dropped_by_kernel"),
                             dropped_by_interface=stats.get("dropped_by_interface"))
    return by_lane


def observations(capture, points, tshark):
    by_id = {point["interface_id"]: lane for lane, point in points.items()}
    ids = ",".join(map(str, sorted(by_id)))
    found, skipped = defaultdict(list), Counter()
    if not ids:
        return found, skipped
    command = [str(tshark), "-n", "-r", "-", "-Y", f"frame.interface_id in {{{ids}}}", "-T", "fields"]
    for field in FIELDS:
        command.extend(("-e", field))
    with capture.open("rb") as source, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE, stderr=errors, encoding="utf-8") as process:
            for line in process.stdout:
                index, when, length, dst, outer, inner, vlan, pcp = line.rstrip("\r\n").split("\t")
                lane = by_id[integer(index)]
                try:
                    ethertype = integer(inner or outer)
                    frame_bytes = integer(length)
                    stamp = capture_epoch_ns(when)
                    if dst.lower() != MULTICAST[lane] or ethertype != ETHERTYPE or frame_bytes < 14 or stamp <= 0:
                        raise ValueError("Unexpected frame at the background point.")
                except (ValueError, ArithmeticError):
                    skipped[lane] += 1
                else:
                    found[lane].append((stamp, frame_bytes, vlan, pcp))
            if process.wait():
                errors.seek(0)
                detail = errors.read().decode("utf-8", "replace").strip()
                raise ValueError(f"TShark не прочитал фоновые кадры {capture.name}. {detail}")
    return found, skipped


def measure(samples, bounds, point, bad_rows):
    start, end = bounds
    sample = [row for row in samples if start <= row[0] < end]
    lengths = Counter(row[1] for row in sample)
    tags = Counter((row[2], row[3]) for row in sample)
    count = len(sample)
    size = sum(length * quantity for length, quantity in lengths.items())
    elapsed = end - start
    complete = bool(point and point["capture_complete"] and not bad_rows
                    and point["capture_start_ns"] is not None and point["capture_stop_ns"] is not None
                    and point["capture_start_ns"] <= start < end <= point["capture_stop_ns"])
    return dict(start_ns=start, end_ns=end, duration_ns=elapsed, complete=complete,
                frames=count if complete else None, bytes=size if complete else None,
                mbps=size * 8_000 / elapsed if complete else None,
                observed_frames=count if point else None, observed_bytes=size if point else None,
                frame_sizes=dict(sorted(lengths.items())),
                vlan_tags=[dict(vid=vid or None, pcp=pcp or None, frames=n) for (vid, pcp), n in sorted(tags.items())])


def analyze(folder, tshark):
    manifest_path = folder / MANIFEST
    payload = manifest_path.read_bytes()
    manifest = json.loads(payload)
    background = load(folder / "background.json")
    mode = background.get("mode")
    if (manifest.get("mode") != "prp" or background.get("format") != FORMAT or mode not in MODES
            or background.get("loaded_lanes") != MODES[mode] or set(background.get("lanes", {})) != set(LANES)):
        raise ValueError("Нужен манифест PRP и корректный профиль фоновой нагрузки.")
    if type(background.get("frame_bytes")) is not int or not 64 <= background["frame_bytes"] <= 9216:
        raise ValueError("Некорректный заданный размер фонового кадра.")
    target_rate = background.get("offered_mbps_per_lane")
    if type(target_rate) not in (int, float) or not 0 <= target_rate < 1000 or (mode != "none" and target_rate == 0):
        raise ValueError("Некорректная заданная скорость фоновой нагрузки.")
    capture = (folder / manifest["capture"]).resolve(strict=True)
    if not capture.is_relative_to(folder) or not capture.is_file():
        raise ValueError("Ожидается PCAPNG из папки этого прогона.")
    active, phases = windows(manifest)
    with capture.open("rb") as source:
        metadata = capture_metadata(source, capture.stat().st_size)
    points = background_points(manifest, load(folder / "capture-stats.json"), metadata)
    frames, invalid = observations(capture, points, tshark)
    for lane in LANES:
        point, bad = points.get(lane), invalid[lane]
        if point:
            point["packet_count_matches"] = point["captured"] == len(frames[lane]) + bad
            point["capture_complete"] = point["capture_complete"] and point["packet_count_matches"]
        measured = measure(frames[lane], active, point, bad)
        measured["phases"] = {name: measure(frames[lane], bounds, point, bad) for name, bounds in phases.items()}
        expected = lane in MODES[mode]
        for interval in (measured, *measured["phases"].values()):
            interval["expected_traffic_present"] = ((interval["frames"] > 0) == expected
                                                    if interval["complete"] else None)
        background["lanes"][lane].update(capture_point=point, rejected_capture_rows=bad, measured=measured)
    proof = [interval["expected_traffic_present"] for item in background["lanes"].values()
             for interval in (item["measured"], *item["measured"]["phases"].values())]
    return dict(background, manifest_sha256=sha256(payload).hexdigest(),
                status="unexpected" if False in proof else "confirmed" if all(proof) else "unverified",
                rate_units="decimal Mbit/s, L2 captured frame.len bytes, without preamble or interpacket gap",
                ethertype=f"0x{ETHERTYPE:04x}", destination_mac=MULTICAST)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--tshark", default="tshark")
    parser.add_argument("--output", required=True, type=Path)
    options = parser.parse_args()
    try:
        report = analyze(options.folder.resolve(strict=True), options.tshark)
        options.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP background report: {error}\n")


if __name__ == "__main__":
    main()
