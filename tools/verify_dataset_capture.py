"""Verify an isolated, single-epoch DataSet control against TX capture, scenario and subscriber logs."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
from statistics import median
import struct
import subprocess
import tempfile
from zipfile import BadZipFile

from analyze_goose_capture import capture_metadata
from compact_run import check_bytes, check_file, original_source
from goose_timing import timing_event
from lab_delivery import stream_signature
from scenario_delivery import attachments

from config_core import load_json, validate
from run_scenario import Action, load_scenario, materialize_values, read_scenario, validate_values


TAGS = {"BOOLEAN": 0x83, "QUALITY": 0x84, "INT32": 0x85, "FLOAT32": 0x87, "UTC_TIME": 0x91}


def decode_all_data(data, fields):
    """Decode the short-form scalar TLVs supported by the device, preserving the eight UTC octets."""
    values, pos = [], 0
    for field in fields:
        kind = field["type"]
        if pos + 2 > len(data) or data[pos] != TAGS[kind]:
            raise ValueError(f"{field['name']}: expected MMS {kind}")
        size = data[pos + 1]
        raw = data[pos + 2:pos + 2 + size]
        pos += 2 + size
        if len(raw) != size:
            raise ValueError(f"{field['name']}: truncated")
        if kind == "BOOLEAN" and size == 1:
            value = bool(raw[0])
        elif kind == "INT32" and 1 <= size <= 5:
            value = int.from_bytes(raw, "big", signed=True)
            if not -2**31 <= value < 2**31:
                raise ValueError(f"{field['name']}: INT32 out of range")
        elif kind == "FLOAT32" and size == 5 and raw[0] == 8:
            value, = struct.unpack(">f", raw[1:])
            if not math.isfinite(value):
                raise ValueError(f"{field['name']}: nonfinite")
        elif kind == "QUALITY" and size == 3 and raw[0] == 3 and raw[-1] & 7 == 0:
            value = sum(1 << bit for bit in range(13) if raw[1 + bit // 8] & (0x80 >> (bit % 8)))
        elif kind == "UTC_TIME" and size == 8:
            value = raw.hex()
        else:
            raise ValueError(f"{field['name']}: invalid {kind} contents {raw.hex()}")
        values.append(value)
    if pos != len(data):
        raise ValueError("Unexpected trailing allData entries")
    return values


def canonical(values, fields):
    """Read capture/log arrays or named telemetry JSON in the order of the DataSet."""
    if isinstance(values, dict):
        names = [field["name"] for field in fields]
        if values.keys() != set(names):
            raise ValueError("Telemetry fields differ from the DataSet")
        values = [values[name] for name in names]
    if not isinstance(values, (tuple, list)):
        raise ValueError("Expected DataSet values as an array or named telemetry object")
    if len(values) != len(fields):
        raise ValueError("DataSet length mismatch")
    result = []
    for value, field in zip(values, fields):
        kind = field["type"]
        if kind == "FLOAT32":
            try:
                if isinstance(value, str):
                    value = json.loads(value)
                if type(value) not in (int, float):
                    raise ValueError
                value, = struct.unpack("!f", struct.pack("!f", float(value)))
            except (TypeError, ValueError, OverflowError, struct.error) as error:
                raise ValueError(f"{field['name']}: expected a finite FLOAT32") from error
        elif kind == "UTC_TIME" and isinstance(value, str):
            value = value.lower()
        result.append(value)
    validate_values(Action(0, "", "", tuple(result)), fields, "telemetry")
    return result


def dataset_values_equal(published, received, fields):
    """Compare by the declared wire types. Malformed or incomplete samples cannot match."""
    try:
        return canonical(published, fields) == canonical(received, fields)
    except ValueError:
        return False


def decoded_packets(tshark, capture, streams):
    fields = ("frame.number", "frame.interface_id", "frame.len", "frame.cap_len", "eth.src", "eth.dst",
              "goose.appid", "goose.gocbRef", "goose.datSet", "goose.confRev", "goose.goID",
              "goose.stNum", "goose.sqNum", "goose.numDatSetEntries", "@goose.allData", "frame.time_epoch", "_ws.malformed")
    by_identity = {(*stream_signature(s), s["goose"]["go_id"]): s for s in streams}
    command = [tshark, "-n", "-r", str(capture), "-Y", "goose || eth.type == 0x88b8 || vlan.etype == 0x88b8",
               "-T", "fields", "-E", "occurrence=f"]
    for field in fields:
        command.extend(["-e", field])
    with tempfile.TemporaryFile() as err, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=err,
                                                           encoding="utf-8") as proc:
        try:
            for line in proc.stdout:
                row = line.rstrip("\r\n").split("\t")
                if len(row) != len(fields) or row[-1] or not row[6] or row[2] != row[3]:
                    raise ValueError(f"Frame {row[0]}: truncated or malformed GOOSE")
                stream = by_identity.get(tuple(row[5:11]))
                if stream is None:
                    continue
                values = decode_all_data(bytes.fromhex(row[14].replace(":", "")), stream["dataset"])
                if int(row[13]) != len(values):
                    raise ValueError(f"Frame {row[0]}: declared DataSet length mismatch")
                yield (int(row[0]), int(row[1]), int(row[2]), row[4], stream["stream_id"],
                       int(row[11]), int(row[12]), values, int(Decimal(row[15]) * 1_000_000_000))
        except BaseException:
            proc.kill()
            raise
        finally:
            proc.stdout.close()
        if proc.wait():
            err.seek(0)
            raise ValueError(err.read().decode(errors="replace").strip())


def collect_tx(tshark, capture, interface, streams):
    states = {s["stream_id"]: {} for s in streams}
    lengths = {s["stream_id"]: Counter() for s in streams}
    for number, iface, size, _, sid, st, _, values, _ in decoded_packets(tshark, capture, streams):
        if iface != interface:
            continue
        if states[sid].setdefault(st, values) != values:
            raise ValueError(f"Frame {number}: {sid} changed at constant stNum={st}")
        lengths[sid][size] += 1
    return states, lengths


def log_states(path, device, stream):
    result = {}
    with path.open(encoding="utf-8") as source:
        for line in source:
            head, _, detail = line.rstrip().partition(" detail=")
            if not head.startswith("event=STATE_ACCEPTED "):
                continue
            row = dict(t.split("=", 1) for t in head.split())
            if row["device"] != device or row["stream"] != stream["stream_id"]:
                continue
            if row.get("detail_truncated") != "0" or not detail.startswith("{") or not detail.endswith("}"):
                raise ValueError(f"{device}: incomplete STATE_ACCEPTED")
            values = json.loads("[" + detail[1:-1] + "]")
            values = canonical(values, stream["dataset"])
            if result.setdefault(int(row["stNum"]), values) != values:
                raise ValueError(f"{device}: conflicting states for stNum={row['stNum']}")
    return result


def verify(project, scenario, capture, interface, logs, tshark):
    errors = validate(project)
    if errors:
        raise ValueError("; ".join(errors))
    streams = project["streams"]
    tx, lengths = collect_tx(tshark, capture, interface, streams)
    expected = {s["stream_id"]: [[field["initial"] for field in s["dataset"]]] for s in streams}
    for index, action in enumerate(scenario, 1):
        stream = next((s for s in streams if s["stream_id"] == action.stream), None)
        if stream is None or action.node != stream["publisher"]:
            raise ValueError(f"Control scenario action {index}: use configured publisher name and stream")
        fields = stream["dataset"]
        validate_values(action, fields, index)
        states = expected[action.stream]
        value = canonical(materialize_values(action, fields, states[-1]), fields)
        if value != canonical(states[-1], fields):
            states.append(value)

    report = {}
    for stream in streams:
        sid, fields = stream["stream_id"], stream["dataset"]
        ordered = list(tx[sid].items())
        if [values for _, values in ordered] != [canonical(v, fields) for v in expected[sid]]:
            raise ValueError(f"{sid}: TX state sequence differs from initial state and scenario")
        accepted = {}
        for device in project["devices"]:
            name = device["device_id"]
            if sid not in device["subscriptions"]:
                continue
            if name not in logs:
                raise ValueError(f"Missing subscriber log for {name}")
            received = log_states(logs[name], name, stream)
            for st, values in ordered[1:]:
                if not dataset_values_equal(values, received.get(st), fields):
                    raise ValueError(f"{sid}: {name} missing or different values at stNum={st}")
            if ordered[0][0] in received and not dataset_values_equal(ordered[0][1], received[ordered[0][0]], fields):
                raise ValueError(f"{sid}: {name} initial state differs")
            accepted[name] = [st for st, _ in ordered if st in received]
        report[sid] = {"tx_frame_lengths_bytes": dict(lengths[sid]), "field_count": len(fields),
                       "tx_stNums": [st for st, _ in ordered], "accepted_stNums": accepted}
    return report


PROFILES = {"kc01.commands": (120, 150), "kc01.process": (600, 900)}


def control_values(values, stream):
    return canonical(values, stream["dataset"])


def audit(source, tshark, profiles=PROFILES):
    with original_source(source) as (_, _, inventory, open_member), tempfile.TemporaryDirectory() as temp:
        def contents(name):
            expected = inventory[name]
            with open_member(name) as stream:
                raw = stream.read()
            check_bytes(raw, expected)
            return raw

        capture = Path(temp, "capture.pcapng")
        with open_member(capture.name) as src, capture.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        check_file(capture, inventory[capture.name])
        with capture.open("rb") as src:
            interfaces = [v["name"] for v in capture_metadata(src, capture.stat().st_size)]
        if len(interfaces) != len(set(interfaces)):
            raise ValueError("ambiguous capture interface names")
        nodes = json.loads(contents("devices.json"))
        rows = [json.loads(line) for line in contents("plan.jsonl").splitlines()]
        plans = [row for row in rows if row["event"] == "plan_ready"]
        if len(plans) != 1:
            raise ValueError("a single armed plan is required")
        plan = plans[0]
        scenario = contents("scenario.json")
        created = [row for row in rows if row["event"] == "plan_created" and row["id"] == plan["id"]]
        if len(created) != 1 or created[0]["scenario_sha256"] != sha256(scenario).hexdigest():
            raise ValueError("the armed plan does not reference the archived scenario")
        names = {device["name"]: node for node, device in nodes.items()}
        changes = defaultdict(list)
        for action in load_scenario(scenario, allow_names=True)[1]:
            changes[names.get(action.node, action.node)].append(action)
        if changes.keys() != plan["actions"].keys():
            raise ValueError("scenario and plan publishers differ")
        configs = {node: json.loads(contents(node + ".config.json")) for node in nodes}
        attached, unmapped = attachments(nodes, configs, json.loads(contents("clock-before.json")),
                                          json.loads(contents("clock-after.json")))
        if unmapped:
            raise ValueError(f"unverified container-to-TAP mapping: {unmapped}")
        publications, subscribers = {}, defaultdict(list)
        for node, cfg in configs.items():
            for publication in cfg["publications"]:
                sid = publication["stream_id"]
                if sid not in profiles:
                    continue
                if sid in publications:
                    raise ValueError(f"{sid}: ambiguous publisher")
                publications[sid] = (node, publication)
        if publications.keys() != profiles.keys():
            raise ValueError("missing NPS publications: " + ", ".join(sorted(profiles.keys() - publications.keys())))
        types = {sid: tuple(f["type"] for f in pub["dataset"]) for sid, (_, pub) in publications.items()}
        if "kc01.process" in types and not {"QUALITY", "UTC_TIME"} <= set(types["kc01.process"]):
            raise ValueError("full profile is missing QUALITY or UTC_TIME")
        for node, cfg in configs.items():
            for sub in cfg["subscriptions"]:
                sid = sub["stream_id"]
                if sid not in profiles:
                    continue
                pub = publications[sid][1]
                if (sub["publisher"] != pub["publisher"] or stream_signature(sub) != stream_signature(pub)
                        or sub["dataset"] != pub["dataset"]):
                    raise ValueError(f"{sid}: subscriber configuration differs from publisher")
                subscribers[sid].append(node)
        for sid in profiles:
            if not subscribers[sid]:
                raise ValueError(f"{sid}: no configured subscribers")

        applied, accepted = {}, defaultdict(list)
        for node, device in nodes.items():
            for number, line in enumerate(contents(node + ".log").decode().splitlines(), 1):
                if not line.startswith("event="):
                    continue
                head, _, detail = line.partition(" detail=")
                fields = dict(word.split("=", 1) for word in head.split())
                sid = fields["stream"]
                if sid not in profiles or fields["run"] != device["run"] or fields["device"] != configs[node]["device"]["device_id"]:
                    continue
                if fields["event"] == "TIMED_ACTION":
                    event = timing_event(fields, detail, number, node + ".log")
                    if event and event["plan"] == plan["id"] and event["status"] == "applied":
                        key = (node, sid, int(event["step"]))
                        if key in applied:
                            raise ValueError("ambiguous plan step in publisher log")
                        applied[key] = event["st"]
                elif fields["event"] == "STATE_ACCEPTED" and fields["detail_truncated"] == "0":
                    if not detail.startswith("{") or not detail.endswith("}"):
                        raise ValueError("unreadable subscriber state")
                    values = control_values(json.loads("[" + detail[1:-1] + "]"), publications[sid][1])
                    accepted[node, sid, int(fields["stNum"])].append((int(fields["sqNum"]), values, number))

        wanted = set()
        steps = []
        for node, actions in plan["actions"].items():
            if len(actions) != len(changes[node]):
                raise ValueError("scenario and plan action counts differ")
            for step_no, action in enumerate(actions, 1):
                sid = action["stream"]
                change = changes[node][step_no - 1]
                if change.stream != sid:
                    raise ValueError("scenario and plan stream order differ")
                if sid not in profiles:
                    continue
                if publications[sid][0] != node:
                    raise ValueError(f"{sid}: wrong publisher in plan")
                pub = publications[sid][1]
                validate_values(change, pub["dataset"], step_no)
                expected = control_values(action["values"], pub)
                requested = materialize_values(change, pub["dataset"], expected)
                if control_values(requested, pub) != expected:
                    raise ValueError(f"{sid}, step {step_no}: planned values differ from scenario")
                st = applied.get((node, sid, step_no))
                if st is None:
                    raise ValueError(f"{sid}, step {step_no}: missing changed state in publisher log")
                if (sid, st) in wanted:
                    raise ValueError("ambiguous state number within the control plan")
                wanted.add((sid, st))
                changed = {f["name"]: value for f, value in zip(pub["dataset"], expected)
                           if not isinstance(change.values, dict) or f["name"] in change.values}
                steps.append((sid, step_no, st, expected, changed))
        sizes = defaultdict(Counter)
        final_states = {sid: st for sid, _, st, _, _ in steps}
        final_tx = defaultdict(dict)
        observed = {}
        payloads = {}
        streams = [pub for _, pub in publications.values()]
        for number, iface, size, source_mac, sid, st, sq, data, stamp in decoded_packets(tshark, capture, streams):
            publisher = nodes[publications[sid][0]]
            if source_mac != publisher["mac"].lower():
                raise ValueError(f"Frame {number}: unexpected source MAC for {sid}")
            tap = interfaces[iface]
            if tap == attached[publisher["name"]].tap:
                sizes[sid][size] += 1
                if st == final_states.get(sid):
                    if sq in final_tx[sid]:
                        raise ValueError(f"{sid}: ambiguous publisher observation for stNum={st}, sqNum={sq}")
                    final_tx[sid][sq] = stamp
            if (sid, st) not in wanted:
                continue
            if payloads.setdefault((sid, st), data) != data:
                raise ValueError(f"Frame {number}: state payload changed between observations")
            observed.setdefault((sid, st, sq, tap), number)

        result = {}
        for sid, (low, high) in profiles.items():
            lengths = sizes[sid]
            if not lengths or min(lengths) < low or max(lengths) > high:
                raise ValueError(f"{sid}: publisher TAP frame lengths {dict(lengths)}, target {low}..{high}")
            result[sid] = {"tx_frame_bytes_without_fcs": dict(lengths), "fields": dict(Counter(types[sid])), "steps": []}
            tx = final_tx[sid]
            timing = publications[sid][1]["goose"]["timing"]
            n = len(timing["retransmission_intervals_ms"])
            gaps = {sq: (tx[sq+1] - stamp) / 1e6 for sq, stamp in sorted(tx.items()) if sq+1 in tx}
            steady = [gap for sq, gap in gaps.items() if sq >= n]
            result[sid]["last_state_retransmission"] = {
                "stNum": final_states.get(sid), "configured_initial_ms": timing["retransmission_intervals_ms"],
                "observed_initial_ms": [gaps.get(sq) for sq in range(n)], "configured_steady_ms": timing["steady_interval_ms"],
                "steady_adjacent_pairs": len(steady), "steady_min_ms": min(steady) if steady else None,
                "steady_median_ms": median(steady) if steady else None, "steady_max_ms": max(steady) if steady else None,
            }
        for sid, step, st, expected, changed in steps:
            src_tap = attached[nodes[publications[sid][0]]["name"]].tap
            first = observed.get((sid, st, 0, src_tap))
            if first is None or expected != payloads.get((sid, st)):
                raise ValueError(f"{sid}, step {step}: initial TX missing or allData differs from plan")
            receipts = {}
            for node in subscribers[sid]:
                records = accepted[node, sid, st]
                if len(records) != 1 or not dataset_values_equal(expected, records[0][1], publications[sid][1]["dataset"]):
                    raise ValueError(f"{sid}, step {step}, {nodes[node]['name']}: missing, ambiguous or different accepted state")
                sq, _, line = records[0]
                tap = attached[nodes[node]["name"]].tap
                rx = observed.get((sid, st, sq, tap))
                tx = observed.get((sid, st, sq, src_tap))
                if rx is None or tx is None:
                    raise ValueError(f"{sid}, step {step}, {tap}: accepted frame missing from TX/RX capture")
                receipts[nodes[node]["name"]] = {"sqNum": sq, "tx_frame": tx, "rx_frame": rx,
                                                 "log": node + ".log", "line": line}
            result[sid]["steps"].append({"step": step, "stNum": st, "first_tx_frame": first,
                                         "requested_values_verified": changed, "receipts": receipts})
        if any(not entry["steps"] for entry in result.values()):
            raise ValueError("each NPS profile needs a verified scenario change")
        return {"status": "verified", "pcapng_sha256": inventory[capture.name]["sha256"], "streams": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="NPS control from a panel ZIP or unpacked run")
    parser.add_argument("project", nargs="?", type=Path)
    parser.add_argument("scenario", nargs="?", type=Path)
    parser.add_argument("capture", nargs="?", type=Path)
    parser.add_argument("--tx-interface-id", type=int)
    parser.add_argument("--log", action="append", metavar="DEVICE=PATH")
    parser.add_argument("--tshark", default="tshark")
    args = parser.parse_args()
    try:
        if args.archive:
            if any((args.project, args.scenario, args.capture, args.log)) or args.tx_interface_id is not None:
                parser.error("--archive accepts only --tshark")
            result = audit(args.archive, args.tshark)
        else:
            if not all((args.project, args.scenario, args.capture, args.log)) or args.tx_interface_id is None:
                parser.error("supply --archive or project, scenario, capture, --log and --tx-interface-id")
            logs = {name: Path(path) for name, path in (item.split("=", 1) for item in args.log)}
            actions = read_scenario(args.scenario, allow_names=True)[-1]
            result = verify(load_json(args.project), actions, args.capture, args.tx_interface_id, logs, args.tshark)
    except (ValueError, KeyError, OSError, IndexError, BadZipFile, struct.error) as error:
        parser.exit(1, str(error) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
