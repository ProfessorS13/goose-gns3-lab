"""Send paced, marked Ethernet background from an isolated PRP injector."""

import argparse
from collections import Counter
from contextlib import ExitStack
import errno
import json
from pathlib import Path
import signal
import socket
import struct
import subprocess
from threading import Event
import time

from lab_devices import write_json


SECOND_NS = 1_000_000_000
SAMPLE_NS = 250_000_000
OUTER_ETHERTYPE = 0x8100
ETHERTYPE = 0x88B5
PCP = 4
MARKER = b"GOOSEPRP"
LANE_IDS = {"a": 1, "b": 2}
TAG = struct.pack("!HHH", OUTER_ETHERTYPE, PCP << 13, ETHERTYPE)
PAYLOAD = struct.Struct("!8sBQQ")
RETRYABLE = {errno.EAGAIN, errno.EINTR, errno.ENOBUFS}


def link_identity(interface, expected_alias):
    result = subprocess.check_output(["ip", "-j", "-d", "link", "show", "dev", interface], timeout=5)
    link, = json.loads(result)
    if link.get("linkinfo", {}).get("info_kind") != "veth" or "UP" not in link.get("flags", []):
        raise ValueError(f"{interface}: expected an active injector veth")
    if expected_alias is not None and link.get("ifalias") != expected_alias:
        raise ValueError(f"{interface}: injector ownership does not match")
    return link


def destination(lane):
    return bytes.fromhex("0377505250") + bytes((LANE_IDS[lane],))


def frame_for(lane, source, length):
    data = bytearray(length)
    data[:18] = destination(lane) + source + TAG
    PAYLOAD.pack_into(data, 18, MARKER, LANE_IDS[lane], 0, 0)
    return data


def send_background(args):
    if not hasattr(socket, "AF_PACKET"):
        raise ValueError("Linux AF_PACKET is required")
    link = link_identity(args.interface, args.expected_alias)
    paths = [path for path in (args.ready, args.output, args.samples) if path is not None]
    if len({path.resolve() for path in paths}) != len(paths) or any(path.exists() for path in paths):
        raise ValueError("Background receipt and sample paths must be distinct new files")

    interval_ns = (args.frame_bytes * 8000 + args.rate_mbps - 1) // args.rate_mbps
    bound = (args.interface, 0)
    address = (args.interface, OUTER_ETHERTYPE)
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())

    with ExitStack() as stack:
        samples = stack.enter_context(args.samples.open("x", encoding="utf-8")) if args.samples else None
        wire = stack.enter_context(socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0))
        wire.bind(bound)
        wire.setblocking(False)
        source = bytes.fromhex(link["address"].replace(":", ""))
        if len(source) != 6:
            raise ValueError(f"{args.interface}: invalid Ethernet source address")
        frame = frame_for(args.lane, source, args.frame_bytes)
        metadata = {"lane": args.lane.upper(), "interface": args.interface, "ifindex": link["ifindex"],
                    "source_mac": source.hex(":"), "destination_mac": destination(args.lane).hex(":"),
                    "frame_bytes": args.frame_bytes, "target_l2_mbps": args.rate_mbps, "vid": 0, "pcp": PCP,
                    "ethertype": f"0x{ETHERTYPE:04x}", "clock": "CLOCK_MONOTONIC",
                    "packet_interval_ns": interval_ns, "maximum_duration_seconds": args.duration_seconds}
        start_ns = time.monotonic_ns()
        end_ns = start_ns + args.duration_seconds * SECOND_NS
        write_json(args.ready, {**metadata, "event": "ready", "ready_ns": start_ns})
        next_send = start_ns
        next_sample = start_ns
        first_ns = last_ns = None
        sent = skipped = sequence = 0
        errors = Counter()
        status = "duration_limit"

        def tally(now):
            return {"at_ns": now, "frames_submitted": sent, "bytes_submitted": sent * args.frame_bytes,
                    "skipped_slots": skipped, "send_errors": sum(errors.values())}

        def sample(now):
            if samples:
                print(json.dumps(tally(now), separators=(",", ":")), file=samples, flush=True)

        try:
            while not stop.is_set():
                remaining_ns = min(next_send, end_ns) - time.monotonic_ns()
                if remaining_ns > 0 and stop.wait(remaining_ns / SECOND_NS):
                    break
                now = time.monotonic_ns()
                if now >= end_ns:
                    break
                if now < next_send:
                    continue
                expired = (now - next_send) // interval_ns
                sequence += expired
                skipped += expired
                next_send += (expired + 1) * interval_ns
                PAYLOAD.pack_into(frame, 18, MARKER, LANE_IDS[args.lane], sequence, now)
                sequence += 1
                try:
                    size = wire.sendto(frame, address)
                except OSError as error:
                    errors[errno.errorcode.get(error.errno, str(error.errno))] += 1
                    if error.errno not in RETRYABLE:
                        raise
                else:
                    if size != len(frame):
                        errors["SHORT_SEND"] += 1
                        raise OSError(f"Unexpected raw socket send length {size}")
                    if first_ns is None:
                        first_ns = now
                    last_ns = now
                    sent += 1
                # A late dispatch can skip a slot but cannot burst to recover it.
                if next_send - now < interval_ns // 2:
                    next_send += interval_ns
                    sequence += 1
                    skipped += 1
                if now >= next_sample:
                    sample(now)
                    next_sample = now + SAMPLE_NS
            if stop.is_set():
                status = "stopped"
        except BaseException:
            status = "error"
            raise
        finally:
            stop_ns = time.monotonic_ns()
            sample(stop_ns)
            summary = {**metadata, **tally(stop_ns), "event": "finished", "status": status,
                       "started_ns": start_ns, "stopped_ns": stop_ns, "first_submit_ns": first_ns,
                       "last_submit_ns": last_ns, "send_error_counts": dict(errors),
                       "mean_submitted_l2_mbps": (sent * args.frame_bytes * 8000 / (stop_ns - start_ns)
                                                   if stop_ns > start_ns else None)}
            write_json(args.output, summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--lane", required=True, choices=tuple(LANE_IDS))
    parser.add_argument("--rate-mbps", type=int, default=10)
    parser.add_argument("--frame-bytes", type=int, default=1200)
    parser.add_argument("--duration-seconds", type=int, default=120)
    parser.add_argument("--expected-alias")
    parser.add_argument("--ready", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--samples", type=Path)
    args = parser.parse_args()
    if not 1 <= args.rate_mbps <= 100:
        parser.error("--rate-mbps must be between 1 and 100")
    if not 60 <= args.frame_bytes <= 1518:
        parser.error("--frame-bytes must be between 60 and 1518")
    if args.duration_seconds <= 0:
        parser.error("--duration-seconds must be positive")
    try:
        send_background(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP background source: {error}\n")


if __name__ == "__main__":
    main()
