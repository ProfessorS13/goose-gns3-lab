"""Correlate actual IEC 61850 GOOSE frames across a direct, PRP or HSR experiment."""

import argparse
import calendar
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import struct
import subprocess
import tempfile

from analyze_goose_capture import capture_metadata, percentiles
from dataset_summary import _asdr_result


MANIFEST = "redundancy-manifest.json"
MS_NS = 1_000_000
SECOND_NS = 1_000_000_000
LAN_IDS = {"lan_a": 10, "lan_b": 11}
HSR_PATH_IDS = {"lan_a": 0, "lan_b": 1}
REVERSE_PATH = {"lan_a": "lan_b", "lan_b": "lan_a"}
GOOSE_TYPE = 0x88B8
HSR_TYPE = 0x892F
VLAN_TYPES = (0x8100, 0x88A8, 0x9100)
DISPLAY_FILTER = "goose || eth.type == 0x88b8 || vlan.etype == 0x88b8 || hsr.type == 0x88b8"
OUTPUT_FIELDS = ("frame frame.interface_id frame.time_epoch frame.number frame.len frame.protocols "
                 "goose goose.appid goose.goosePdu_element goose.gocbRef goose.datSet goose.confRev "
                 "goose.t goose.stNum goose.sqNum _ws.malformed")
WIRE_ERRORS = {"invalid_prp_lsdu_size", "missing_prp_trailer", "unexpected_prp_trailer", "wrong_prp_lan_id",
               "invalid_hsr_lsdu_size", "missing_hsr_tag", "unexpected_hsr_tag", "wrong_hsr_path_id"}


@dataclass(frozen=True)
class Point:
    node: str
    role: str
    capture: Path
    interface_id: int
    start_ns: int | None
    stop_ns: int | None
    complete: bool
    fcs_included: bool
    expected_wire_id: int | None


@dataclass(frozen=True)
class Observation:
    number: int
    at_ns: int
    stream: tuple
    st_num: int
    sq_num: int
    digest: str
    wire_sequence: int | None
    wire_id: int | None


def timestamp_ns(value):
    if value is None:
        return None
    if isinstance(value, bool) or not (isinstance(value, int) or isinstance(value, str) and value.isdigit()):
        raise ValueError(f"Ожидается целое время UTC в нс, получено {value!r}.")
    return int(value)


def integer(value):
    return int(value, 0) if isinstance(value, str) and value.lower().startswith("0x") else int(value)


def capture_epoch_ns(value):
    if "T" not in value:
        return int(Decimal(value) * SECOND_NS)
    whole, _, fraction = value.rstrip("Z").partition(".")
    seconds = calendar.timegm(datetime.fromisoformat(whole).timetuple())
    return seconds * SECOND_NS + int(fraction.ljust(9, "0"))


def manifest_input(path, manifest):
    mode = manifest.get("mode")
    if manifest.get("version") != 1 or mode not in ("direct", "prp", "hsr"):
        raise ValueError("Нужен манифест redundancy-manifest.json версии 1 для direct, PRP или HSR.")
    lane_roles = () if mode == "direct" else tuple(LAN_IDS)
    publisher = manifest["publisher"]
    subscribers = manifest["subscribers"]
    nodes = set([publisher, *subscribers])
    if not subscribers or len(nodes) != len(subscribers) + 1:
        raise ValueError("Подписчики должны образовывать непустой список уникальных узлов.")
    spec = manifest["stream"]
    stream = (integer(spec["appid"]), spec["gocb_ref"], spec["dataset_ref"], integer(spec["conf_rev"]))
    budget_ms = integer(manifest.get("network_limit_ms", 100))
    horizon_ms = integer(manifest.get("correlation_horizon_ms", 5000))
    if not 0 < budget_ms <= horizon_ms:
        raise ValueError("Порог доставки должен быть положительным и не превышать горизонт сопоставления.")
    capture_start = timestamp_ns(manifest.get("capture_start_ns"))
    capture_stop = timestamp_ns(manifest.get("capture_stop_ns", manifest.get("capture_end_ns")))
    inputs = {}
    points = {}
    for raw in manifest["points"]:
        node, role = raw["node"], raw["role"]
        expected = "logical_tx" if node == publisher else "logical_rx"
        if node not in nodes or role not in (*lane_roles, expected) or (node, role) in points:
            raise ValueError(f"Некорректная или повторная точка наблюдения {node}/{role}.")
        direction = "out" if node == publisher else "in"
        if raw.get("direction", direction) != direction:
            raise ValueError(f"В точке {node}/{role} нужен захват направления {direction}.")
        capture = (path.parent / raw.get("capture", manifest.get("capture", "capture.pcapng"))).resolve()
        index = integer(raw.get("interface_id", 0))
        if (capture, index) in inputs or index < 0 or not capture.is_file():
            raise ValueError(f"Некорректный или повторный интерфейс {capture.name}#{index}.")
        hsr_role = REVERSE_PATH.get(role) if node != publisher else role
        wire_id = HSR_PATH_IDS.get(hsr_role) if mode == "hsr" else LAN_IDS.get(role)
        point = Point(node, role, capture, index, timestamp_ns(raw.get("capture_start_ns", capture_start)),
                      timestamp_ns(raw.get("capture_stop_ns", raw.get("capture_end_ns", capture_stop))),
                      raw.get("capture_complete", manifest.get("capture_complete")) is True,
                      raw.get("fcs_included", False) is True, wire_id)
        if point.start_ns is not None and point.stop_ns is not None and point.start_ns >= point.stop_ns:
            raise ValueError(f"Некорректный интервал захвата в точке {node}/{role}.")
        points[node, role] = inputs[capture, index] = point
    required = {(node, role) for node in nodes
                for role in (*lane_roles, "logical_tx" if node == publisher else "logical_rx")}
    if required != points.keys():
        raise ValueError(f"Отсутствуют точки наблюдения {sorted(required - points.keys())}.")
    phases = []
    for phase in manifest["phases"]:
        start, end = (timestamp_ns(phase[name]) for name in ("start_ns", "end_ns"))
        if start is None or end is None or start >= end or phases and start < phases[-1]["end_ns"]:
            raise ValueError(f"Некорректное или перекрывающееся окно фазы {phase['id']}.")
        if any(type(phase.get(role + "_up")) is not bool for role in lane_roles):
            raise ValueError(f"Требуется состояние обеих LAN для фазы {phase['id']}.")
        phases.append({"id": phase["id"], "start_ns": start, "end_ns": end,
                       **{role + "_up": phase[role + "_up"] for role in lane_roles}})
    if not phases or len({phase["id"] for phase in phases}) != len(phases):
        raise ValueError("Нужен непустой список фаз с уникальными идентификаторами.")
    return points, phases, stream, budget_ms, horizon_ms


def tshark_packets(capture, tshark):
    command = [str(tshark), "-n", "-r", "-", "-Y", DISPLAY_FILTER, "-T", "ek", "-x", "-j", OUTPUT_FIELDS]
    with capture.open("rb") as source, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE, stderr=errors, encoding="utf-8") as process:
            try:
                for line in process.stdout:
                    entry = json.loads(line)
                    if "layers" in entry:
                        yield entry["layers"]
            finally:
                if process.poll() is None and process.stdout and not process.stdout.closed:
                    process.stdout.close()
            if process.wait():
                errors.seek(0)
                reason = errors.read().decode("utf-8", errors="replace").strip()
                raise ValueError(f"TShark не смог разобрать {capture.name}. {reason}")


def wire_data(raw, point, mode):
    if point.fcs_included:
        raw = raw[:-4]
    if len(raw) < 22:
        raise ValueError("truncated_ethernet")
    offset = 14
    ethertype, = struct.unpack_from("!H", raw, offset - 2)
    sequence, wire_id, hsr_size = None, None, None
    while ethertype in (*VLAN_TYPES, HSR_TYPE):
        if ethertype == HSR_TYPE:
            if mode != "hsr" or point.expected_wire_id is None or hsr_size is not None:
                raise ValueError("unexpected_hsr_tag")
            path_size, sequence = struct.unpack_from("!HH", raw, offset)
            wire_id, hsr_size = path_size >> 12, path_size & 0xFFF
            if wire_id != point.expected_wire_id:
                raise ValueError("wrong_hsr_path_id")
            offset += 6
        else:
            offset += 4
        if offset + 8 > len(raw):
            raise ValueError("truncated_ethertype_stack")
        ethertype, = struct.unpack_from("!H", raw, offset - 2)
    if ethertype != GOOSE_TYPE:
        raise ValueError("unexpected_ethertype")
    appid, length = struct.unpack_from("!HH", raw, offset)
    end = offset + length
    if length < 8 or end > len(raw):
        raise ValueError("invalid_goose_length")
    if mode == "hsr":
        if point.expected_wire_id is not None and hsr_size is None:
            raise ValueError("missing_hsr_tag")
        if hsr_size is not None and hsr_size != len(raw) - offset + 6:
            raise ValueError("invalid_hsr_lsdu_size")
    elif len(raw) >= end + 6 and raw[-2:] == b"\x88\xfb":
        sequence, lan_size = struct.unpack_from("!HH", raw, len(raw) - 6)
        if lan_size & 0xFFF != len(raw) - offset:
            raise ValueError("invalid_prp_lsdu_size")
        if point.expected_wire_id is None:
            raise ValueError("unexpected_prp_trailer")
        wire_id = lan_size >> 12
        if wire_id != point.expected_wire_id:
            raise ValueError("wrong_prp_lan_id")
    elif point.role in LAN_IDS:
        raise ValueError("missing_prp_trailer")
    return appid, sha256(raw[:6] + raw[offset:end]).hexdigest(), sequence, wire_id


def inspect_packets(points, stream, source_mac, tshark, mode):
    by_capture = defaultdict(dict)
    observed = {point: defaultdict(list) for point in points.values()}
    issues = {point: Counter() for point in points.values()}
    for point in points.values():
        by_capture[point.capture][point.interface_id] = point
    for capture, interfaces in by_capture.items():
        with capture.open("rb") as source:
            pcapng = source.read(4) == b"\x0a\x0d\x0d\x0a"
            source.seek(0)
            info = capture_metadata(source, capture.stat().st_size) if pcapng else [{}]
        if max(interfaces) >= len(info):
            raise ValueError(f"Манифест ссылается на неизвестный интерфейс в {capture.name}.")
        for index, point in interfaces.items():
            dropped = info[index].get("dropped")
            if dropped:
                issues[point]["pcapng_capture_dropped"] = dropped
        for layer in tshark_packets(capture, tshark):
            frame = layer["frame"]
            point = interfaces.get(integer(frame.get("frame_frame_interface_id", 0)))
            if point is None:
                continue
            goose = layer.get("goose", {})
            try:
                decoded_appid = integer(goose["goose_goose_appid"])
                if decoded_appid != stream[0]:
                    continue
                identity = (decoded_appid, goose["goose_goose_gocbRef"], goose["goose_goose_datSet"],
                            integer(goose["goose_goose_confRev"]))
                if identity != stream:
                    continue
                if any("malformed" in protocol for protocol in layer) or "malformed" in frame["frame_frame_protocols"]:
                    raise ValueError("malformed_goose")
                raw = bytes.fromhex(layer["frame_raw"])
                if len(raw) != integer(frame["frame_frame_len"]):
                    raise ValueError("truncated_capture")
                if point.role == "logical_tx" and source_mac and raw[6:12].hex(":") != source_mac:
                    continue
                appid, digest, sequence, wire_id = wire_data(raw, point, mode)
                if appid != stream[0] or not goose["goose_goose_t"]:
                    raise ValueError("invalid_goose_identity")
                number = integer(frame["frame_frame_number"])
                at_ns = capture_epoch_ns(frame["frame_frame_time_epoch"])
                st_num, sq_num = (integer(goose["goose_goose_" + key]) for key in ("stNum", "sqNum"))
            except (KeyError, TypeError, struct.error):
                issues[point]["undecodable_goose"] += 1
            except ValueError as error:
                issues[point][str(error)] += 1
            else:
                observed[point][digest].append(Observation(number, at_ns, identity, st_num, sq_num, digest, sequence, wire_id))
    return observed, issues


def covers(point, issues, start, end):
    return (point.complete and not issues[point] and point.start_ns is not None and point.stop_ns is not None
            and point.start_ns <= start <= end <= point.stop_ns)


def arrivals(observed, point, tx, horizon):
    hits = observed[point].get(tx.digest, ())
    earlier = sum(item.at_ns < tx.at_ns for item in hits)
    bounded = [item for item in hits if tx.at_ns <= item.at_ns <= tx.at_ns + horizon]
    return sorted(bounded, key=lambda item: (item.at_ns, item.number)), earlier


def first_summary(items):
    if not items:
        return None
    first = items[0]
    return {"frame_number": first.number, "at_ns": first.at_ns,
            "wire_sequence": first.wire_sequence, "wire_id": first.wire_id,
            "copies": len(items)}


def logical_status(received, earlier, captured, tx_at, budget, horizon):
    if earlier:
        return "unverified", None
    if received:
        on_time = received[0].at_ns - tx_at <= budget
        return ("on_time", True) if on_time else ("late", False if captured(budget) else None)
    if captured(horizon):
        return "lost", False
    return "unverified", False if captured(budget) else None


def physical_status(received, expected, earlier, captured):
    if earlier:
        return "unverified"
    if received:
        if not expected:
            return "unexpected"
        return "expected" if captured else "observed_partial"
    if not captured:
        return "unverified"
    return "missing" if expected else "absent"


def subscriber_result(name, phase, tx, wire_tx, repeated, points, observed, issues, budget, horizon, mode):
    logical = points[name, "logical_rx"]
    receipt, earlier = arrivals(observed, logical, tx, horizon)
    complete = covers(logical, issues, tx.at_ns, tx.at_ns + horizon)
    delivery, timely = logical_status(receipt, earlier, lambda wait: covers(logical, issues, tx.at_ns, tx.at_ns + wait),
                                      tx.at_ns, budget, horizon)
    if repeated:
        delivery, timely = "ambiguous_tx", None
    lane_first = {}
    lanes = {}
    sequences = {item.wire_sequence for item in wire_tx.values()}
    unique_sequence = next(iter(sequences)) if len(sequences) == 1 else None
    for role in (() if mode == "direct" else LAN_IDS):
        point = points[name, role]
        found, before = arrivals(observed, point, tx, horizon)
        route = REVERSE_PATH[role] if mode == "hsr" else role
        expected = phase[route + "_up"]
        sent = wire_tx.get(route)
        sequence = sent.wire_sequence if sent else unique_sequence
        valid = [item for item in found if item.wire_sequence == sequence]
        status = physical_status(valid, expected, before, covers(point, issues, tx.at_ns, tx.at_ns + horizon))
        if repeated or sequence is None:
            status = "unverified"
        if sequence is not None and len(valid) != len(found):
            status = "wrong_sequence"
        if len(valid) > 1:
            status = "duplicate"
        if valid and not repeated and not before:
            lane_first[role] = valid[0].at_ns
        lanes[role] = {"status": status, "expected": expected, "publisher_role": route, "rx": first_summary(valid),
                       "arrivals": len(found), "before_tx": before,
                       "physical_delay_ns": lane_first[role] - sent.at_ns if role in lane_first and sent else None}
    first_rx = receipt[0].at_ns if receipt and not repeated and not earlier else None
    first_wire = min(lane_first.values()) if lane_first else None
    result = {"logical_status": delivery, "timely": timely, "logical_rx_ns": first_rx,
            "logical_delay_ns": first_rx - tx.at_ns if first_rx is not None else None,
            "logical_rx_frame_number": receipt[0].number if first_rx is not None else None,
            "logical_rx_copies": len(receipt), "logical_rx_before_tx": earlier,
            "dedup_status": "unverified" if repeated or earlier else "duplicate" if len(receipt) > 1
            else "once" if receipt and complete else "unverified",
            "lanes": lanes, "lane_skew_ns": abs(lane_first["lan_a"] - lane_first["lan_b"]) if len(lane_first) == 2 else None,
            # Linux may carry the ingress skb timestamp to the logical copy.
            "wire_to_logical_timestamp_delta_ns": first_rx - first_wire
            if first_wire is not None and first_rx is not None else None}
    if len(receipt) > 1:
        result["logical_rx_matching_frames"] = [{"frame_number": item.number, "at_ns": item.at_ns} for item in receipt]
    return result


def inspect_tx(tx, copies, phase, publisher, subscribers, points, observed, issues, budget, horizon, mode):
    repeated = len(copies) != 1
    publisher_lanes = {}
    wire_tx = {}
    for role in (() if mode == "direct" else LAN_IDS):
        point = points[publisher, role]
        found, earlier = arrivals(observed, point, tx, horizon)
        complete = covers(point, issues, tx.at_ns, tx.at_ns + horizon)
        if not repeated and len(found) == 1 and not earlier:
            wire_tx[role] = found[0]
        expected = phase[role + "_up"]
        if repeated or earlier:
            status = "unverified"
        elif len(found) > 1:
            status = "duplicate"
        elif found:
            status = "observed" if complete else "observed_partial"
        elif not expected:
            status = "optional_during_fault"
        elif complete:
            status = "missing"
        else:
            status = "unverified"
        publisher_lanes[role] = {"status": status, "tx": first_summary(found), "before_tx": earlier}
    members = {name: subscriber_result(name, phase, tx, wire_tx, repeated, points, observed, issues, budget, horizon, mode)
               for name in subscribers}
    appid, gocb_ref, dataset_ref, conf_rev = tx.stream
    return {"phase_id": phase["id"], "tx_frame_number": tx.number, "tx_ns": tx.at_ns,
            "app_id": appid, "go_cb_ref": gocb_ref, "data_set": dataset_ref, "conf_rev": conf_rev,
            "st_num": tx.st_num, "sq_num": tx.sq_num, "ambiguous_tx": repeated, "publisher_lanes": publisher_lanes,
            "wire_sequence_match": len({item.wire_sequence for item in wire_tx.values()}) == 1 if len(wire_tx) == 2 else None,
            "per_subscriber": members}


def verdicts(values, complete, budget_ms):
    data = Counter(values)
    return _asdr_result((data[True], data[False], data[None]), complete, budget_ms)


def all_subscribers(row):
    values = {member["timely"] for member in row["per_subscriber"].values()}
    return False if False in values else True if values == {True} else None


def distribution(samples):
    values = [value for value in samples if value is not None]
    return {"samples": len(values), **percentiles(values, (50, 99, 99.9)),
            "max_us": max(values) / 1000 if values else None}


def counts_summary(rows, cohort_complete, budget_ms):
    summary = verdicts((row["timely"] for row in rows), cohort_complete, budget_ms)
    statuses = Counter(row["logical_status"] for row in rows)
    delivered = statuses["on_time"] + statuses["late"]
    known = delivered + statuses["lost"]
    summary.update({"delivered": delivered, "late": statuses["late"], "lost": statuses["lost"],
                    "delivery_unknown": len(rows) - known,
                    "total_delivery_ratio": delivered / known if known == len(rows) and known and cohort_complete else None})
    return summary


def phase_summary(phase, frames, subscribers, cohort_complete, budget_ms, mode):
    observed = defaultdict(list)
    for row in frames:
        for name, result in row["per_subscriber"].items():
            observed[name].append(result)
    result = {}
    for name in subscribers:
        members = observed[name]
        delays = [member["logical_delay_ns"] for member in members]
        jitter = [abs(right - left) for left, right in zip(delays, delays[1:])
                  if left is not None and right is not None] if cohort_complete else []
        result[name] = {"network_delivery": counts_summary(members, cohort_complete, budget_ms),
                        "logical_delay": distribution(delays), "logical_jitter": distribution(jitter),
                        "dedup": dict(Counter(member["dedup_status"] for member in members))}
        if mode != "direct":
            result[name].update({
                "lane_skew": distribution(member["lane_skew_ns"] for member in members),
                "wire_to_logical_timestamp_delta": distribution(member["wire_to_logical_timestamp_delta_ns"]
                                                                for member in members),
                "physical_lanes": {role: dict(Counter(member["lanes"][role]["status"] for member in members))
                                   for role in LAN_IDS},
                "physical_lane_delay": {role: distribution(member["lanes"][role]["physical_delay_ns"] for member in members)
                                        for role in LAN_IDS},
            })
    return {**phase, "network_asdr": verdicts(map(all_subscribers, frames), cohort_complete, budget_ms),
            "subscribers": result}


def acceptance(frame_rows, summaries, point_reports, issues):
    if any(WIRE_ERRORS & counts.keys() for counts in issues.values()):
        return "fail"
    incomplete = not frame_rows
    for phase in summaries:
        asdr = phase["network_asdr"]
        if asdr["failed"]:
            return "fail"
        incomplete |= asdr["status"] != "available"
    for frame in frame_rows:
        source_states = {lane["status"] for lane in frame["publisher_lanes"].values()}
        if frame["wire_sequence_match"] is False or source_states & {"missing", "duplicate"}:
            return "fail"
        incomplete |= bool(source_states & {"unverified", "observed_partial"})
        for result in frame["per_subscriber"].values():
            lanes = result["lanes"].values()
            states = {lane["status"] for lane in lanes}
            if states & {"missing", "unexpected", "wrong_sequence", "duplicate"} or result["dedup_status"] == "duplicate":
                return "fail"
            delta = result["wire_to_logical_timestamp_delta_ns"]
            if delta is not None and delta < 0:
                incomplete = True
            incomplete |= any(lane["physical_delay_ns"] is not None and lane["physical_delay_ns"] < 0 for lane in lanes)
            incomplete |= bool(states & {"unverified", "observed_partial"}) or result["dedup_status"] != "once"
    incomplete |= any(issues.values()) or any(row["unmatched_during_verified_tx_observation"] for row in point_reports)
    return "unverified" if incomplete else "pass"


def analyze(manifest_path, *, tshark="tshark"):
    """Read one experiment and return results keyed to its intended GOOSE publication."""
    path = Path(manifest_path)
    if path.is_dir():
        path = path / MANIFEST
    manifest_bytes = path.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8-sig"))
    points, phases, stream, budget_ms, horizon_ms = manifest_input(path, manifest)
    publisher, subscribers = manifest["publisher"], manifest["subscribers"]
    mode = manifest["mode"]
    source_mac = manifest["stream"].get("source_mac", "").lower()
    observed, issues = inspect_packets(points, stream, source_mac, tshark, mode)
    source = points[publisher, "logical_tx"]
    by_digest = observed[source]
    originals = sorted((item for copies in by_digest.values() for item in copies), key=lambda item: (item.at_ns, item.number))
    frames = []
    summaries = []
    budget, horizon = budget_ms * MS_NS, horizon_ms * MS_NS
    for phase in phases:
        start, end = phase["start_ns"], phase["end_ns"]
        cohort = [inspect_tx(tx, by_digest[tx.digest], phase, publisher, subscribers, points, observed, issues, budget,
                             horizon, mode)
                  for tx in originals if start <= tx.at_ns < end]
        phases_complete = covers(source, issues, start, end)
        summaries.append(phase_summary(phase, cohort, subscribers, phases_complete, budget_ms, mode))
        frames.extend(cohort)
    complete = all(phase["network_asdr"]["cohort_complete"] for phase in summaries)
    point_reports = []
    for point, groups in observed.items():
        unmatched = [item for digest, items in groups.items() if digest not in by_digest for item in items]
        verified_source_window = sum(covers(source, issues, item.at_ns - horizon, item.at_ns) for item in unmatched)
        point_reports.append({"node": point.node, "role": point.role, "capture": point.capture.name,
                              "interface_id": point.interface_id, "capture_start_ns": point.start_ns,
                              "capture_stop_ns": point.stop_ns, "capture_complete": point.complete,
                              "decoded_frames": sum(map(len, groups.values())), "decode_issues": dict(issues[point]),
                              "observations_without_logical_tx": len(unmatched),
                              "unmatched_during_verified_tx_observation": verified_source_window})
    return {"format": f"goose-{mode}-network-analysis", "version": 1, "mode": mode,
            "manifest_sha256": sha256(manifest_bytes).hexdigest(),
            "status": acceptance(frames, summaries, point_reports, issues),
            "publisher": publisher, "subscribers": subscribers, "stream": manifest["stream"],
            "clock": "shared_capture_utc_ns", "logical_rx_timestamp_may_be_inherited": mode != "direct",
            "network_limit_ms": budget_ms, "correlation_horizon_ms": horizon_ms,
            "network_delivery": counts_summary([member for row in frames for member in row["per_subscriber"].values()],
                                               complete, budget_ms),
            "network_asdr": verdicts(map(all_subscribers, frames), complete, budget_ms),
            "points": point_reports, "phases": summaries, "frames": frames}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", type=Path, help="Папка испытания или JSON-манифест")
    parser.add_argument("--tshark", default="tshark", help="Путь к исполняемому файлу TShark")
    parser.add_argument("--output", type=Path, help="Сохранить JSON в файл, по умолчанию вывести в stdout")
    args = parser.parse_args()
    try:
        report = json.dumps(analyze(args.experiment, tshark=args.tshark), ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(report, encoding="utf-8")
        else:
            print(report, end="")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
