"""Run an isolated Linux Ethernet probe for single-link, PRP or HSR delivery."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from uuid import uuid4


NS = 1_000_000_000
PERIOD_NS = 50_000_000
PHASE_NS = 2 * NS
GUARD_NS = 150_000_000
MIN_PROBES = 10
MARKER = b"GOOSE-LAB-PROBE"
DESTINATION = bytes.fromhex("010ccd0100ee")
SUPERVISION = bytes.fromhex("01154e0001")
ETHERTYPE = 0x88B5
LOGICAL = "red0"
BOOT = Path("/proc/sys/kernel/random/boot_id")
TIME_NAMESPACE = Path("/proc/self/ns/time")
WIRES = {
    "single": (("pub", "a", "sub", "a"),),
    "prp": (("pub", "a", "sub", "a"), ("pub", "b", "sub", "b")),
    "hsr": (("pub", "a", "sub", "a"), ("pub", "b", "mid", "a"), ("mid", "b", "sub", "b")),
}
OVS_CASES = {
    "cascade": {
        "layout": "publisher → OVS1 → dedicated ISL → OVS2 → receiver",
        "capture": ["publisher edge", "ISL at OVS1", "ISL at OVS2", "subscriber edge"],
        "faults": ["stable reference", "ISL carrier down", "restore + confirm forwarding"],
        "verify": ["same TX across points", "confirmed limits and queues on both ends", "counter and capture gaps"],
    },
    "rstp": {
        "layout": "three separate OVS bridges in a ring with RSTP enabled",
        "capture": ["publisher edge", "subscriber edge", "each ISL end with BPDU"],
        "faults": ["stable tree", "one forwarding ISL carrier down", "restore the ISL"],
        "verify": ["bridge and port rstp_status before and after", "confirmed alternate path", "same traffic during fault"],
    },
    "lacp": {
        "layout": "two OVS bridges connected by a two-member bond on each side",
        "capture": ["publisher edge", "subscriber edge", "each bond member at both endpoints with LACPDU"],
        "faults": ["stable LACP", "carrier down on member A", "restore A", "carrier down on member B", "restore B"],
        "verify": ["LACP state on both peers", "member and bond states", "active member and delivery gap"],
    },
}


def emit(output, data):
    print(json.dumps(data, separators=(",", ":")), file=output, flush=True)


def ip(*args):
    command = ("ip", *args)
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8)
    if result.returncode:
        raise ValueError(f"{' '.join(command)}: {result.stderr.strip() or result.returncode}")
    return result.stdout


def layout(case):
    if case in OVS_CASES:
        return {"mode": "separate_ovs_lab", **OVS_CASES[case]}
    return {"mode": "linux_netns", "links": WIRES[case],
            "faults": [name for name, *_ in phases(case)],
            "logical_interface": "a" if case == "single" else LOGICAL,
            "capture": ["sub:a", "sub:b", "sub:red0"] if case != "single" else ["sub:a"]}


def phases(case):
    if case == "single":
        return [("healthy", None, None, ("a",)), ("fail_a", "a", "down", ()),
                ("restore_a", "a", "up", ("a",))]
    return [("healthy", None, None, ("a", "b")), ("fail_a", "a", "down", ("b",)),
            ("restore_a", "a", "up", ("a", "b")), ("fail_b", "b", "down", ("a",)),
            ("restore_b", "b", "up", ("a", "b"))]


def clock_identity():
    return {"clock": "CLOCK_MONOTONIC", "boot_id": BOOT.read_text().strip(), "time_namespace": os.readlink(TIME_NAMESPACE)}


def observe(case, output):
    interfaces = {"a"} if case == "single" else {"a", "b", LOGICAL}
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as packet:
        emit(output, {"event": "ready", **clock_identity()})
        while True:
            ready, _, _ = select.select([0, packet], [], [])
            if 0 in ready:  # The parent closes the pipe at the end of observation.
                break
            frame, address = packet.recvfrom(4096)
            timestamp = time.monotonic_ns()
            if address[0] not in interfaces or address[2] == socket.PACKET_OUTGOING:
                continue
            if frame[:5] == SUPERVISION and frame[12:14] in (b"\x88\xfb", b"\x89\x2f"):
                emit(output, {"event": "supervision", "interface": address[0], "at_ns": timestamp,
                              "source_mac": frame[6:12].hex(), "frame_hex": frame.hex()})
            elif (decoded := decode_frame(frame)) is not None:
                emit(output, {"event": "rx", "interface": address[0], "at_ns": timestamp, **decoded})
        packets, drops = struct.unpack("=II", packet.getsockopt(263, 6, 8))  # SOL_PACKET/PACKET_STATISTICS
        emit(output, {"event": "closed", "socket_packets": packets, "socket_drops": drops})


def make_frame(mac, number):
    return (DESTINATION + mac + struct.pack("!H", ETHERTYPE) + MARKER + struct.pack("!I", number)).ljust(60, b"\0")


def decode_frame(frame):
    if len(frame) < 60 or frame[:6] != DESTINATION:
        return None
    outer, = struct.unpack_from("!H", frame, 12)
    offset, encoding, sequence, path = 14, "plain", None, None
    if outer == 0x892F:
        field, sequence, original = struct.unpack_from("!HHH", frame, offset)
        if original != ETHERTYPE:
            return None
        offset, encoding, path = 20, "hsr", field >> 12
    elif outer == ETHERTYPE:
        candidate, field, suffix = struct.unpack_from("!HHH", frame, len(frame) - 6)
        if suffix == 0x88FB:
            encoding, sequence, path = "prp", candidate, field >> 12
    else:
        return None
    if frame[offset:offset + len(MARKER)] != MARKER:
        return None
    number, = struct.unpack_from("!I", frame, offset + len(MARKER))
    return {"number": number, "encoding": encoding, "wire_sequence": sequence, "path": path,
            "length": len(frame), "frame_hex": frame.hex()}


def send(interface, mac, begin, phase_count, output):
    count = phase_count * PHASE_NS // PERIOD_NS
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETHERTYPE)) as packet:
        packet.bind((interface, ETHERTYPE))
        emit(output, {"event": "ready", **clock_identity()})
        for number in range(count):
            target = begin + number * PERIOD_NS
            wait_until(target)
            stamp = time.monotonic_ns()
            if stamp >= target + PERIOD_NS:
                emit(output, {"event": "missed_schedule", "number": number, "at_ns": stamp, "scheduled_ns": target})
                continue
            try:
                size = packet.send(make_frame(mac, number))
            except OSError as error:
                emit(output, {"event": "tx_error", "number": number, "at_ns": stamp, "error": str(error)})
            else:
                emit(output, {"event": "tx", "number": number, "at_ns": stamp,
                              "completed_ns": time.monotonic_ns(), "bytes": size})


def wait_until(deadline):
    while (left := deadline - time.monotonic_ns()) > 0:
        time.sleep(left / NS)


def read_events(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


def start_process(stack, namespace, arguments, output):
    logfile = stack.enter_context(output.open("w", encoding="utf-8"))
    errors = stack.enter_context(output.with_suffix(".stderr.txt").open("w", encoding="utf-8"))
    command = ("ip", "netns", "exec", namespace, sys.executable, "-B", str(Path(__file__).resolve()), *arguments)
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=logfile, stderr=errors)
    stack.callback(stop_process, process)
    stack.callback(process.stdin.close)
    return process


def wait_ready(process, target, expected):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and process.poll() is None:
        with target.open(encoding="utf-8") as stream:
            first = stream.readline()
        if first.endswith("\n"):
            if json.loads(first) != {"event": "ready", **expected}:
                raise ValueError("Часы процесса наблюдения находятся вне общего домена.")
            return
        time.sleep(0.03)
    raise ValueError(f"Процесс наблюдения не готов. Смотрите {target.with_suffix('.stderr.txt').name}.")


def cleanup_namespaces(created, errors):
    for role, namespace in reversed(list(created.items())):
        try:
            ip("netns", "delete", namespace)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append({"namespace": namespace, "role": role, "reason": str(error)})


def wait_supervision(process, path, source_mac):
    deadline = time.monotonic() + 7
    selected = {}
    with path.open(encoding="utf-8") as events:
        while time.monotonic() < deadline and process.poll() is None:
            offset = events.tell()
            line = events.readline()
            if not line.endswith("\n"):
                events.seek(offset)
                time.sleep(0.04)
                continue
            row = json.loads(line)
            if (row["event"] == "supervision" and row["interface"] in ("a", "b")
                    and row["source_mac"] in source_mac):
                selected[row["interface"]] = row["at_ns"]
                if len(selected) == 2:
                    return {lane: str(stamp) for lane, stamp in selected.items()}
    raise ValueError("До начала пробы не подтверждены кадры supervision издателя на обоих путях.")


def build_layout(case, created):
    roles = ("pub", "sub", "mid") if case == "hsr" else ("pub", "sub")
    prefix = f"goose-red-{uuid4().hex[:10]}"
    for role in roles:
        namespace = f"{prefix}-{role}"
        ip("netns", "add", namespace)
        created[role] = namespace
    for left, local, right, remote in WIRES[case]:
        ip("-n", created[left], "link", "add", "name", local, "type", "veth", "peer", "name", remote, "netns", created[right])
        for role, port in ((left, local), (right, remote)):
            ip("-n", created[role], "link", "set", "dev", port, "up")
    if case != "single":
        protocol = ("proto", "1") if case == "prp" else ("proto", "0", "version", "1")
        for namespace in created.values():
            ip("-n", namespace, "link", "add", "name", LOGICAL, "type", "hsr", "slave1", "a", "slave2", "b", *protocol)
            ip("-n", namespace, "link", "set", "dev", LOGICAL, "up")


def snapshot(created):
    return {role: json.loads(ip("-n", namespace, "-j", "-d", "-s", "link", "show"))
            for role, namespace in created.items()}


def carrier(ports, name):
    row = next((row for row in ports if row.get("ifname") == name), None)
    if row is None:
        return None
    return "LOWER_UP" in row.get("flags", ())


def score_phase(case, phase, bounds, expected_lanes, tx, rx, capture_clean):
    first, last = bounds
    selected = [row for row in tx if row["event"] in {"tx", "tx_error"}
                and first <= row["at_ns"] < last and row.get("completed_ns", row["at_ns"]) < last]
    skipped = sum(row["event"] == "missed_schedule" and first <= row["scheduled_ns"] < last for row in tx)
    result = Counter()
    redundant = case != "single"
    for row in selected:
        received = rx.get(row["number"], [])
        logical = [r for r in received if r["interface"] == LOGICAL] if redundant else received
        logical = [r for r in logical if r["encoding"] == "plain"]
        result["logical_unique"] += bool(logical)
        result["logical_duplicates"] += max(0, len(logical) - 1)
        actual_lanes = {r["interface"] for r in received if r["interface"] in ("a", "b")}
        result["wire_a"] += "a" in actual_lanes
        result["wire_b"] += "b" in actual_lanes
        result["wire_both"] += actual_lanes == {"a", "b"}
        physical = [r for r in received if r["interface"] in actual_lanes]
        encoded = (all(r["encoding"] == case for r in physical) if redundant
                   else all(r["encoding"] == "plain" for r in physical))
        if redundant and len(actual_lanes) == 2:
            encoded = encoded and len({r["wire_sequence"] for r in physical}) == 1
        if case == "prp":
            encoded = encoded and all(r["path"] == (10 if r["interface"] == "a" else 11) for r in physical)
        result["valid"] += (actual_lanes == set(expected_lanes) and len(logical) == bool(expected_lanes)
                            and encoded and (row["event"] == "tx" or not expected_lanes))
    status = ("unverified" if not capture_clean or skipped or len(selected) < MIN_PROBES else
              "passed" if result["valid"] == len(selected) else "failed")
    fields = ("logical_unique", "logical_duplicates", "wire_a", "wire_b", "wire_both")
    return {"phase": phase, "status": status, "window_mono_ns": [str(first), str(last)],
            "eligible_probes": len(selected), "expected_wire": list(expected_lanes), "missed_schedule": skipped,
            "successful_tx": sum(row["event"] == "tx" for row in selected),
            **{key: result[key] for key in fields}}


def receive_gaps(case, events, tx, observed, capture_clean):
    logical = "a" if case == "single" else LOGICAL
    arrivals = [row for row in observed if row.get("interface") == logical and row.get("encoding") == "plain"]
    sent = {row["number"]: row["at_ns"] for row in tx if row["event"] == "tx"}
    gaps = []
    for event in events:
        if not event["phase"].startswith("fail_"):
            continue
        lower, upper = map(int, event["change_bounds_mono_ns"])
        before = max((row["at_ns"] for row in arrivals if row["at_ns"] < lower), default=None) if capture_clean else None
        after = min((row["at_ns"] for row in arrivals if sent.get(row["number"], 0) >= upper
                     and row["at_ns"] >= upper), default=None) if capture_clean else None
        gaps.append({"phase": event["phase"], "last_rx_before_mono_ns": str(before) if before is not None else None,
                     "first_rx_of_post_fault_tx_mono_ns": str(after) if after is not None else None,
                     "logical_rx_gap_ns": after - before if before is not None and after is not None else None})
    return gaps


def run(case, directory, report):
    created = {}
    tx_path, rx_path = directory / "tx.jsonl", directory / "rx.jsonl"
    report["clock"] = clock_identity()
    try:
        build_layout(case, created)
        report["namespaces"] = dict(created)
        initial = snapshot(created)
        logical = layout(case)["logical_interface"]
        source = next(row["address"] for row in initial["pub"] if row["ifname"] == logical)
        report["initial_links"] = initial
        steps = phases(case)
        with ExitStack() as stack:
            observer = start_process(stack, created["sub"], ("--_observe", case), rx_path)
            wait_ready(observer, rx_path, report["clock"])
            if case != "single":
                addresses = {row["address"].replace(":", "") for row in initial["pub"] if row["ifname"] in ("a", "b", logical)}
                report["initial_supervision_mono_ns"] = wait_supervision(observer, rx_path, addresses)
            begin = time.monotonic_ns() + NS
            producer = start_process(stack, created["pub"], (
                "--_send", logical, source, str(begin), str(len(steps))), tx_path)
            wait_ready(producer, tx_path, report["clock"])
            for index, (name, port, state, lanes) in enumerate(steps):
                target = begin + index * PHASE_NS
                if port:
                    wait_until(target)
                before = time.monotonic_ns()
                if port:
                    ip("-n", created["pub"], "link", "set", "dev", port, state)
                after = time.monotonic_ns()
                peer_role, peer_port = ("mid", "a") if case == "hsr" and port == "b" else ("sub", port)
                deadline = time.monotonic() + 0.5
                while True:
                    links = snapshot(created)
                    if not port or carrier(links[peer_role], peer_port) == (state == "up"):
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError(f"Не подтверждён carrier в фазе {name}.")
                    time.sleep(0.02)
                report["events"].append({"phase": name, "target_mono_ns": str(target),
                                         "change_bounds_mono_ns": [str(before), str(after)],
                                         "carrier_observed_mono_ns": str(time.monotonic_ns()), "links": links})
            if producer.wait(timeout=4):
                raise ValueError("Процесс отправки завершился с ошибкой.")
            wait_until(begin + len(steps) * PHASE_NS + 2 * GUARD_NS)
            observer.stdin.close()
            if observer.wait(timeout=4):
                raise ValueError("Процесс наблюдения завершился с ошибкой.")
        tx, observed = read_events(tx_path), read_events(rx_path)
        closed = observed[-1]
        clean = closed.get("event") == "closed" and closed.get("socket_drops") == 0
        by_number = defaultdict(list)
        for event in observed:
            if event["event"] == "rx":
                by_number[event["number"]].append(event)
        report["capture"] = closed
        report["rx_gaps"] = receive_gaps(case, report["events"], tx, observed, clean)
        report["missed_schedule"] = sum(row["event"] == "missed_schedule" for row in tx)
        for index, ((name, _, _, lanes), event) in enumerate(zip(steps, report["events"])):
            event_end = int(event["carrier_observed_mono_ns"])
            next_start = (int(report["events"][index + 1]["change_bounds_mono_ns"][0])
                          if index + 1 < len(steps) else begin + len(steps) * PHASE_NS)
            bounds = (max(int(event["target_mono_ns"]), event_end) + GUARD_NS, next_start - GUARD_NS)
            report["phases"].append(score_phase(case, name, bounds, lanes, tx, by_number, clean))
        statuses = {row["status"] for row in report["phases"]}
        report["status"] = "failed" if "failed" in statuses else "passed" if statuses == {"passed"} else "unverified"
    finally:
        cleanup_namespaces(created, report["cleanup_errors"])
        if report["cleanup_errors"]:
            report["status"] = "unverified"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=tuple(WIRES) + tuple(OVS_CASES))
    parser.add_argument("--run", action="store_true", help="confirm creating and exercising private Linux namespaces")
    parser.add_argument("--output", type=Path, help="new evidence directory (Linux --run only)")
    parser.add_argument("--capabilities", action="store_true", help="read-only host capability check")
    parser.add_argument("--_observe", choices=tuple(WIRES), help=argparse.SUPPRESS)
    parser.add_argument("--_send", nargs=4, help=argparse.SUPPRESS)
    opts = parser.parse_args()
    if opts._observe or opts._send:
        if not sys.platform.startswith("linux") or os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net"):
            parser.error("Внутренняя проверка запускается в отдельном сетевом namespace.")
        if opts._observe:
            observe(opts._observe, sys.stdout)
        else:
            interface, mac, begin, count = opts._send
            if interface not in ("a", LOGICAL):
                parser.error("Неизвестный интерфейс пробы.")
            send(interface, bytes.fromhex(mac.replace(":", "")), int(begin), int(count), sys.stdout)
        return
    if not opts.run:
        if opts.output:
            parser.error("--output требует --run.")
        report = {"cases": {name: layout(name) for name in ([opts.case] if opts.case else tuple(WIRES) + tuple(OVS_CASES))}}
        if opts.capabilities:
            linux = sys.platform.startswith("linux")
            report["host"] = {"linux": linux, "kernel": platform.release(), "iproute2": ip("-V").strip() if linux and shutil.which("ip") else None,
                              "hsr_loaded": Path("/sys/module/hsr").is_dir() if linux else None}
        emit(sys.stdout, report)
        return
    if opts.capabilities or opts.case not in WIRES or opts.output is None:
        parser.error("--run требует --case single/prp/hsr и новый каталог --output.")
    if not sys.platform.startswith("linux") or os.geteuid() != 0 or not shutil.which("ip"):
        parser.error("Живая проверка требует Linux, iproute2 и разрешений root для сетевых namespace.")
    try:
        opts.output.mkdir()
    except OSError as error:
        parser.error(f"Не удалось создать новый каталог свидетельств: {error}")
    report = {"format": "goose-redundancy-probe/v1", "case": opts.case, "status": "unverified",
              "layout": layout(opts.case), "probe_ethertype": f"0x{ETHERTYPE:04x}", "period_ns": PERIOD_NS,
              "kernel": platform.release(), "iproute2": ip("-V").strip(), "events": [], "phases": [], "cleanup_errors": []}

    def cancel(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, cancel)
    try:
        run(opts.case, opts.output, report)
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        report["reason"] = str(error) or "Проверка прервана."
    with (opts.output / "probe-report.json").open("x", encoding="utf-8") as stream:
        emit(stream, report)
    emit(sys.stdout, {"case": opts.case, "status": report["status"], "evidence": str(opts.output)})
    sys.exit(0 if report["status"] == "passed" else 1)


if __name__ == "__main__":
    main()
