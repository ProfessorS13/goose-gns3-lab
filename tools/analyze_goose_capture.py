"""Measure GOOSE observation between TAPs in one completed dumpcap PCAPNG."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import file_digest
import json
from pathlib import Path
import re
import struct
import subprocess


FIELDS = (
    "frame.interface_id", "frame.time_epoch", "frame.cap_len", "frame.len",
    "eth.src", "eth.dst", "goose.appid", "goose.gocbRef", "goose.datSet",
    "goose.confRev", "goose.t", "goose.stNum", "goose.sqNum", "_ws.malformed",
)


def options(data, endian):
    result = {}
    offset = 0
    while offset + 4 <= len(data):
        code, size = struct.unpack_from(endian + "HH", data, offset)
        offset += 4
        if code == 0:
            break
        if offset + size > len(data):
            raise ValueError("Некорректная опция PCAPNG.")
        result[code] = data[offset:offset + size]
        offset += (size + 3) & ~3
    return result


def capture_metadata(source, size):
    """Read interface names and dumpcap statistics without loading packet blocks."""
    endian = None
    interfaces = []
    while source.tell() < size:
        offset = source.tell()
        header = source.read(8)
        if len(header) != 8:
            raise ValueError("Неполный заголовок PCAPNG.")
        if header[:4] == b"\x0a\x0d\x0d\x0a":
            if endian is not None:
                raise ValueError("Для сравнения нужен PCAPNG с одной секцией.")
            endian = {b"\x4d\x3c\x2b\x1a": "<", b"\x1a\x2b\x3c\x4d": ">"}.get(source.read(4))
        if endian is None:
            raise ValueError("Ожидается PCAPNG dumpcap.")
        block, length = struct.unpack(endian + "II", header)
        if length < 12 or length % 4 or offset + length > size:
            raise ValueError("Неполный или повреждённый блок PCAPNG.")
        if block in (1, 5):
            minimum = 20 if block == 1 else 24
            if not minimum <= length <= 1_048_576:
                raise ValueError("Некорректный блок интерфейса PCAPNG.")
            body = source.read(length - 12)
            if block == 1:
                opts = options(body[8:], endian)
                interfaces.append({"name": opts.get(2, b"").decode("utf8"), "start_ns": None,
                                   "end_ns": None, "dropped": None, "received": None})
            else:
                index, = struct.unpack_from(endian + "I", body)
                if index >= len(interfaces):
                    raise ValueError("Статистика ссылается на неизвестный интерфейс.")
                item = interfaces[index]
                opts = options(body[12:], endian)
                # dumpcap writes ISB start/end in microseconds even with nanosecond packets.
                unit = {b"Counters provided by dumpcap": 1000,
                        b"Counters provided by GOOSE Lab libpcap": 1}.get(opts.get(1))
                if unit:
                    for code, name in ((2, "start_ns"), (3, "end_ns")):
                        if len(opts.get(code, b"")) == 8:
                            high, low = struct.unpack(endian + "II", opts[code])
                            item[name] = ((high << 32) | low) * unit
                    for code, name in ((4, "received"), (5, "dropped")):
                        if len(opts.get(code, b"")) == 8:
                            counter, = struct.unpack(endian + "Q", opts[code])
                            item[name] = counter if counter != (1 << 64) - 1 else None
        source.seek(offset + length - 4)
        if struct.unpack(endian + "I", source.read(4))[0] != length:
            raise ValueError("Неверная завершающая длина блока PCAPNG.")
    return interfaces


def frame_groups(source, interfaces, indexes, macs, timeout, frame_numbers=None):
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    undecoded = defaultdict(int)
    command = ["tshark", "-n", "-r", "-", "-Y", "goose || eth.type == 0x88b8 || vlan.etype == 0x88b8", "-T", "fields", "-E", "occurrence=f"]
    command.extend(arg for field in FIELDS for arg in ("-e", field))
    if frame_numbers is not None:
        command.extend(("-e", "frame.number"))
    decoded = subprocess.run(command, stdin=source, capture_output=True, text=True,
                             encoding="utf8", timeout=timeout)
    if decoded.returncode:
        raise ValueError("TShark не смог разобрать PCAPNG.")
    for line in decoded.stdout.splitlines():
        row = line.split("\t")
        number = int(row.pop()) if frame_numbers is not None else None
        index = int(row[0]) if row[0].isdigit() else -1
        mac = row[4].lower() if len(row) >= 5 else ""
        if index not in indexes or (mac and macs is not None and mac not in macs):
            continue
        if len(row) != len(FIELDS) or row[2] != row[3] or not all(row[:-1]) or row[-1]:
            undecoded[index] += 1
            continue
        at = int(Decimal(row[1]) * 10 ** 9)
        stream = (mac, row[5].lower(), f"0x{int(row[6], 0):04x}", *row[7:10])
        tap, key = interfaces[index]["name"], tuple(row[10:-1])
        groups[stream][tap][key].append(at)
        if frame_numbers is not None:
            frame_numbers.setdefault((stream, tap, key, at), []).append(number)
    return groups, undecoded


def percentiles(samples, ranks):
    ordered = sorted(samples)
    return {f"p{rank}_us": ordered[(rank * len(ordered) + 99) // 100 - 1] / 1000
            if ordered else None for rank in ranks}


def compare(sent, received, start, end, wait, *, matches=None, source_start=None, source_end=None,
            send_end=None, evidence=None):
    source_start = start if source_start is None else source_start
    source_end = end if source_end is None else source_end
    last_eligible = end - wait
    eligible = []
    ambiguous_source = excluded = duplicates = negative = 0
    rx_count = ambiguous_rx = missing_source = incomplete_coverage = excluded_source = 0

    for key in sent.keys() | received.keys():
        inputs = sorted(at for at in sent.get(key, ()) if source_start <= at <= source_end)
        first = bisect_left(inputs, start)
        stop = bisect_right(inputs, end) if send_end is None else bisect_left(inputs, send_end)
        last = max(first, min(stop, bisect_right(inputs, last_eligible)))
        excluded += max(0, stop - last)
        if send_end is not None and first >= last:
            continue
        arrivals = {}
        competing = set()
        for rx in sorted(at for at in received.get(key, ()) if start <= at <= end):
            rx_count += 1
            right = bisect_right(inputs, rx)
            if right == 0:
                if max(right, first) < min(last, bisect_right(inputs, rx + wait)):
                    negative += 1
                if rx - wait < source_start or rx > source_end:
                    incomplete_coverage += 1
                else:
                    missing_source += 1
            elif right > 1:
                # Identical send evidence cannot distinguish a delayed copy from a newer send.
                ambiguous_rx += 1
                competing.update(range(first, min(right, last)))
            elif not first <= 0 < last:
                excluded_source += 1
            elif 0 in arrivals:
                duplicates += 1
            else:
                arrivals[0] = rx
        ambiguous_source += len(competing)
        eligible.extend((inputs[index], key, arrivals.get(index)) for index in range(first, last))

    delays, variation = [], []
    reordered = 0
    on_time = 0
    source_times = Counter(at for at, _, _ in eligible)
    latest_arrival = previous = None
    for at, key, arrival in sorted(eligible, key=lambda frame: (frame[0], frame[1])):
        if evidence is not None:
            evidence.append((key, at, arrival))
        if arrival is None:
            previous = None
            continue
        if matches is not None:
            matches.append((key, arrival))
        delay = arrival - at
        on_time += delay <= wait
        ordered = source_times[at] == 1
        if ordered:
            reordered += latest_arrival is not None and arrival < latest_arrival
            latest_arrival = arrival if latest_arrival is None else max(latest_arrival, arrival)
            if previous is not None:
                variation.append(abs(delay - previous))
        delays.append(delay)
        previous = delay if ordered else None

    return {"eligible": len(eligible), "observed": on_time, "not_observed": len(eligible) - on_time,
            "receiver_after_deadline": len(delays) - on_time, "receiver_unseen": len(eligible) - len(delays),
            "source_frames": len(eligible) + excluded, "excluded_at_edges": excluded, "ambiguous_source_frames": ambiguous_source,
            "receiver_frames": rx_count, "receiver_duplicates": duplicates, "receiver_reordered": reordered,
            "receiver_ambiguous": ambiguous_rx, "receiver_without_source": missing_source,
            "receiver_incomplete_source_coverage": incomplete_coverage,
            "receiver_for_excluded_source": excluded_source, "negative_timestamp_matches": negative,
            "delay": {"samples": len(delays), "max_us": max(delays) / 1000 if delays else None,
                      **percentiles(delays, (50, 95, 99))},
            "jitter_abs": {"samples": len(variation), **percentiles(variation, (95,))}}


def read_observations(capture, taps, macs, *, include_hash=False, timeout=None, frame_numbers=None):
    with capture.open("rb", buffering=0) as source:
        digest = file_digest(source, "sha256").hexdigest() if include_hash else None
        source.seek(0)
        interfaces = capture_metadata(source, capture.stat().st_size)
        by_name = {}
        for name in taps:
            matches = [i for i, item in enumerate(interfaces) if item["name"] == name]
            if len(matches) != 1:
                raise ValueError(f"{name}: в захвате должен быть ровно один интерфейс с таким именем.")
            by_name[name] = matches[0]
        source.seek(0)
        groups, rejected = frame_groups(source, interfaces, set(by_name.values()), macs, timeout, frame_numbers)
    metadata = {name: dict(interfaces[index], undecoded_goose=rejected[index])
                for name, index in by_name.items()}
    return digest, metadata, groups


def observation_window(source, target, wait_ms):
    starts = [source["start_ns"], target["start_ns"]]
    ends = [source["end_ns"], target["end_ns"]]
    start = max(starts) if None not in starts else None
    end = min(ends) if None not in ends else None
    available = start is not None and end is not None and end - start >= wait_ms * 1_000_000
    clean = all(item["dropped"] == 0 and not item["undecoded_goose"] for item in (source, target))
    return {"start_ns": start, "end_ns": end, "window_available": available, "capture_counters_clean": clean,
            "source_start_ns": source.get("observed_start_ns", source["start_ns"]),
            "source_end_ns": source["end_ns"]}


def measure_stream(by_tap, publisher, subscriber, window, wait_ms, *, matches=None, evidence=None):
    if not window["window_available"]:
        return None
    row = compare(by_tap.get(publisher, {}), by_tap.get(subscriber, {}),
                  window["start_ns"], window["end_ns"], wait_ms * 1_000_000, matches=matches,
                  source_start=window.get("source_start_ns"), source_end=window.get("source_end_ns"),
                  send_end=window.get("send_end_ns"), evidence=evidence)
    reasons = []
    if not window["capture_counters_clean"]:
        reasons.append("capture_counters")
    for field in ("receiver_without_source", "receiver_ambiguous", "negative_timestamp_matches"):
        if row[field]:
            reasons.append(field)
    valid = not reasons
    row["quality_ok"] = valid
    row["quality_reasons"] = reasons
    row["delivery_ratio"] = row["observed"] / row["eligible"] if valid and row["eligible"] else None
    if not valid:
        row["delay"] = row["jitter_abs"] = None
    return row


def analyze(capture, publisher, subscribers, mac, wait_ms):
    digest, metadata, groups = read_observations(capture, [publisher, *subscribers], {mac}, include_hash=True)
    pairs = []
    for subscriber in subscribers:
        window = observation_window(metadata[publisher], metadata[subscriber], wait_ms)
        streams = []
        for stream, by_tap in sorted(groups.items()):
            if not (by_tap.get(publisher) or by_tap.get(subscriber)):
                continue
            row = measure_stream(by_tap, publisher, subscriber, window, wait_ms)
            if row is not None:
                streams.append(dict(zip(("eth_src", "eth_dst", "appid", "gocb_ref", "dataset", "conf_rev"),
                                        stream), **row))
        pairs.append({"subscriber_tap": subscriber, **window, "streams": streams})
    return {"format": "goose-tap-delivery/v1", "pcapng_sha256": digest, "publisher_tap": publisher,
            "source_mac": mac, "wait_ms": wait_ms, "pairs": pairs, "interfaces": metadata}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--publisher-tap", required=True)
    parser.add_argument("--subscriber-tap", action="append", required=True)
    parser.add_argument("--source-mac", required=True)
    parser.add_argument("--wait-ms", type=int, default=100)
    args = parser.parse_args()
    names = [args.publisher_tap, *args.subscriber_tap]
    if len(names) != len(set(names)) or args.wait_ms <= 0:
        parser.error("Нужны разные интерфейсы и положительное время ожидания.")
    mac = args.source_mac.lower()
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        parser.error("Укажите MAC издателя в формате aa:bb:cc:dd:ee:ff.")
    try:
        result = analyze(args.capture, args.publisher_tap, args.subscriber_tap, mac, args.wait_ms)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
