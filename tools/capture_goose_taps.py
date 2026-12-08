"""Capture GOOSE on validated OVS TAPs without reopening the libpcap handles."""
import argparse
from contextlib import closing, ExitStack
from ctypes import (CDLL, POINTER, Structure, byref, c_char_p, c_int, c_long,
                    c_uint, c_void_p, create_string_buffer, string_at)
from ctypes.util import find_library
import json
from pathlib import Path
import re
import select
import stat
import struct
import subprocess
import sys
import time
from uuid import UUID


GOOSE_FILTER = (
    "ether[12:2] = 0x88b8 or "
    "((ether[12:2] = 0x8100 or ether[12:2] = 0x88a8) and ether[16:2] = 0x88b8) or "
    "((ether[12:2] = 0x8100 or ether[12:2] = 0x88a8) and "
    "(ether[16:2] = 0x8100 or ether[16:2] = 0x88a8) and ether[20:2] = 0x88b8)"
)
MAX_BATCH = 8 * 1024 * 1024
TICK_S = 2
PCAP_BUFFER_TIMEOUT_MS = 25
CAPTURE_DROP_KEYS = ("pcap_buffer", "interface", "batch_limit")


def clock_discontinuity(batch):
    """Check whether disjoint wall-to-monotonic offset bounds differ by over 1 ms."""
    start, end = batch["start_ns"], batch["end_ns"]
    lower_start, upper_start = start - batch["start_mono_ns"], start - batch["start_before_wall_ns"]
    lower_end, upper_end = end - batch["end_mono_ns"], end - batch["before_wall_ns"]
    return max(lower_end - upper_start, lower_start - upper_end) > 1_000_000


class Header(Structure):
    _fields_ = [("sec", c_long), ("nsec", c_long), ("captured", c_uint), ("length", c_uint)]


class Filter(Structure):
    _fields_ = [("length", c_uint), ("code", c_void_p)]


class Stats(Structure):
    _fields_ = [("received", c_uint), ("dropped", c_uint), ("interface_dropped", c_uint)]


def libpcap():
    lib = CDLL(find_library("pcap") or "libpcap.so.0.8")
    lib.pcap_create.argtypes, lib.pcap_create.restype = [c_char_p, c_char_p], c_void_p
    lib.pcap_geterr.argtypes, lib.pcap_geterr.restype = [c_void_p], c_char_p
    for name in ("pcap_set_snaplen", "pcap_set_timeout", "pcap_set_immediate_mode",
                 "pcap_set_buffer_size", "pcap_set_tstamp_precision"):
        getattr(lib, name).argtypes = [c_void_p, c_int]
    for name in ("pcap_activate", "pcap_datalink", "pcap_get_selectable_fd"):
        getattr(lib, name).argtypes = [c_void_p]
    lib.pcap_setnonblock.argtypes = [c_void_p, c_int, c_char_p]
    lib.pcap_compile.argtypes = [c_void_p, POINTER(Filter), c_char_p, c_int, c_uint]
    lib.pcap_setfilter.argtypes = [c_void_p, POINTER(Filter)]
    lib.pcap_freecode.argtypes, lib.pcap_freecode.restype = [POINTER(Filter)], None
    lib.pcap_stats.argtypes = [c_void_p, POINTER(Stats)]
    lib.pcap_next_ex.argtypes = [c_void_p, POINTER(POINTER(Header)), POINTER(c_void_p)]
    lib.pcap_close.argtypes, lib.pcap_close.restype = [c_void_p], None
    return lib


class Tap:
    def __init__(self, lib, name, stack):
        self.name = name
        self.lib = lib
        error = create_string_buffer(256)
        self.handle = lib.pcap_create(name.encode("ascii"), error)
        if not self.handle:
            raise OSError(f"{name}: {error.value.decode(errors='replace')}")
        stack.callback(lib.pcap_close, self.handle)
        self.check(lib.pcap_set_snaplen(self.handle, 65535))
        self.check(lib.pcap_set_buffer_size(self.handle, 8 * 1024 * 1024))
        # Linux can pack multiple frames into each block when immediate mode is off.
        self.check(lib.pcap_set_timeout(self.handle, PCAP_BUFFER_TIMEOUT_MS))
        self.check(lib.pcap_set_immediate_mode(self.handle, 0))
        self.check(lib.pcap_set_tstamp_precision(self.handle, 1))
        self.check(lib.pcap_activate(self.handle))
        if lib.pcap_datalink(self.handle) != 1:
            raise OSError(f"{name}: Ethernet link type required")
        if lib.pcap_setnonblock(self.handle, 1, error) < 0:
            raise OSError(f"{name}: {error.value.decode(errors='replace')}")
        self.fd = lib.pcap_get_selectable_fd(self.handle)
        self.check(self.fd)
        program = Filter()
        self.check(lib.pcap_compile(self.handle, byref(program), GOOSE_FILTER.encode("ascii"), 1, 0xFFFFFFFF))
        try:
            self.check(lib.pcap_setfilter(self.handle, byref(program)))
        finally:
            lib.pcap_freecode(byref(program))
        self.header = POINTER(Header)()
        self.packet = c_void_p()
        self.counter = self.stats()

    def check(self, result):
        if result < 0:
            raise OSError(f"{self.name}: {self.lib.pcap_geterr(self.handle).decode(errors='replace')}")

    def stats(self):
        stats = Stats()
        self.check(self.lib.pcap_stats(self.handle, byref(stats)))
        return stats.dropped, stats.interface_dropped

    def drop_deltas(self):
        current = self.stats()
        delta = tuple((after - before) % (1 << 32) for before, after in zip(self.counter, current))
        self.counter = current
        return delta

    def packets(self):
        # Rotate between inputs so a busy TAP cannot starve the others.
        for _ in range(256):
            result = self.lib.pcap_next_ex(self.handle, byref(self.header), byref(self.packet))
            self.check(result)
            if result == 0:
                break
            header = self.header.contents
            yield header.sec * 10 ** 9 + header.nsec, header.length, string_at(self.packet, header.captured)


def align(body):
    return body + b"\x00" * (-len(body) % 4)


def block(kind, body):
    size = 12 + len(body)
    return struct.pack("<II", kind, size) + body + struct.pack("<I", size)


def option(kind, body):
    return struct.pack("<HH", kind, len(body)) + align(body)


def preamble(names):
    section = block(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1))
    interfaces = [block(1, struct.pack("<HHI", 1, 0, 65535) + option(2, name.encode("ascii")) +
                        option(9, b"\x09") + option(0, b"")) for name in names]
    return section + b"".join(interfaces)


def capture_batches(names):
    lib = libpcap()
    with ExitStack() as stack:
        taps = [Tap(lib, name, stack) for name in names]
        descriptors = {tap.fd: (index, tap) for index, tap in enumerate(taps)}
        initial = preamble(names)
        # Opening earlier TAPs can accumulate drops before all ports are ready.
        setup_drops = [dict(zip(CAPTURE_DROP_KEYS[:2], tap.drop_deltas())) for tap in taps]
        start_before = time.monotonic_ns()
        start_wall = time.time_ns()
        start_mono = time.monotonic_ns()
        period = TICK_S * 10 ** 9
        while True:
            data = bytearray(initial)
            skipped = [0] * len(taps)
            deadline = start_mono + period
            while remaining := max(0, deadline - time.monotonic_ns()):
                ready, _, _ = select.select(list(descriptors), [], [], remaining / 10 ** 9)
                for fd in ready:
                    index, tap = descriptors[fd]
                    for at, length, packet in tap.packets():
                        if len(data) + len(packet) + 36 > MAX_BATCH:
                            skipped[index] += 1
                            continue
                        body = struct.pack("<IIIII", index, at >> 32, at & 0xFFFFFFFF, len(packet), length)
                        data.extend(block(6, body + align(packet)))
            drop_details = [dict(zip(CAPTURE_DROP_KEYS, (*tap.drop_deltas(), skipped[index])))
                            for index, tap in enumerate(taps)]
            drops = [sum(counters.values()) for counters in drop_details]
            before_wall = time.monotonic_ns()
            end_wall = time.time_ns()
            end_mono = time.monotonic_ns()
            elapsed_ns = end_mono - start_mono
            header = {"length": len(data), "start_ns": start_wall, "end_ns": end_wall,
                      "start_before_wall_ns": start_before, "start_mono_ns": start_mono,
                      "end_mono_ns": end_mono, "before_wall_ns": before_wall, "drops": drops,
                      "drop_details": drop_details,
                      "capture_gap": elapsed_ns > period + 1_000_000_000}
            if setup_drops is not None:
                header["setup_drops"] = setup_drops
                setup_drops = None
            header["clock_step"] = clock_discontinuity(header)
            yield header, data
            start_before, start_wall, start_mono = before_wall, end_wall, end_mono


def write_batches(names, output):
    with closing(capture_batches(names)) as batches:
        for header, data in batches:
            output.write(json.dumps(header).encode("ascii") + b"\n")
            output.write(data)
            output.flush()


def write_clock_record(output, event, **data):
    if output is not None:
        output.write(json.dumps({"event": event, **data}) + "\n")
        output.flush()


def write_pcapng(names, output, duration, clock_output=None, stop_file=None):
    prefix = preamble(names)
    output.write(prefix)
    captured = [0] * len(names)
    dropped = [0] * len(names)
    start = end = None
    stop_seen = False
    if clock_output is not None:
        write_clock_record(clock_output, "capture_started", version=1, taps=names,
                           boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                           timens_offsets=Path("/proc/self/timens_offsets").read_text().splitlines())
    with closing(capture_batches(names)) as batches:
        for header, data in batches:
            write_clock_record(clock_output, "capture_batch", **header)
            if header["clock_step"] or header["capture_gap"]:
                raise OSError("Capture interrupted by a VM clock step or scheduling pause")
            if start is None:
                start = header["start_ns"]
                end = start + duration * 10**9 if duration is not None else None
            if not stop_seen and stop_file is not None and stop_file.exists():
                stop_seen = True
                end = header["end_ns"] if end is None else min(end, header["end_ns"])
            dropped = [total + change for total, change in zip(dropped, header["drops"])]
            offset = len(prefix)
            while offset < len(data):
                _, size, index, high, low = struct.unpack_from("<IIIII", data, offset)
                timestamp = (high << 32) | low
                if start <= timestamp and (end is None or timestamp <= end):
                    output.write(data[offset:offset + size])
                    captured[index] += 1
                offset += size
            if end is not None and header["end_ns"] >= end + PCAP_BUFFER_TIMEOUT_MS * 10**6:
                break
    def stamp(ns):
        return struct.pack("<II", ns >> 32, ns & 0xFFFFFFFF)

    for index, (count, loss) in enumerate(zip(captured, dropped)):
        body = struct.pack("<I", index) + stamp(end)
        body += option(1, b"Counters provided by GOOSE Lab libpcap")
        body += option(2, stamp(start)) + option(3, stamp(end))
        body += option(4, struct.pack("<Q", count)) + option(5, struct.pack("<Q", loss))
        output.write(block(5, body + option(0, b"")))
    output.flush()
    write_clock_record(clock_output, "capture_finished", start_ns=start, end_ns=end,
                       captured=captured, dropped=dropped)


def project_bridge_ports(project, primary, extra):
    project = str(UUID(project))
    path = Path(__file__).resolve().parents[1] / "configs" / "projects.d" / f"{project}.json"
    for candidate in (path, *path.parents):
        state = candidate.lstat()
        if stat.S_ISLNK(state.st_mode) or state.st_uid != 0 or state.st_mode & 0o022:
            raise ValueError(f"{candidate}: capture requires an administrator-owned project profile.")
    if not stat.S_ISREG(path.stat().st_mode) or json.loads(path.read_bytes())["bridge"] != primary:
        raise ValueError("The primary bridge is not registered to this project.")
    expected = dict(extra)
    if primary in expected or len(expected) != len(extra):
        raise ValueError("Duplicate OVS bridge in project capture.")
    for bridge, node in expected.items():
        attributes = json.loads(subprocess.check_output(
            ["/usr/bin/ovs-vsctl", "--timeout=4", "--format=json", "--columns=external_ids", "list", "Bridge", bridge],
            text=True, timeout=6))
        [[[kind, items]]] = attributes["data"]
        if kind != "map":
            raise ValueError(f"{bridge}: OVS did not return bridge ownership.")
        owner = dict(items)
        if (owner.get("goose-project"), owner.get("goose-node")) != (project, str(UUID(node))):
            raise ValueError(f"{bridge}: OVS bridge is not registered to this project and node.")
    return (primary, *expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bridge")
    parser.add_argument("taps", nargs="+")
    parser.add_argument("--duration", type=int, help="write a completed PCAPNG for this many seconds")
    parser.add_argument("--stop-file", type=Path, help="finalize the capture when this file appears")
    parser.add_argument("--clock-metadata", action="store_true",
                        help="write clock anchors as JSON Lines to stderr with --duration")
    parser.add_argument("--project", help="registered project UUID for capture across owned bridges")
    parser.add_argument("--additional-bridge", nargs=2, metavar=("BRIDGE", "NODE_UUID"),
                        action="append", default=[])
    args = parser.parse_args()
    if args.clock_metadata and args.duration is None and args.stop_file is None:
        parser.error("--clock-metadata requires --duration or --stop-file")
    if args.duration is not None and not 1 <= args.duration <= 300:
        parser.error("Capture duration must be from 1 to 300 seconds")
    bridges = (args.bridge, *(bridge for bridge, _ in args.additional_bridge))
    if (any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", bridge) for bridge in bridges)
            or len(args.taps) != len(set(args.taps)) or len(args.taps) > 128):
        parser.error("Invalid bridge or TAP list")
    if bool(args.project) != bool(args.additional_bridge):
        parser.error("--project and --additional-bridge are required together")
    try:
        if args.project:
            bridges = project_bridge_ports(args.project, args.bridge, args.additional_bridge)
        ports = {port for bridge in bridges for port in subprocess.check_output(
            ["/usr/bin/ovs-vsctl", "--timeout=4", "list-ports", bridge], text=True, timeout=6).splitlines()}
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    for name in args.taps:
        if not re.fullmatch(r"tap-[a-z0-9][a-z0-9_-]{0,10}", name) or name not in ports:
            parser.error(f"{name}: expected a TAP port of the selected OVS bridge")
        flags = Path("/sys/class/net") / name / "tun_flags"
        if flags.is_file() and int(flags.read_text(), 0) & 3 == 2:
            continue
        try:
            attributes = json.loads(subprocess.check_output(
                ["/usr/bin/ovs-vsctl", "--timeout=4", "--format=json", "--columns=external_ids", "list", "Interface", name],
                text=True, stderr=subprocess.DEVNULL, timeout=6))
            if attributes.get("data") == [[["map", [["goose-capture", "isolated-direct-v1"]]]]]:
                links = json.loads(subprocess.check_output(
                    ["/usr/sbin/ip", "-j", "-d", "link", "show", "dev", name], text=True, timeout=6))
                if len(links) == 1 and links[0].get("linkinfo", {}).get("info_kind") == "veth":
                    continue
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        parser.error(f"{name}: expected a Linux TAP or an explicitly marked isolated OVS veth")
    try:
        if args.duration is None and args.stop_file is None:
            write_batches(args.taps, sys.stdout.buffer)
        else:
            write_pcapng(args.taps, sys.stdout.buffer, args.duration,
                         sys.stderr if args.clock_metadata else None, args.stop_file)
    except BrokenPipeError:
        sys.stdout = open("/dev/null", "w")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
