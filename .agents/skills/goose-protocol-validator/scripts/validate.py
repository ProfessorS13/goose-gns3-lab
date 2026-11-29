#!/usr/bin/env python3
"""Read-only wire and publisher-state validation for saved Ethernet GOOSE."""

import argparse
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
import struct
import subprocess
import sys


GOOSE = "goose || eth.type == 0x88b8 || vlan.etype == 0x88b8"
MAX_U32 = (1 << 32) - 1
PDU_ORDER = (0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8A, 0xAB)
REQUIRED = set(PDU_ORDER) - {0x83, 0x87, 0x89}


def tshark(executable, capture, display, *options):
    result = subprocess.run([executable, "-n", "-r", str(capture), "-Y", display, *options],
                            capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "TShark could not read the capture.")
    return result.stdout


def elements(data):
    offset = 0
    while offset < len(data):
        start = offset
        if len(data) - offset < 2:
            raise ValueError("Incomplete BER tag or length.")
        tag, length = data[offset:offset + 2]
        offset += 2
        if tag & 31 == 31:
            raise ValueError("Unsupported high-tag-number BER in the GOOSE profile.")
        if length & 0x80:
            units = length & 0x7F
            if not 1 <= units <= 4 or offset + units > len(data):
                raise ValueError("Invalid or indefinite BER length.")
            length = int.from_bytes(data[offset:offset + units], "big")
            offset += units
        end = offset + length
        if end > len(data):
            raise ValueError("BER value exceeds its enclosing TLV.")
        yield tag, data[offset:end], data[start:end]
        offset = end


def u32(data):
    if not 1 <= len(data) <= 5 or data[0] & 0x80:
        raise ValueError("Expected a nonnegative BER integer.")
    value = int.from_bytes(data, "big")
    if value > MAX_U32:
        raise ValueError("BER integer exceeds uint32.")
    return value


def boolean(data):
    if len(data) != 1:
        raise ValueError("Expected a one-byte BER boolean.")
    return data[0] != 0


def values(data, depth=0):
    if depth > 16:
        raise ValueError("DataSet nesting exceeds the lab profile.")
    decoded = []
    for tag, content, raw in elements(data):
        if tag & 0x20:
            values(content, depth + 1)
        elif tag == 0x91 and len(content) != 8:
            raise ValueError("DataSet UTC Timestamp must contain eight bytes.")
        decoded.append(raw)
    return tuple(decoded)


@dataclass(frozen=True)
class Frame:
    stream: tuple
    at_ns: int
    st: int
    sq: int
    tal_ms: int
    conf_rev: int
    dataset_ref: bytes
    values: tuple
    timestamp: bytes


def parse_wire(raw, at_ns, interface, args):
    if len(raw) < 22 or raw[:4] != bytes.fromhex("010ccd01"):
        raise ValueError("Expected Ethernet GOOSE multicast destination 01:0c:cd:01:xx:xx.")
    ether_type, = struct.unpack_from("!H", raw, 12)
    offset, vid, pcp = 14, None, None
    if ether_type == 0x8100:
        if len(raw) < 26:
            raise ValueError("Truncated 802.1Q GOOSE header.")
        tci, ether_type = struct.unpack_from("!HH", raw, 14)
        offset, vid, pcp = 18, tci & 0xFFF, (tci >> 13) & 7
        if vid == 4095 or not args.min_pcp <= pcp <= 7:
            raise ValueError("VID is reserved or PCP is outside the selected profile.")
    elif args.vlan == "required":
        raise ValueError("The selected profile requires a TPID 0x8100 VLAN tag.")
    if ether_type != 0x88B8:
        raise ValueError("Expected EtherType 0x88B8 after the Ethernet header.")
    appid, length, reserved1, reserved2 = struct.unpack_from("!HHHH", raw, offset)
    if length < 10 or offset + length > len(raw):
        raise ValueError("GOOSE Length does not fit the captured Ethernet payload.")
    simulated_header = bool(reserved1 & 0x8000)
    if reserved1 & 0x7FFF or reserved2:
        raise ValueError("Nonzero reserved bits in the baseline GOOSE profile.")
    pdu = list(elements(raw[offset + 8:offset + length]))
    if len(pdu) != 1 or pdu[0][0] != 0x61:
        raise ValueError("GOOSE Length must contain exactly one application PDU.")
    pairs = [(tag, content) for tag, content, _ in elements(pdu[0][1])]
    fields = dict(pairs)
    if [tag for tag, _ in pairs] != [tag for tag in PDU_ORDER if tag in fields] or REQUIRED - fields.keys():
        raise ValueError("Missing, duplicated or out-of-order GOOSE PDU fields.")
    if not fields[0x80] or not fields[0x82]:
        raise ValueError("GoCB reference and DataSet reference must be present.")
    timestamp = fields[0x84]
    if len(timestamp) != 8:
        raise ValueError("GOOSE UTC Timestamp must contain eight bytes including TimeQuality.")
    if args.require_synced and timestamp[-1] & 0x60:
        raise ValueError("TimeQuality reports clock failure or unsynchronized clock.")
    simulation = boolean(fields.get(0x87, b"\0"))
    if simulated_header != simulation or (simulation and not args.allow_simulation):
        raise ValueError("Unexpected or inconsistent Simulation flags.")
    if boolean(fields.get(0x89, b"\0")) and not args.allow_ndscom:
        raise ValueError("ndsCom is set in an operational baseline.")
    payload = values(fields[0xAB])
    if len(payload) != u32(fields[0x8A]):
        raise ValueError("numDatSetEntries disagrees with the BER DataSet.")
    st, sq, tal = (u32(fields[tag]) for tag in (0x85, 0x86, 0x81))
    if not st or not tal:
        raise ValueError("stNum and TAL must be positive.")
    return Frame((interface, raw[6:12], raw[:6], vid, pcp, appid, fields[0x80]), at_ns, st, sq, tal,
                 u32(fields[0x88]), fields[0x82], payload, timestamp)


def successor(value):
    return 1 if value == MAX_U32 else value + 1


def transition(previous, current, strict):
    if current.at_ns < previous.at_ns:
        raise ValueError("Capture timestamps went backwards for the stream.")
    if (current.conf_rev, current.dataset_ref, len(current.values)) != (
            previous.conf_rev, previous.dataset_ref, len(previous.values)):
        raise ValueError("Configuration changed inside the capture. Split release/run epochs.")
    if previous.st == current.st:
        if (current.values, current.timestamp) != (previous.values, previous.timestamp):
            raise ValueError("DataSet or UTC state timestamp changed without a new stNum.")
        consecutive = current.sq == successor(previous.sq)
    else:
        consecutive = current.st == successor(previous.st) and current.sq == 0
    if not consecutive and strict:
        raise ValueError("Unexpected stNum/sqNum step in continuous publisher evidence.")
    if consecutive and (current.at_ns - previous.at_ns) >= previous.tal_ms * 1_000_000:
        raise ValueError("The preceding TAL did not exceed the next observed send interval.")
    return consecutive


def model_streams(paths):
    result = {}
    for path in paths:
        for stream in json.loads(path.read_text(encoding="utf-8"))["publications"]:
            goose = stream["goose"]
            key = goose["appid"], goose["gocb_ref"].encode("ascii")
            vlan = goose["vlan"]
            expected = (bytes.fromhex(goose["destination_mac"].replace(":", "")),
                        (vlan["vid"], vlan["pcp"]) if vlan["enabled"] else (None, None),
                        goose["conf_rev"], goose["dataset_ref"].encode("ascii"), len(stream["dataset"]))
            if key in result and result[key] != expected:
                raise ValueError("Conflicting release models for a GOOSE stream.")
            result[key] = expected
    return result


def validate(args):
    candidates = tshark(args.tshark, args.capture, GOOSE, "-T", "fields", "-e", "frame.number").split()
    if len(candidates) > args.max_frames:
        raise ValueError("Capture exceeds the JSON frame budget. Select a continuous publisher window.")
    decoded = json.loads(tshark(args.tshark, args.capture, "goose", "-T", "json", "-x"))
    malformed = set(tshark(args.tshark, args.capture, f"({GOOSE}) && _ws.malformed",
                          "-T", "fields", "-e", "frame.number").split())
    model = model_streams(args.model)
    observed, errors, previous, quality = set(), [], {}, Counter()
    coverage, consecutive_by_stream, model_matches = Counter(), Counter(), set()
    gaps, pairs = 0, 0
    for record in decoded:
        layer = record["_source"]["layers"]
        frame = layer["frame"]
        number = frame["frame.number"]
        observed.add(number)
        try:
            if number in malformed or frame["frame.cap_len"] != frame["frame.len"]:
                raise ValueError("TShark reported malformed GOOSE or capture truncation.")
            current = parse_wire(bytes.fromhex(layer["frame_raw"][0]),
                                 int(Decimal(frame["frame.time_epoch"]) * 10**9),
                                 frame.get("frame.interface_id", "0"), args)
            model_key = current.stream[-2:]
            if args.model:
                actual = (current.stream[2], current.stream[3:5], current.conf_rev, current.dataset_ref, len(current.values))
                if model.get(model_key) != actual:
                    raise ValueError("APPID/GoCB, MAC, VLAN, confRev or DataSet differ from the supplied model.")
                model_matches.add(model_key)
            octet = current.timestamp[-1]
            quality[f"0x{octet:02x}"] += 1
            before = previous.get(current.stream)
            previous[current.stream] = current
            if before:
                pairs += 1
                if transition(before, current, args.sequence == "strict"):
                    consecutive_by_stream[current.stream] += 1
                    coverage["tal_checked"] += 1
                    if before.st == current.st:
                        coverage["retransmissions"] += 1
                        coverage["sq_wrap"] += int(before.sq == MAX_U32)
                    else:
                        coverage["state_changes"] += 1
                        coverage["st_wrap"] += int(before.st == MAX_U32)
                else:
                    gaps += 1
        except (KeyError, TypeError, ValueError) as exc:
            errors.append({"frame": number, "reason": str(exc)})
    errors.extend({"frame": number, "reason": "EtherType 0x88B8 without GOOSE dissection."}
                  for number in candidates if number not in observed)
    if not decoded:
        errors.append({"reason": "No GOOSE frames decoded."})
    for requested in args.require_transition:
        if not coverage[requested]:
            errors.append({"reason": f"The capture did not exercise {requested}."})
    verified = args.sequence == "strict" and not errors and bool(previous) and previous.keys() == consecutive_by_stream.keys()
    return {"candidates": len(candidates), "decoded": len(decoded), "streams": len(previous),
            "adjacent_observations": pairs, "observed_discontinuities": gaps, "time_quality_octets": quality,
            "continuous_observed_sequence_verified": verified,
            "coverage": {name: coverage[name] for name in ("tal_checked", "retransmissions", "state_changes", "st_wrap", "sq_wrap")},
            "model_streams_supplied": len(model), "model_streams_observed": len(model_matches),
            "error_count": len(errors), "errors": errors[:30]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="Saved Ethernet PCAPNG or PCAP")
    parser.add_argument("--tshark", default="tshark")
    parser.add_argument("--vlan", choices=("required", "optional"), default="required")
    parser.add_argument("--min-pcp", type=int, choices=range(8), default=4, help="Lab VLAN profile threshold")
    parser.add_argument("--sequence", choices=("strict", "observed"), default="strict",
                        help="Strict is for continuous TX evidence. Observed mode reports gaps without certification.")
    parser.add_argument("--require-transition", action="append", default=[],
                        choices=("state_changes", "st_wrap", "sq_wrap", "retransmissions"),
                        help="Require observable coverage of this transition, repeatable")
    parser.add_argument("--model", type=Path, action="append", default=[], help="Generated publisher JSON, repeatable")
    parser.add_argument("--require-synced", action="store_true")
    parser.add_argument("--allow-simulation", action="store_true")
    parser.add_argument("--allow-ndscom", action="store_true")
    parser.add_argument("--max-frames", type=int, default=25_000)
    args = parser.parse_args()
    if not args.capture.is_file() or args.max_frames < 1:
        parser.error("provide a capture file and a positive frame budget")
    try:
        result = validate(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(bool(result["error_count"]) or
               (args.sequence == "strict" and not result["continuous_observed_sequence_verified"]))


if __name__ == "__main__":
    sys.exit(main())
