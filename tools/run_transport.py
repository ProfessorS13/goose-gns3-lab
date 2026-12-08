"""Read the four classic Ethernet PCAPs of a stationary GOOSE measurement.

Integer nanoseconds are retained until presentation. Packet identity excludes the
VLAN tag, so a priority error is visible independently of packet delivery.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
from pathlib import Path
import re
import struct

from run_artifact import evidence

STREAMS = ("kc01.commands", "kc01.process")
ROLES = ("kc", "uso1", "uso2", "uso3")
JOIN_KEY = "APPID + goCbRef + datSet + confRev + t + stNum + sqNum"
PCAP_FORMATS = {
    bytes.fromhex("a1b23c4d"): (">", 1), bytes.fromhex("4d3cb2a1"): ("<", 1),
    bytes.fromhex("a1b2c3d4"): (">", 1000), bytes.fromhex("d4c3b2a1"): ("<", 1000),
}


@dataclass(frozen=True)
class Packet:
    at: int
    stream: str
    key: tuple
    data: bytes
    correct_tag: bool


def tlvs(data):
    pos = 0
    while pos < len(data):
        if pos + 2 > len(data):
            raise ValueError("Incomplete GOOSE BER header")
        tag, size = data[pos:pos+2]
        pos += 2
        if size & 0x80:
            count = size & 0x7f
            if count == 0 or count > 4 or pos + count > len(data):
                raise ValueError("Invalid GOOSE BER length")
            size = int.from_bytes(data[pos:pos+count], "big")
            pos += count
        if pos + size > len(data):
            raise ValueError("Incomplete GOOSE BER value")
        yield tag, data[pos:pos+size]
        pos += size


def decode(at, frame):
    cursor = 12
    while frame[cursor:cursor+2] in (b"\x81\x00", b"\x88\xa8"):
        cursor += 4
    if frame[cursor:cursor+2] != b"\x88\xb8":
        return None
    payload = frame[cursor+2:]
    if len(payload) < 8:
        raise ValueError("Missing GOOSE APPID/length header")
    appid, length = struct.unpack_from(">HH", payload)
    if not 8 <= length <= len(payload):
        raise ValueError("Invalid GOOSE PDU length")
    outer, = tlvs(payload[8:length])
    if outer[0] != 0x61:
        raise ValueError("Invalid IEC 61850 GOOSE PDU tag")
    items = list(tlvs(outer[1]))
    values = dict(items)
    required = {0x80, 0x82, 0x83, 0x84, 0x85, 0x86, 0x88, 0x8a, 0xab}
    if not required <= values.keys() or len(values) != len(items) or len(values[0x84]) != 8:
        raise ValueError("Invalid GOOSE fields")
    stream = values[0x83].decode("ascii")
    if stream not in STREAMS:
        return None
    def number(tag):
        field = values[tag]
        if not 1 <= len(field) <= 5:
            raise ValueError("Invalid unsigned GOOSE field")
        return int.from_bytes(field, "big")
    if sum(1 for _ in tlvs(values[0xab])) != number(0x8a):
        raise ValueError("Incorrect GOOSE DataSet member count")
    key = (appid, values[0x80], values[0x82], number(0x88), values[0x84], number(0x85), number(0x86))
    return Packet(at, stream, key, values[0xab], frame[12:18] == b"\x81\x00\x80\x00\x88\xb8")


def read_pcap(path):
    streams = {stream: [] for stream in STREAMS}
    with path.open("rb") as file:
        header = file.read(24)
        if len(header) != 24 or header[:4] not in PCAP_FORMATS:
            raise ValueError(f"{path.name}: expected classic tcpdump PCAP")
        endian, resolution = PCAP_FORMATS[header[:4]]
        ver1, ver2, _, _, snaplen, link = struct.unpack(endian + "HHiiII", header[4:])
        if (ver1, ver2, link) != (2, 4, 1) or not snaplen:
            raise ValueError(f"{path.name}: expected Ethernet PCAP v2.4")
        while raw := file.read(16):
            if len(raw) != 16:
                raise ValueError("Incomplete PCAP record")
            sec, part, caplen, wirelen = struct.unpack(endian + "IIII", raw)
            if caplen != wirelen or not 14 <= caplen <= min(snaplen, 65535) or part * resolution >= 10**9:
                raise ValueError("Invalid or truncated Ethernet record")
            frame = file.read(caplen)
            if len(frame) != caplen:
                raise ValueError("Incomplete Ethernet frame")
            packet = decode(sec * 10**9 + part * resolution, frame)
            if packet:
                streams[packet.stream].append(packet)
    return streams, resolution


def stats(values):
    keys = ("min", "p50", "p95", "p99", "max")
    if not values:
        return {"n": 0, **dict.fromkeys(keys)}
    values = sorted(values)
    ranks = [values[0], *(values[math.ceil(rank * len(values) / 100) - 1] for rank in (50, 95, 99)), values[-1]]
    return {"n": len(values), **{k: v / 1e6 for k, v in zip(keys, ranks)}}


def pair_summary(source, destination, start, end, stop, drops, covered, usable_clock):
    outgoing = sorted((p for p in source if start <= p.at < end), key=lambda p: p.at)
    arrivals = defaultdict(list)
    for p in destination:
        if start <= p.at < stop:
            arrivals[p.key].append(p)
    source_counts = Counter(p.key for p in source)
    source_times = Counter(p.at for p in outgoing)
    unexpected = {"tx": sum(not p.correct_tag for p in outgoing), "rx": 0}
    rx_only = sum(p.at < end for key, rx in arrivals.items() if key not in source_counts for p in rx)
    extra = lost = ambiguous = censored = matched = 0
    delays, jitter = [], []
    previous = None
    # A missing capture observation is not evidence that the network lost the frame.
    complete = covered and not any(drops.values())
    for tx in outgoing:
        rx = arrivals.get(tx.key, ())
        if source_counts[tx.key] != 1 or any(p.at < tx.at or p.data != tx.data for p in rx):
            ambiguous += 1
            previous = None
            continue
        if not rx:
            if complete:
                lost += 1
            else:
                censored += 1
            previous = None
            continue
        unexpected["rx"] += sum(not p.correct_tag for p in rx)
        matched += 1
        extra += len(rx) - 1
        delay = min(p.at for p in rx) - tx.at
        if usable_clock:
            delays.append(delay)
            # Do not bridge a missing publisher observation, a new configuration
            # or a sequence epoch reset when computing inter-packet variation.
            if previous is not None:
                key, prior_delay = previous
                if key[:-1] == tx.key[:-1] and tx.key[-1] == key[-1] + 1 and source_times[tx.at] == 1:
                    jitter.append(abs(delay - prior_delay))
            previous = (tx.key, delay) if source_times[tx.at] == 1 else None
    return {"tx": len(outgoing), "matched": matched, "lost": lost, "ambiguous": ambiguous, "censored": censored,
            "duplicates": extra, "rx_only": rx_only, "unexpected_tag": unexpected,
            "kernel_capture_drops": drops, "coverage": "complete" if complete else "incomplete",
            "latency_ms": stats(delays), "jitter_ms": stats(jitter), "event_reaction": None,
            "delivered_by_ms": {str(limit): sum(d <= limit * 10**6 for d in delays) if usable_clock else None
                                for limit in (3, 10, 20, 100)}}


def analyze_transport(directory, start_ns, end_ns, tail_ns, *, clock, capture_bounds):
    """start/end are Linux PCAP epoch ns; capture_bounds contain monotonic ns."""
    directory = Path(directory)
    if start_ns >= end_ns or tail_ns < 0:
        raise ValueError("Invalid capture window")
    anchors = clock["offset_brackets"]
    if len(anchors) < 2:
        raise ValueError("Missing realtime/monotonic clock brackets")
    first, last = anchors[0], anchors[-1]
    wall0, wall1 = int(first["realtime_ns"]), int(last["realtime_ns"])
    mono0, mono1 = int(first["mono_ns"]), int(last["mono_ns"])
    if mono1 <= mono0 or wall1 <= wall0:
        raise ValueError("Non-increasing clock bracket")
    def mono(epoch):
        return mono0 + (epoch - wall0) * (mono1 - mono0) // (wall1 - wall0)
    begin, finish = mono(start_ns), mono(end_ns + tail_ns)
    traces, bounds, files = {}, {}, []
    for role in ROLES:
        pcap = directory / (role + ".pcap")
        log = pcap.with_suffix(".stderr")
        counters = re.findall(r"^(\d+) packets? dropped by kernel\s*$", log.read_text(encoding="utf-8"), re.MULTILINE)
        if len(counters) != 1:
            raise ValueError(f"Missing tcpdump drop counter on {role}")
        traces[role], resolution = read_pcap(pcap)
        if clock["precision_ns"] < resolution:
            raise ValueError(f"{role}: reported clock precision exceeds PCAP precision")
        bounds[role] = dict(capture_bounds[role])
        drops = int(counters[0])
        if bounds[role].get("capture_drops") not in (drops, None):
            raise ValueError(f"{role}: conflicting capture-drop counters")
        bounds[role]["capture_drops"] = drops
        files.extend(evidence(p, directory) for p in (pcap, log))
    def covers(role, until):
        b = bounds[role]
        return (b["start_mono_ns"] is not None and b["end_mono_ns"] is not None
                and int(b["start_mono_ns"]) <= begin and int(b["end_mono_ns"]) >= until)
    pairs = {}
    for i, role in enumerate(ROLES[1:], 1):
        for stream in STREAMS:
            name = f"uso-{i:02}/{stream}"
            drops = {"tx": bounds["kc"]["capture_drops"], "rx": bounds[role]["capture_drops"]}
            pairs[name] = pair_summary(traces["kc"][stream], traces[role][stream], start_ns, end_ns, end_ns + tail_ns,
                                       drops, covers("kc", mono(end_ns)) and covers(role, finish), clock["suitable_for_latency"])
    observed = [name for name, pair in pairs.items() if pair["latency_ms"]["n"]]
    return {"clock": clock, "clock_source": clock["source"], "join_key": JOIN_KEY, "background_join_key": "seq64",
            "epoch_policy": "Separate configuration revisions and GOOSE timestamps; ambiguous keys excluded.",
            "quantile_method": "nearest_rank", "jitter_method": "abs_consecutive_delay_difference", "evidence": files,
            "pairs": pairs, "rx_followup_ms": tail_ns / 1e6, "capture_bounds": bounds, "planned_events": [],
            "worst_p99_pair": max(observed, key=lambda n: pairs[n]["latency_ms"]["p99"], default=None)}
