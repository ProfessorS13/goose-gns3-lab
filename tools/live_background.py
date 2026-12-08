"""Read the fixed source's Linux state; run a bounded trial under the VM measurement lease."""
import json
from pathlib import Path
import subprocess
import time

import background_node as bg
import live_contract as live
import project_qos
from lab_devices import write_json
from project_isolation import run_guard
from scenario_traffic import TARGETS, fixture_sender
from stand_console import background_detail


def profile_path(panel):
    if panel.args.project not in TARGETS:
        raise ValueError("Режим live доступен для двух проектов НПС.")
    return panel.args.state / panel.args.project / "background-profile.json"


def profile(panel):
    path = profile_path(panel)
    return live.validate_profile(json.loads(path.read_bytes())) if path.exists() else live.default_profile()


def save_profile(panel, body):
    if set(body) != {"profile"}:
        raise ValueError("Требуется объект profile.")
    new = live.validate_profile(body["profile"])
    write_json(profile_path(panel), new)
    return {"profile": new}


def runtime(panel):
    project = panel.args.project
    alias, _, mac, tap = TARGETS[project]
    nodes = {n["node_id"]: n for n in panel.request("nodes")}
    source = nodes[bg.node_id(project)]
    data = background_detail(project, source, nodes, locked=False)
    pin = json.loads((panel.args.root / "tools/goose_bg_build.json").read_bytes())["elf_sha256"]
    try:
        _, actual = bg.verified_binary(panel.args.root)
    except (OSError, ValueError):
        actual = None
    route = [bg.PORTS[project][2]]
    if project == bg.CASCADE:
        route += ["tap-nps-far", "tap-nps-near"]
    route.append(tap)
    return dict(data, topology=alias, target_name="uso-01", target_mac=mac, tap=route[0], route=route,
                elf_ok=actual == pin, elf_sha256=actual, expected_elf_sha256=pin)


def _observe_journal(stream, report, duration):
    while True:
        pos = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            stream.seek(pos)
            return
        row = json.loads(line)
        if row.get("event") in ("sample", "finished"):
            sent = row["sent"]
            report({"phase": "measure", "elapsed_s": row["elapsed_s"], "duration_s": duration,
                    "frames": sent, "seq64": sent if sent else None,
                    "offered_l2_mbps": row.get("l2_mbps"), "offered_l1_mbps": row.get("l1_mbps")})


def _send(command, directory, settings, cancelled, report):
    duration = settings["duration_s"]
    log = directory / "generator.jsonl"
    with log.open("wb") as out, (directory / "generator.stderr").open("wb") as err, \
            subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err) as proc:
        try:
            deadline = time.monotonic() + duration + 12
            with log.open("rb") as stream:
                while proc.poll() is None:
                    _observe_journal(stream, report, duration)
                    if cancelled.wait(.15):
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Истёк срок ответа генератора.")
        finally:
            proc.stdin.close()  # The pinned ELF monitors EOF on the Docker exec stdin.
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=5)
                raise
    entries = [json.loads(line) for line in log.read_bytes().splitlines()]
    if proc.returncode or not entries or entries[-1].get("event") != "finished":
        raise ValueError("Отсутствует успешная итоговая запись генератора.")
    final = entries[-1]
    elapsed = final["elapsed_s"]
    sent = final["sent"]
    report({"phase": "readback", "elapsed_s": elapsed, "duration_s": duration, "frames": sent,
            "seq64": sent if sent else None,
            "offered_l2_mbps": final["bytes"] * 8 / (elapsed * 1e6) if elapsed else 0,
            "offered_l1_mbps": (final["bytes"] + live.L1_OVERHEAD_BYTES * sent) * 8 / (elapsed * 1e6) if elapsed else 0})
    return final


def trial(panel, directory, settings, cancelled, report):
    project = panel.args.project
    live.validate_profile(settings)
    if settings["rate_kbps"] == 0:
        raise ValueError("Для пробного пуска выберите положительную скорость фонового потока.")
    with run_guard(project, directory, switch=False, gns3=panel.args.gns3) as guard:
        nodes = panel.request("nodes")
        source, = [n for n in nodes if n["node_id"] == bg.node_id(project)]
        target, = [n for n in nodes if n["node_id"] == TARGETS[project][1]]
        actual = runtime(panel)
        if not actual["elf_ok"] or actual["generator_count"] != 0 or (actual["qdisc"] or {}).get("kind") != "fq_codel":
            raise ValueError("Источник занят или его исходный профиль не подтверждён.")
        matrix = project_qos.get(panel)
        if not matrix["preflight"]["passed"]:
            raise ValueError("Сетевой профиль не прошёл проверку.")
        ports = {p["port"]: p["status"] for p in matrix["ports"]}
        mappings = panel.switch_mappings(nodes)
        links = [dict(link, tap=panel.switch_end(link, mappings)[1]) for link in panel.request("links")]
        data = {"container": target["properties"]["container_id"], "mac": target["properties"]["mac_address"]}
        try:
            if cancelled.is_set():
                return {}
            # fixture_sender checks the fixed link, destination and pinned ELF through ensure_binary.
            command, source_details = fixture_sender(project, nodes, links, ports, data, settings["rate_kbps"],
                                                      settings["frame_bytes"], settings["pcp"], settings["duration_s"])
            write_json(directory / "source.json", source_details)
            return _send(command, directory, settings, cancelled, report)
        finally:
            restored = bg.source_qdisc(project, source, "restore")
            after = runtime(panel)
            write_json(directory / "source-final.json", after)
            if restored["qdisc"]["kind"] != "fq_codel" or after["generator_count"] != 0:
                raise ValueError("Не подтверждён возврат bg-01 в fq_codel с нулём генераторов.")
