"""Validate cascade, RSTP and LACP on temporary OVS bridges and veths."""

import argparse
from collections import Counter
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import platform
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from uuid import uuid4

from lab_ovs import decode
from redundancy_probe import (ETHERTYPE, NS, OVS_CASES, PERIOD_NS, clock_identity, decode_frame, emit, ip, read_events,
                              start_process, stop_process, wait_ready, wait_until)


BRIDGES = {"cascade": 2, "rstp": 3, "lacp": 2}
EDGES = {"cascade": {"a": (0, 1)}, "rstp": {"a": (0, 1), "b": (1, 2), "c": (2, 0)},
         "lacp": {"a": (0, 1), "b": (0, 1)}}
STAGES = {"cascade": (("reference", None, None), ("fail_a", "a", False), ("restore_a", "a", True)),
          "rstp": (("reference", None, None), ("fail_a", "a", False), ("restore_a", "a", True)),
          "lacp": (("reference", None, None), ("fail_a", "a", False), ("restore_a", "a", True),
                   ("fail_b", "b", False), ("restore_b", "b", True))}
OWNER = "goose-failover-run"
NET_LINKS = Path("/sys/class/net")


def command(*args):
    answer = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=7)
    if answer.returncode:
        raise ValueError(f"{' '.join(args)}: {answer.stderr.strip() or answer.returncode}")
    return answer.stdout


def ovs(*args):
    return command("ovs-vsctl", "--timeout=5", *args)


def appctl(*args):
    return command("ovs-appctl", "-T", "4", "-t", "ovs-vswitchd", *args)


def rows(table, columns, names):
    raw = json.loads(ovs("--format=json", "--columns=" + ",".join(columns), "list", table, *names))
    return {row["name"]: row for items in raw["data"] if (row := dict(zip(raw["headings"], map(decode, items))))}


def point(identity):
    # OVS can change the port MAC when the bridge starts or rebuilds.
    return identity["ifindex"]


def read_links(names):
    selected = set(names)
    return {row["ifname"]: row for row in json.loads(ip("-j", "-s", "link", "show")) if row["ifname"] in selected}


def owned_links(names, created):
    current = read_links(names)
    if set(current) != set(names):
        raise ValueError(f"Отсутствуют выделенные veth: {', '.join(sorted(set(names) - current.keys()))}.")
    for name, row in current.items():
        if point(row) != created[name]:
            raise ValueError(f"{name}: изменился ifindex с {created[name]} на {point(row)}.")
    return current


def build(case, token, resources, *, add_probe_endpoints=True):
    prefix = f"gf{token[:8]}"
    bridges = [f"{prefix}s{index}" for index in range(BRIDGES[case])]
    roles = ("pub", "sub") if add_probe_endpoints else ()
    endpoints = {role: f"goose-failover-{token[:12]}-{role}" for role in roles}
    wires = {lane: [f"{prefix}w{lane}0", f"{prefix}w{lane}1"] for lane in EDGES[case]}
    edges = {role: f"{prefix}e{index}" for index, role in enumerate(endpoints)}
    bonds = [f"{prefix}g{index}" for index in range(2)] if case == "lacp" else []
    known_ports = set(edges.values()) | {port for pair in wires.values() for port in pair} | set(bonds)
    if any((NET_LINKS / name).exists() for name in known_ports | set(bridges)):
        raise ValueError("Случайное имя временного ресурса уже занято. Запустите проверку снова.")
    resources["planned_bridges"] = bridges
    resources["allowed_ports"] = known_ports
    for index, bridge in enumerate(bridges):
        settings = ["datapath_type=system", "fail_mode=standalone", f"external_ids:{OWNER}={token}",
                    "other_config:hwaddr=02:" + ":".join(token[i:i + 2] for i in range(0, 8, 2)) + f":{index:02x}"]
        if case == "rstp":
            settings += ["rstp_enable=true", f"other_config:rstp-priority={(index + 1) * 4096}"]
        ovs("add-br", bridge, "--", "set", "Bridge", bridge, *settings)
        resources["owned_bridges"].add(bridge)
    for role, namespace in endpoints.items():
        ip("netns", "add", namespace)
        ns = (Path("/run/netns") / namespace).stat()
        resources["namespaces"][namespace] = ns.st_dev, ns.st_ino
        port = edges[role]
        ip("link", "add", "name", port, "type", "veth", "peer", "name", "a", "netns", namespace)
        resources["links"][port] = point(read_links((port,))[port])
        bridge = bridges[0 if role == "pub" else 1]
        args = ["add-port", bridge, port]
        if case == "rstp":
            args += ["--", "set", "Port", port, "other_config:rstp-port-admin-edge=true"]
        ovs(*args)
        ip("-n", namespace, "link", "set", "dev", "a", "up")
    for lane, (left, right) in EDGES[case].items():
        a, b = wires[lane]
        ip("link", "add", "name", a, "type", "veth", "peer", "name", b)
        resources["links"].update({name: point(row) for name, row in read_links((a, b)).items()})
        if case != "lacp":
            for bridge, port in ((bridges[left], a), (bridges[right], b)):
                args = ["add-port", bridge, port]
                if case == "rstp":
                    args += ["--", "set", "Port", port, "other_config:rstp-port-auto-edge=false",
                             "other_config:rstp-path-cost=2000"]
                ovs(*args)
    for side, bond in enumerate(bonds):
        ovs("add-bond", bridges[side], bond, *(pair[side] for pair in wires.values()),
            "lacp=active", "bond_mode=balance-tcp", "other_config:lacp-time=fast", "other_config:lacp-fallback-ab=false")
    for port in resources["links"]:
        ip("link", "set", "dev", port, "alias", token)
        ip("link", "set", "dev", port, "up")
    mac = (next(row["address"] for row in json.loads(ip("-n", endpoints["pub"], "-j", "link", "show", "dev", "a")))
           if add_probe_endpoints else None)
    return {"bridges": bridges, "namespaces": endpoints, "wires": wires, "edges": edges, "bonds": bonds, "publisher_mac": mac}


def cleanup(token, resources, errors):
    for bridge in reversed(resources["planned_bridges"]):
        try:
            owner = ovs("--if-exists", "get", "Bridge", bridge, f"external_ids:{OWNER}").strip().strip('"')
            if owner == token:
                current = set(ovs("list-ports", bridge).splitlines())
                if not current <= resources["allowed_ports"]:
                    raise ValueError("В тестовом мосту обнаружено стороннее подключение.")
                ovs("--if-exists", "del-br", bridge)
            elif bridge in resources["owned_bridges"]:
                raise ValueError("Временный мост пропал или его владелец изменился.")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append({"bridge": bridge, "reason": str(error)})
    for name, identity in reversed(list(resources["links"].items())):
        try:
            if current := read_links((name,)).get(name):
                if point(current) != identity:
                    raise ValueError("Идентичность интерфейса изменилась.")
                ip("link", "delete", "dev", name)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append({"interface": name, "reason": str(error)})
    for name, identity in resources["namespaces"].items():
        try:
            namespace = (Path("/run/netns") / name).stat()
            if (namespace.st_dev, namespace.st_ino) != identity:
                raise ValueError("Идентичность namespace изменилась.")
            ip("netns", "delete", name)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append({"namespace": name, "reason": str(error)})


def wire_kind(frame):
    # Link-local control frames and the dedicated numbered probe are the only saved traffic.
    if frame[:6] == b"\x01\x80\xc2\0\0\0" and frame[14:17] == b"\x42\x42\x03" and len(frame) >= 21:
        return {"type": "bpdu", "version": frame[19], "bpdu_type": frame[20]}
    if frame[:6] == b"\x01\x80\xc2\0\0\x02" and frame[12:15] == b"\x88\x09\x01":
        return {"type": "lacpdu"}
    decoded = decode_frame(frame)
    if decoded and decoded["encoding"] == "plain":
        return {"type": "probe", "number": decoded["number"]}
    return None


def watch_wire(token, names):
    if not re.fullmatch(r"[0-9a-f]{32}", token) or not names or len(names) > 8:
        raise ValueError("Нужны выделенные точки наблюдения текущего опыта.")
    with ExitStack() as stack:
        sockets = {}
        for name in names:
            if (not re.fullmatch(f"gf{token[:8]}w[abc][01]", name)
                    or (NET_LINKS / name / "ifalias").read_text().strip() != token):
                raise ValueError("Интерфейс захвата не создан текущим опытом.")
            raw = stack.enter_context(socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)))
            raw.bind((name, 3))
            sockets[raw] = name
        emit(sys.stdout, {"event": "ready", **clock_identity()})
        while True:
            ready, _, _ = select.select([0, *sockets], [], [])
            if 0 in ready:
                break
            for raw in ready:
                try:
                    frame, address = raw.recvfrom(4096)
                except OSError as error:
                    if error.errno != errno.ENETDOWN:
                        raise
                    emit(sys.stdout, {"event": "interface_down", "interface": sockets[raw],
                                      "at_ns": time.monotonic_ns()})
                    continue
                stamp = time.monotonic_ns()
                if kind := wire_kind(frame):
                    emit(sys.stdout, {"event": "wire", "interface": sockets[raw], **kind, "at_ns": stamp,
                                      "direction": "tx" if address[2] == socket.PACKET_OUTGOING else "rx",
                                      "frame_hex": frame.hex()})
        stats = {name: list(struct.unpack("=II", raw.getsockopt(263, 6, 8))) for raw, name in sockets.items()}
        emit(sys.stdout, {"event": "closed", "packet_count_and_drops": stats})


def snapshot(case, layout, created):
    before = time.monotonic_ns()
    links = owned_links(created.keys(), created)
    data = {"links": links}
    if case == "rstp":
        data["bridges"] = rows("Bridge", ("name", "rstp_enable", "rstp_status"), layout["bridges"])
        ports = list(layout["edges"].values()) + [name for wire in layout["wires"].values() for name in wire]
        data["ports"] = rows("Port", ("name", "rstp_status", "rstp_statistics"), ports)
    elif case == "lacp":
        data["lacp"] = {name: appctl("lacp/show", name) for name in layout["bonds"]}
        data["bonds"] = {name: appctl("bond/show", name) for name in layout["bonds"]}
    data["bounds_mono_ns"] = [str(before), str(time.monotonic_ns())]
    return data


def expected_state(case, layout, snap, active):
    actual = {lane for lane, ports in layout["wires"].items()
              if all("LOWER_UP" in snap["links"][name]["flags"] for name in ports)}
    if actual != active:
        return False
    if case == "cascade":
        return True
    if case == "lacp":
        for side, bond in enumerate(layout["bonds"]):
            text = snap["lacp"][bond]
            if not re.search(r"^\s*status:\s+active\s+negotiated\s*$", text, re.MULTILINE):
                return False
            enabled = {layout["wires"][lane][side] for lane in active}
            pattern = r"^\s*(?:member|slave)\s+([a-z0-9]+):\s+enabled\s*$"
            if set(re.findall(pattern, snap["bonds"][bond], re.MULTILINE)) != enabled:
                return False
            for lane in active:
                name = layout["wires"][lane][side]
                if not re.search(rf"^\s*(?:member|slave):\s+{name}:\s+current\s+attached\s*$", text, re.MULTILINE):
                    return False
        return True
    bridge_states = [snap["bridges"][bridge] for bridge in layout["bridges"]]
    root = bridge_states[0]["rstp_status"].get("rstp_bridge_id")
    if not root or any(state["rstp_enable"] is not True or state["rstp_status"].get("rstp_root_id") != root
                       for state in bridge_states):
        return False
    port_states = {name: data["rstp_status"] for name, data in snap["ports"].items()}
    direct = {"a"} <= active
    path = ("a",) if direct else ("b", "c")
    forwarding = list(layout["edges"].values()) + [name for lane in path for name in layout["wires"][lane]]
    if not all(port_states[name].get("rstp_port_state") == "Forwarding" for name in forwarding):
        return False
    if direct:
        return any(port_states[name].get("rstp_port_role") == "Alternate"
                   and port_states[name].get("rstp_port_state") == "Discarding"
                   for lane in ("b", "c") for name in layout["wires"][lane])
    return True


def settle(case, layout, active, resources, output):
    deadline = time.monotonic() + 18
    previous_good = False
    while time.monotonic() < deadline:
        sample = snapshot(case, layout, resources["links"])
        good = expected_state(case, layout, sample, active)
        emit(output, {"event": "snapshot", "expect": sorted(active), "matched": good, **sample})
        if good and previous_good:
            return sample
        previous_good = good
        time.sleep(0.2)
    raise ValueError("В отведённом окне протокольное состояние не подтверждено двумя чтениями.")


def score(case, layout, stages, tx, rx, wire):
    sent = [row for row in tx if row["event"] == "tx"]
    sent_numbers = {row["number"] for row in sent}
    capture_clean = (rx and rx[-1].get("event") == "closed" and rx[-1].get("socket_drops") == 0
                     and wire and wire[-1].get("event") == "closed"
                     and all(stats[1] == 0 for stats in wire[-1]["packet_count_and_drops"].values()))
    received = {}
    duplicates = Counter()
    for row in rx:
        if row["event"] == "rx" and row["encoding"] == "plain" and row["number"] in sent_numbers:
            number, at = row["number"], row["at_ns"]
            received[number] = min(received.get(number, at), at)
            duplicates[number] += 1
    result = []
    for phase in stages:
        first, last = map(int, phase["stable_window_mono_ns"])
        selected = [row for row in sent if first <= row["at_ns"] <= row["completed_ns"] < last]
        numbers = {row["number"] for row in selected}
        def bad_attempt(row):
            return row["event"] in ("tx_error", "missed_schedule") and first <= row["at_ns"] < last
        delivered = {number for number in numbers if number in received}
        repeated = sum(max(0, duplicates[number] - 1) for number in numbers)
        negative_control = case == "cascade" and phase["name"] == "fail_a"
        status = "passed" if len(delivered) == (0 if negative_control else len(numbers)) and not repeated else "failed"
        if (not capture_clean or not phase["stable_at_close"] or len(numbers) < 10
                or any(bad_attempt(row) for row in tx)):
            status = "unverified"
        captured = [row for row in wire if row["event"] == "wire" and first <= row["at_ns"] < last]
        observed_ports = Counter(row["interface"] for row in captured if row["type"] == "probe"
                                 and row["direction"] == "rx" and row["number"] in numbers)
        paths = {lane: sum(observed_ports[name] for name in ports) for lane, ports in layout["wires"].items()}
        good_paths = {lane for lane, count in paths.items() if count}
        expected_paths = set(phase["active_lanes"])
        if negative_control:
            path_verified = not good_paths
        elif case == "rstp":
            required = {"a"} if "a" in expected_paths else {"b", "c"}
            path_verified = required <= good_paths
        else:
            path_verified = bool(good_paths & expected_paths)
        if status == "passed" and not path_verified:
            status = "unverified"
        output = {"name": phase["name"], "status": status, "tx": len(numbers), "rx_unique": len(delivered),
                  "without_rx": len(numbers) - len(delivered), "rx_duplicates": repeated,
                  "control_frames": dict(Counter(row["type"] for row in captured if row["type"] != "probe")),
                  "wire_probe_rx": dict(observed_ports), "wire_rx_by_lane": paths,
                  "path_verified": path_verified}
        if "carrier_bounds_mono_ns" in phase and capture_clean:
            change_begin, change_done = map(int, phase["carrier_bounds_mono_ns"])
            predecessor = max((at for at in received.values() if at < change_begin), default=None)
            successor = min((received[row["number"]] for row in sent if change_done <= row["at_ns"] < last
                             and row["number"] in received), default=None)
            during_change = [row["number"] for row in sent if change_begin <= row["at_ns"] < first]
            output.update(last_rx_before_mono_ns=str(predecessor) if predecessor is not None else None,
                          first_rx_from_post_change_tx_mono_ns=str(successor) if successor is not None else None,
                          inter_rx_gap_ms=(successor - predecessor) / 1e6 if successor is not None and predecessor is not None else None,
                          change_to_rx_upper_ms=(successor - change_begin) / 1e6 if successor is not None else None,
                          transition_tx=len(during_change),
                          transition_without_rx=sum(number not in received for number in during_change))
        result.append(output)
    control = {"rstp": "bpdu", "lacp": "lacpdu"}.get(case)
    if control and not any(row["event"] == "wire" and row["direction"] == "rx" and row["type"] == control for row in wire):
        return "unverified", result, "Кадры управления протокола не подтверждены."
    statuses = {row["status"] for row in result}
    mode = "failed" if "failed" in statuses else "passed" if statuses == {"passed"} else "unverified"
    return mode, result, None


def run(case, directory, report):
    token = uuid4().hex
    resources = {"planned_bridges": [], "owned_bridges": set(), "allowed_ports": set(), "namespaces": {}, "links": {}}
    report["clock"] = clock_identity()
    stages = report["phases"]
    wire_path, send_path, receive_path = (directory / name for name in ("wire.jsonl", "tx.jsonl", "rx.jsonl"))
    try:
        layout = build(case, token, resources)
        report["layout"] = layout
        with ExitStack() as stack:
            wire_output = stack.enter_context(wire_path.open("w", encoding="utf-8"))
            wire_errors = stack.enter_context((directory / "wire.stderr.txt").open("w", encoding="utf-8"))
            wire_names = [name for member in layout["wires"].values() for name in member]
            monitor = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--_wire",
                                        token, *wire_names], stdin=subprocess.PIPE, stdout=wire_output, stderr=wire_errors)
            stack.callback(stop_process, monitor)
            stack.callback(monitor.stdin.close)
            wait_ready(monitor, wire_path, report["clock"])
            receiver = start_process(stack, layout["namespaces"]["sub"], ("--_observe", "single"), receive_path)
            wait_ready(receiver, receive_path, report["clock"])
            start = time.monotonic_ns() + NS
            # The sender remains continuous across transitions. End it after the final recorded phase.
            tx = start_process(stack, layout["namespaces"]["pub"],
                               ("--_send", "a", layout["publisher_mac"], str(start), "180"), send_path)
            wait_ready(tx, send_path, report["clock"])
            active = set(layout["wires"])
            snapshots = stack.enter_context((directory / "ovs-state.jsonl").open("w", encoding="utf-8"))
            for phase, lane, up in STAGES[case]:
                row = {"name": phase}
                stages.append(row)
                if lane is not None:
                    left, peer = layout["wires"][lane]
                    owned_links((left, peer), resources["links"])
                    before = time.monotonic_ns()
                    ip("link", "set", "dev", left, "up" if up else "down")
                    deadline = time.monotonic() + 1.5
                    while True:
                        peer_link = owned_links((peer,), resources["links"])[peer]
                        if ("LOWER_UP" in peer_link["flags"]) == up:
                            break
                        if time.monotonic() >= deadline:
                            raise ValueError("Изменение carrier не подтверждено на втором конце veth.")
                        time.sleep(0.025)
                    row.update(carrier_bounds_mono_ns=[str(before), str(time.monotonic_ns())],
                               carrier_requested="up" if up else "down", affected_members=[left, peer])
                    active = active | {lane} if up else active - {lane}
                row["readback"] = settle(case, layout, active, resources, snapshots)
                row["active_lanes"] = sorted(active)
                first = max(start, time.monotonic_ns())
                last = first + 3 * NS
                wait_until(last)
                failed = {name: process.poll() for name, process in
                          (("tx", tx), ("rx", receiver), ("wire", monitor)) if process.poll() is not None}
                if failed:
                    raise ValueError(f"Процессы пробы завершились до конца записи: {failed}.")
                ending = snapshot(case, layout, resources["links"])
                stable = expected_state(case, layout, ending, active)
                emit(snapshots, {"event": "stable_close", "phase": phase, "matched": stable, **ending})
                row["stable_at_close"] = stable
                row["stable_window_mono_ns"] = [str(first), str(last)]
            stop_process(tx)
            wait_until(time.monotonic_ns() + NS // 4)
            report["capture_close_requested_mono_ns"] = str(time.monotonic_ns())
            for process in (receiver, monitor):
                process.stdin.close()
                if process.wait(timeout=3):
                    raise ValueError("Наблюдение завершилось с ошибкой.")
        report["status"], report["delivery"], reason = score(
            case, layout, stages, *map(read_events, (send_path, receive_path, wire_path)))
        if reason:
            report["reason"] = reason
    finally:
        cleanup(token, resources, report["cleanup_errors"])
        if report["cleanup_errors"]:
            report["status"] = "unverified"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=tuple(BRIDGES))
    parser.add_argument("--apply", action="store_true", help="create and remove isolated temporary networking")
    parser.add_argument("--output", type=Path, help="new evidence directory")
    parser.add_argument("--_wire", nargs="+", help=argparse.SUPPRESS)
    opts = parser.parse_args()
    if opts._wire:
        watch_wire(opts._wire[0], opts._wire[1:])
        return
    if not opts.apply:
        if opts.output:
            parser.error("--output требует --apply.")
        cases = (opts.case,) if opts.case else tuple(BRIDGES)
        emit(sys.stdout, {"status": "plan", "cases": {case: OVS_CASES[case] for case in cases}})
        return
    if (not opts.case or opts.output is None or not sys.platform.startswith("linux")
            or os.geteuid() != 0 or not all(shutil.which(name) for name in ("ip", "ovs-vsctl", "ovs-appctl"))):
        parser.error("--apply требует выбранный протокол, новый каталог --output и Linux с OVS, iproute2 и разрешениями root.")
    try:
        opts.output.mkdir()
    except OSError as error:
        parser.error(str(error))
    report = {"format": "goose-ovs-failover/v1", "case": opts.case, "status": "unverified", "phases": [],
              "cleanup_errors": [], "ethertype": f"0x{ETHERTYPE:04x}", "period_ns": PERIOD_NS,
              "kernel": platform.release(), "capture": "userspace_monotonic_af_packet",
              "scope": "isolated_L2_probe", "windows": "3_seconds_after_observed_control_plane_state"}
    def cancel(_sig, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, cancel)
    try:
        report["ovs"] = appctl("version").strip()
        report["iproute2"] = ip("-V").strip()
        run(opts.case, opts.output, report)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        report["reason"] = str(error) or "Проверка прервана."
    with (opts.output / "probe-report.json").open("x", encoding="utf-8") as stream:
        emit(stream, report)
    emit(sys.stdout, {"status": report["status"], "evidence": str(opts.output), "reason": report.get("reason")})
    sys.exit(0 if report["status"] == "passed" else 1)


if __name__ == "__main__":
    main()
