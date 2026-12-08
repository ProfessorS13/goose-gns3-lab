"""Produce a directed, rate-limited Ethernet stream inside a project device."""

from contextlib import contextmanager, nullcontext
import re
import subprocess
import time

from lab_devices import write_json
import background_node
import live_contract as live
from background_affinity import reserve_source_cpu


FRAME_BYTES = 1000
NPS_FRAME_BYTES = live.MATRIX_FRAME_BYTES
NPS_PCP = live.PCP
MAX_RATE_KBPS = 125000
TARGETS = {
    background_node.STAR: ("star", "0cefcda3-5d41-467b-b958-718ea8e2ddf2", "02:42:ef:cd:a3:00", "tap-868d722a0"),
    background_node.CASCADE: ("cascade", "8cef3469-dcea-4559-a31b-c876b743ee1c", "02:42:ef:34:69:00", "tap-0cb5c3a12e0"),
}
SOURCE = """
import json
import select
import socket
import sys
import time

interface, src, dst, rate, length, pcp = sys.argv[1:7]
duration = float(sys.argv[7]) if len(sys.argv) > 7 else 0
length = int(length)
tag = b"" if pcp == "-" else bytes.fromhex("8100") + (int(pcp) << 13).to_bytes(2, "big")
header = bytes.fromhex(dst.replace(":", "") + src.replace(":", "")) + tag + bytes.fromhex("88b5")
frame = header + bytes(length - len(header))
interval = length * 8 / (int(rate) * 1000)
sent = 0
with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x88b5)) as wire:
    wire.bind((interface, 0))
    wire.settimeout(1)
    start = next_send = time.monotonic()
    cpu_start = time.process_time()
    next_sample = start + 1
    print(json.dumps({"event": "started", "frame_bytes": length, "monotonic_s": start}), flush=True)
    try:
        while not select.select([sys.stdin], [], [], max(0, next_send - time.monotonic()))[0]:
            now = time.monotonic()
            if duration and now >= start + duration:
                break
            wire.send(frame)
            sent += 1
            next_send = max(next_send + interval, time.monotonic())
            if now >= next_sample:
                print(json.dumps({"event": "sample", "elapsed_s": now - start, "bytes": sent * length,
                                  "process_cpu_s": time.process_time() - cpu_start}), flush=True)
                next_sample = now + 1
    finally:
        print(json.dumps({"event": "finished", "sent": sent, "bytes": sent * length,
                          "elapsed_s": time.monotonic() - start,
                          "process_cpu_s": time.process_time() - cpu_start}), flush=True)
"""


def validate_traffic(config, *, project=None):
    if config is None:
        return None
    required = {"source", "target", "rate_kbps"}
    optional = {"pcp", "frame_bytes"}
    if project in TARGETS:
        optional.add("requested_source")
    if not isinstance(config, dict) or not required <= config.keys() or config.keys() - (required | optional):
        raise ValueError("Укажите источник, получателя и скорость фонового потока.")
    source, target, rate = (config[key] for key in ("source", "target", "rate_kbps"))
    if (source == target or any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name)
                                for name in (source, target))
            or type(rate) is not int or not 1 <= rate <= MAX_RATE_KBPS):
        raise ValueError(f"Выберите разные устройства и скорость от 1 до {MAX_RATE_KBPS} кбит/с.")
    if "pcp" in config and (type(config["pcp"]) is not int or not 0 <= config["pcp"] <= 7):
        raise ValueError("PCP фоновых кадров должен быть целым от 0 до 7.")
    length = config.get("frame_bytes", NPS_FRAME_BYTES if project in TARGETS else FRAME_BYTES)
    if type(length) is not int or not live.MIN_FRAME_BYTES <= length <= (live.MAX_FRAME_BYTES if "pcp" in config else 1514):
        raise ValueError("Проверьте длину MAC-кадра без FCS (с тегом до 1518 Б, без тега до 1514 Б).")
    if project in TARGETS:
        live.validate_live(rate, length, config.get("pcp"))
        if (source not in {background_node.NAME, "kc-01"} or target != "uso-01" or config.get("pcp") != NPS_PCP
                or ("requested_source" in config and config["requested_source"] != "kc-01")):
            raise ValueError("Фон этого проекта подаётся выделенным источником bg-01 на uso-01.")
        requested = {"requested_source": source} if source != background_node.NAME else {}
        return {**config, **requested, "source": background_node.NAME, "frame_bytes": length}
    return config


def fixture_sender(project, nodes, links, qos, target, rate_kbps, length, pcp, duration_s):
    """Resolve the fixed NPS fixture from live GNS3 links, device MAC and verified kernel settings."""
    live.validate_live(rate_kbps, length, pcp, duration_s)
    validate_traffic({"source": background_node.NAME, "target": "uso-01", "rate_kbps": max(rate_kbps, 1),
                      "frame_bytes": length, "pcp": pcp}, project=project)
    project_alias, target_id, target_mac, target_tap = TARGETS[project]
    source_id = background_node.node_id(project)
    source, = [node for node in nodes if node["node_id"] == source_id]
    expected_target, = [node for node in nodes if node["node_id"] == target_id]
    if (expected_target["name"] != "uso-01" or expected_target["node_type"] != "docker"
            or expected_target["status"] != "started" or target.get("mac") != target_mac
            or expected_target["properties"]["container_id"] != target.get("container")):
        raise ValueError("Контейнер или MAC УСО-1 отличается от подтверждённого проекта.")
    source_tap = background_node.PORTS[project][2]
    for node, tap in ((source_id, source_tap), (target_id, target_tap)):
        matched = [link for link in links if any(end["node_id"] == node for end in link["nodes"])]
        if len(matched) != 1 or matched[0].get("suspend") or matched[0].get("tap") != tap:
            raise ValueError(f"{tap}: не подтверждена единственная рабочая линия узла.")
    path = [source_tap, target_tap]
    if project == background_node.CASCADE:
        path.extend(("tap-nps-far", "tap-nps-near"))
    for tap in path:
        status = qos.get(tap, {})
        effective = status.get("effective", {})
        if (not status.get("verified") or any(effective.get(k, {}).get("value") != 100000000
                                               for k in ("rate_bps", "ceil_bps"))):
            raise ValueError(f"{tap}: требуется подтверждённый профиль 100 Мбит/с.")
    binary, digest = background_node.ensure_binary(project, source)
    args = [binary, "live", project_alias, str(rate_kbps), str(length), str(pcp), str(duration_s)]
    return (["docker", "exec", "-i", source["properties"]["container_id"], *args],
            {"generator": "goose-bg-source", "binary_sha256": digest, "source_node_id": source_id,
             "target_node_id": target_id, "source_mac": background_node.mac_address(project),
             "target_mac": target_mac, "source_tap": source_tap, "target_tap": target_tap,
             "frame_bytes": length, "ether_type": live.ETHERTYPE, "mode": "CBR", "vid": live.VID, "pcp": pcp,
             "rate_basis": "MAC bytes excluding FCS", "maximum_duration_s": duration_s})


@contextmanager
def traffic_stream(folder, traffic, devices, attached, cancelled, *, project=None, nodes=(), links=(), qos=None):
    source = next((node for node in nodes if project in TARGETS and node["node_id"] == background_node.node_id(project)), None)
    try:
        with _traffic_stream(folder, traffic, devices, attached, cancelled, project=project,
                             nodes=nodes, links=links, qos=qos) as stop:
            yield stop
    finally:
        if traffic and source is not None:
            background_node.source_qdisc(project, source, "restore")


@contextmanager
def _traffic_stream(folder, traffic, devices, attached, cancelled, *, project, nodes, links, qos):
    if traffic is None:
        yield lambda: None
        return
    traffic = validate_traffic(traffic, project=project)
    length = traffic.get("frame_bytes", FRAME_BYTES)
    affinity = nullcontext(None)
    if project in TARGETS:
        target_id = TARGETS[project][1]
        command, details = fixture_sender(project, nodes, links, qos or {}, devices.get(target_id, {}),
                                          traffic["rate_kbps"], length, traffic["pcp"], live.MAX_DURATION_S)
        publisher, = [d for d in devices.values() if d["name"] == "kc-01" and d["container"] in attached.values()]
        affinity = reserve_source_cpu(publisher["container"])
    else:
        by_name = {row["name"]: row for row in devices.values() if row["container"] in attached.values()}
        if traffic["source"] not in by_name or traffic["target"] not in by_name:
            raise ValueError("Источник и получатель фона должны быть подключены к разным TAP OVS.")
        source, target = (by_name[traffic[key]] for key in ("source", "target"))
        for row in (source, target):
            if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", row.get("mac") or ""):
                raise ValueError(f"{row['name']}: не найден MAC для фонового потока.")
        command = ["docker", "exec", "-i", source["container"], "python3", "-c", SOURCE,
                   source["interface"], source["mac"], target["mac"], str(traffic["rate_kbps"]), str(length),
                   str(traffic.get("pcp", "-"))]
        details = dict(source_mac=source["mac"], target_mac=target["mac"], frame_bytes=length,
                       ether_type="0x88b5", mode="CBR", vid=0 if "pcp" in traffic else None,
                       rate_basis="MAC bytes excluding FCS")
    with affinity as placement:
        if placement is not None:
            command[4:4] = ["taskset", "-c", str(placement["source_cpu"])]
            details["affinity"] = placement
        write_json(folder / "traffic.json", {**traffic, **details})
        with journal_stream(folder, command, cancelled) as stop:
            yield stop


@contextmanager
def journal_stream(folder, command, cancelled):
    journal = folder / "traffic.jsonl"
    with journal.open("wb") as output, (folder / "traffic-errors.txt").open("wb") as errors:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=errors) as process:
            bounds = None

            def stop():
                nonlocal bounds
                if bounds is not None:
                    return bounds
                running = process.poll() is None
                before = time.monotonic_ns()
                process.stdin.close()
                try:
                    process.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise ValueError("Не получен итоговый счётчик фонового потока.")
                after = time.monotonic_ns()
                if not running or process.returncode or b'"finished"' not in journal.read_bytes():
                    raise ValueError("Фоновый поток завершился до подтверждённой остановки. Проверьте traffic-errors.txt.")
                bounds = [before, after]
                return bounds

            try:
                deadline = time.monotonic() + 6
                while b'"started"' not in journal.read_bytes():
                    if cancelled.is_set() or process.poll() is not None or time.monotonic() >= deadline:
                        raise ValueError("Фоновый поток не запустился. Проверьте traffic-errors.txt.")
                    cancelled.wait(0.2)
                yield stop
            except BaseException:
                if not process.stdin.closed:
                    try:
                        stop()
                    except (OSError, ValueError):
                        pass  # Preserve the cause of the failed or cancelled scenario.
                raise
            else:
                stop()
