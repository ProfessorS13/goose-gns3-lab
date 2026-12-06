"""Measure GOOSE delivery through each active PRP LAN between host TAPs."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile

from goose_redundancy_analysis import (LAN_IDS, MANIFEST, MS_NS, capture_epoch_ns, integer,
                                       manifest_input, timestamp_ns)
from mandatory_checks import TAP_LIMIT_MS


FORMAT = "goose-prp-host-tap-delivery/v1"
HORIZON_MS = 5000
FIELDS = ("frame.interface_id", "frame.number", "frame.time_epoch", "goose.appid", "goose.gocbRef",
          "goose.datSet", "goose.confRev", "goose.stNum", "goose.sqNum", "prp.trailer.prp_sequence_nr",
          "prp.trailer.prp_lan", "_ws.malformed")
OUTCOMES = ("on_time", "late", "lost", "unknown", "omitted")


def host_points(folder, manifest):
    capture = (folder / manifest["capture"]).resolve(strict=True)
    if not capture.is_relative_to(folder) or not capture.is_file():
        raise ValueError("Ожидается файл PCAPNG из папки прогона.")
    start = timestamp_ns(manifest.get("capture_start_ns"))
    stop = timestamp_ns(manifest.get("capture_stop_ns"))
    nodes = {manifest["publisher"], *manifest["subscribers"]}
    expected = {(node, lane) for node in nodes for lane in LAN_IDS}
    used_ids = {integer(point["interface_id"]) for point in manifest["points"]}
    by_id, by_pair = {}, {}
    for point in manifest["host_points"]:
        lane = point["role"].removeprefix("host_")
        pair = (point["node"], lane)
        index = integer(point["interface_id"])
        if (pair not in expected or pair in by_pair or point["role"] != "host_" + lane or
                point["direction"] != "inout" or index < 0 or index in used_ids or not point["interface"]):
            raise ValueError(f"Некорректная точка захвата TAP {point!r}.")
        used_ids.add(index)
        point_start = timestamp_ns(point.get("capture_start_ns", start))
        point_stop = timestamp_ns(point.get("capture_stop_ns", stop))
        if point_start is not None and point_stop is not None and point_start >= point_stop:
            raise ValueError(f"Некорректные границы захвата TAP {point['interface']}.")
        by_id[index] = pair
        by_pair[pair] = dict(interface=point["interface"], interface_id=index, start_ns=point_start,
                             stop_ns=point_stop, complete=manifest.get("host_capture_complete") is True
                             and point.get("capture_complete", True) is True)
    if by_pair.keys() != expected:
        raise ValueError("Ожидаются два хостовых TAP для КЦ и для каждого УСО.")
    return capture, by_id, by_pair


def captured_frames(capture, ids, spec, tshark):
    interfaces = ",".join(str(index) for index in sorted(ids))
    display = f"frame.interface_id in {{{interfaces}}} && (goose || eth.type == 0x88b8 || vlan.etype == 0x88b8)"
    command = [str(tshark), "-n", "-r", "-", "-Y", display, "-T", "fields"]
    for field in FIELDS:
        command.extend(("-e", field))
    hits, issues = defaultdict(list), Counter()
    with capture.open("rb") as source, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE, stderr=errors, encoding="utf-8") as process:
            for line in process.stdout:
                index, number, epoch, appid, gocb, dataset, rev, st, sq, sequence, lane, malformed = line.rstrip("\r\n").split("\t")
                point = ids[integer(index)]
                if ((appid and integer(appid) != spec[0]) or (gocb and gocb != spec[1]) or
                        (dataset and dataset != spec[2]) or (rev and integer(rev) != spec[3])):
                    continue
                try:
                    if (malformed or not all((appid, gocb, dataset, rev)) or
                            integer(lane) != LAN_IDS[point[1]]):
                        raise ValueError("Malformed GOOSE/PRP or wrong LAN ID")
                    key = integer(st), integer(sq), integer(sequence)
                    hits[point, key].append((capture_epoch_ns(epoch), integer(number)))
                except ValueError:
                    issues[point] += 1
            if process.wait():
                errors.seek(0)
                raise ValueError(f"TShark не смог разобрать {capture.name}. {errors.read().decode('utf-8', 'replace').strip()}")
    return hits, issues


def covers(point, start, end):
    return (point["complete"] and not point["decode_issues"] and point["start_ns"] is not None
            and point["stop_ns"] is not None and point["start_ns"] <= start <= end <= point["stop_ns"])


def source_at_tap(frame, lane, publisher, points, hits):
    device_tx = frame["publisher_lanes"][lane].get("tx")
    sequence = device_tx.get("wire_sequence", device_tx.get("prp_sequence")) if device_tx else None
    if sequence is None or frame.get("ambiguous_tx") or device_tx["copies"] != 1:
        return None, None, "ambiguous_or_missing_slave_tx"
    key = frame["st_num"], frame["sq_num"], sequence
    candidates = hits.get(((publisher, lane), key), ())
    if len(candidates) != 1:
        return key, None, "multiple_source_tap" if candidates else "missing_source_tap"
    tx, index = candidates[0]
    logical_tx = frame["tx_ns"]
    if tx < logical_tx or tx > logical_tx + HORIZON_MS * MS_NS:
        return key, None, "source_tap_outside_tx_window"
    if not covers(points[publisher, lane], logical_tx, tx):
        return key, None, "incomplete_source_tap"
    return key, dict(at_ns=tx, frame_number=index), None


def receiver_at_tap(node, lane, key, tx, point, hits):
    if tx is None:
        return {"status": "unknown", "reason": "unconfirmed_source_tap"}
    start = tx["at_ns"]
    end = start + HORIZON_MS * MS_NS
    candidates = hits.get(((node, lane), key), ())
    if len(candidates) > 1:
        return {"status": "unknown", "reason": "multiple_subscriber_tap", "frame_numbers": [item[1] for item in candidates]}
    if candidates and candidates[0][0] < start:
        return {"status": "unknown", "reason": "subscriber_before_source_tap", "frame_numbers": [candidates[0][1]]}
    if candidates and candidates[0][0] <= end:
        at, number = candidates[0]
        delay = at - start
        status = "on_time" if delay <= TAP_LIMIT_MS * MS_NS else "late"
        if not covers(point, start, at):
            return {"status": "unknown", "reason": "incomplete_subscriber_tap", "frame_numbers": [number]}
        return dict(status=status, at_ns=at, frame_number=number, delay_ns=delay)
    if covers(point, start, end):
        return dict(status="lost", after_horizon_frame_number=candidates[0][1] if candidates else None)
    return {"status": "unknown", "reason": "horizon_not_covered"}


def summarize(counts, cohort_complete):
    eligible = sum(counts[outcome] for outcome in OUTCOMES if outcome != "omitted")
    status = ("failed" if counts["late"] or counts["lost"] else
              "not_applicable" if counts["omitted"] and not eligible else
              "passed" if cohort_complete and eligible and not counts["unknown"] else "unverified")
    return dict(status=status, cohort_complete=cohort_complete, eligible=eligible,
                **{outcome: counts[outcome] for outcome in OUTCOMES})


def analyze(folder, tshark, *, network=None):
    path = folder / MANIFEST
    source = path.read_bytes()
    manifest = json.loads(source)
    if network is None:
        network = json.loads((folder / "network.json").read_text(encoding="utf-8"))
    digest = sha256(source).hexdigest()
    if (manifest["mode"] != "prp" or network["manifest_sha256"] != digest or
            network["mode"] != "prp" or network["publisher"] != manifest["publisher"] or
            network["subscribers"] != manifest["subscribers"]):
        raise ValueError("Для физической доставки нужен PRP и network.json того же прогона.")
    _, phases, stream, _, _ = manifest_input(path, manifest)
    capture, by_id, points = host_points(folder, manifest)
    hits, issues = captured_frames(capture, by_id, stream, tshark)
    for pair, point in points.items():
        point["decode_issues"] = issues[pair]
    phase_by_id = {phase["id"]: phase for phase in phases}
    publisher, subscribers = manifest["publisher"], manifest["subscribers"]
    cohort_complete = (network["network_asdr"]["cohort_complete"] is True and manifest.get("host_capture_complete") is True
                       and all(point["complete"] and not point["decode_issues"] for point in points.values()))
    counts, phase_counts, frame_results = Counter(), defaultdict(Counter), []
    pair_counts = {(lane, node): Counter() for lane in LAN_IDS for node in subscribers}
    for frame in network["frames"]:
        phase = phase_by_id[frame["phase_id"]]
        if not phase["start_ns"] <= frame["tx_ns"] < phase["end_ns"]:
            raise ValueError("Кадр источника находится вне указанной фазы.")
        lanes = {}
        for lane in LAN_IDS:
            active = phase[lane + "_up"]
            key, tx, reason = source_at_tap(frame, lane, publisher, points, hits) if active else (None, None, None)
            members = {node: receiver_at_tap(node, lane, key, tx, points[node, lane], hits) if active
                       else {"status": "omitted"} for node in subscribers}
            lanes[lane] = dict(active=active, source=tx, prp_sequence=key[2] if key else None,
                               source_note=reason, subscribers=members)
            for node, result in members.items():
                status = result["status"]
                counts[status] += 1
                pair_counts[lane, node][status] += 1
                phase_counts[phase["id"], lane, node][status] += 1
        frame_results.append({**{key: frame[key] for key in ("phase_id", "tx_frame_number", "tx_ns", "st_num", "sq_num")},
                              "lanes": lanes})
    summary = summarize(counts, cohort_complete)
    return dict(format=FORMAT, status=summary["status"], manifest_sha256=digest, limit_ms=TAP_LIMIT_MS, horizon_ms=HORIZON_MS,
                summary=summary, pairs=[dict(lane=lane, node=node, **summarize(items, cohort_complete))
                                        for (lane, node), items in pair_counts.items()],
                phases=[dict(phase_id=phase, lane=lane, node=node, **summarize(items, cohort_complete))
                        for (phase, lane, node), items in phase_counts.items()],
                points=[dict(node=node, lane=lane, **point) for (node, lane), point in points.items()], frames=frame_results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--tshark", default="tshark")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = analyze(args.folder.resolve(strict=True), args.tshark)
        with args.output.open("w", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, separators=(",", ":"))
            output.write("\n")
    except (AttributeError, KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP TAP delivery: {error}\n")


if __name__ == "__main__":
    main()
