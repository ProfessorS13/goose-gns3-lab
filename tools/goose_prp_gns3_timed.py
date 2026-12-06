"""Run a timed, five-phase GOOSE scenario on the dedicated GNS3 PRP project."""

import argparse
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

from capture_goose_taps import GOOSE_FILTER
from goose_prp_background import capture_background, start_background
from goose_prp_gns3 import DEV, VOLUME, confirm_dev, confirm_project, observed_containers, read_json, run, snapshot, write_json
from goose_prp_gns3_acceptance import PUBLISHER, SUBSCRIBERS, suspension, validate_deployment
from goose_prp_topology import verify_gns3, verify_linux
from goose_redundancy_run import (CAPTURE_TAIL_MS, IDLE_MS, MS, STREAM, capture_finish, capture_points, counters,
                                  make_scenario, network_phases, ns, stop_capture, wait_for)
from live_link_probe import ACTIVE_RUN_CODE, remote_run
from reconcile_goose_capture import clock_snapshot
from run_scenario import read_scenario
from scenario_lifecycle import ScenarioRuns
import timed_scenario


LOG_ROOT = f"{VOLUME}/logs"
FAULT_MECHANISM = "gns3_link_suspend"
DEVICE_NAMES = (PUBLISHER, *SUBSCRIBERS)


def process_identity(container, runtime_id):
    rows = run("docker", "top", container, "-eo", "pid,comm").splitlines()[1:]
    matches = [int(pid) for pid, name in map(str.split, rows) if name == "goose-device"]
    if len(matches) != 1:
        raise ValueError("Expected exactly one goose-device process per container.")
    host_pid, = matches
    status = Path(f"/proc/{host_pid}/status").read_text(encoding="utf-8").splitlines()
    namespace_ids, = (line.split()[1:] for line in status if line.startswith("NSpid:"))
    namespace_pid = int(runtime_id.split("-")[1])
    if int(namespace_ids[0]) != host_pid or int(namespace_ids[-1]) != namespace_pid:
        raise ValueError(f"Unexpected identity for process {host_pid} and log {runtime_id}.")
    return {"host_pid": host_pid, "host_tid": host_pid, "namespace_pid": namespace_pid}


def runtime_devices(deployment, output, before):
    running = observed_containers(deployment)
    devices = {}
    for name in DEVICE_NAMES:
        node = deployment["nodes"][name]
        target = running[name]
        cid = target["container"]
        config = run("docker", "exec", cid, "cat", f"{VOLUME}/device.json", text=False)
        if sha256(config).hexdigest() != deployment["configuration_sha256"][name]:
            raise ValueError(f"{name}: configuration differs from the saved deployment.")
        (output / f"{node}.config.json").write_bytes(config)
        experiment = json.loads(config)["experiment"]["experiment_id"]
        runtime = remote_run(["docker", "exec", "-i", cid, "python3", "-", LOG_ROOT, "/proc", name],
                             source=ACTIVE_RUN_CODE).strip()
        identity = process_identity(cid, runtime)
        interfaces = {item["ifname"]: item["ifindex"] for item in before["device_links"][name]
                      if item["ifname"] in {"eth0", "eth1", "prp0"}}
        taps = {lane.lower(): deployment["networks"][lane]["ports"][name] for lane in ("A", "B")}
        devices[node] = {**target, **identity, "name": name, "run": runtime, "links": taps, "host_taps": taps,
                         "interfaces": interfaces, "log": f"{LOG_ROOT}/{experiment}/{name}/{runtime}.log"}
    return devices


def copy_log(target, path):
    data = run("docker", "exec", target["container"], "cat", target["log"], text=False)
    if not data.endswith(b"\n"):
        raise ValueError(f"{target['name']}: device log is incomplete.")
    path.write_bytes(data)


def carrier_snapshot(target, lane):
    device = f"eth{int(lane == 'b')}"
    rows = json.loads(ns(target["pid"], "ip", "-j", "link", "show", "dev", device))
    if len(rows) != 1 or rows[0]["ifindex"] != target["interfaces"][device]:
        raise ValueError(f"{target['name']}: interface identity changed during the experiment.")
    return "LOWER_UP" in rows[0]["flags"]


def change_suspension(route, suspend, source, lane):
    carrier_before = carrier_snapshot(source, lane)
    before = time.monotonic_ns()
    suspension(route, suspend)
    after = time.monotonic_ns()
    return {"before_ns": before, "after_ns": after, "suspend": suspend,
            "carrier_before": carrier_before, "carrier_after": carrier_snapshot(source, lane)}


def trace_stop(process):
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=45)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=15)


def start_trace(stack, program, output):
    with (output / "trace-runner.log").open("wb") as events:
        process = subprocess.Popen([sys.executable, "-B", str(program), "--ready", str(output / "run-ready.json"),
                                    "--output", str(output / "trace")], stdout=events, stderr=subprocess.STDOUT)
    stack.callback(trace_stop, process)
    end = time.monotonic() + 12
    while time.monotonic() < end:
        if process.poll() is not None:
            raise RuntimeError("Trace helper exited before readiness. See trace-runner.log.")
        if (output / "trace" / "ready.json").is_file():
            return process
        time.sleep(0.05)
    raise RuntimeError("Trace helper did not confirm readiness. See trace-runner.log.")


def capture_host_taps(stack, devices, temporary, first_index, project_id):
    points = []
    for node, target in devices.items():
        for lane, interface in target["host_taps"].items():
            tap = Path("/sys/class/net") / interface
            if (tap / "ifalias").read_text().strip() != project_id or not (tap / "tun_flags").is_file():
                raise ValueError(f"{interface}: expected the dedicated TAP of the measured project.")
            index = first_index + len(points)
            path = temporary / f"{index}.pcap"
            stats = temporary / f"{index}.log"
            with path.open("wb") as packets, stats.open("wb") as errors:
                process = subprocess.Popen(["tcpdump", "-n", "-i", interface, "-Q", "inout",
                                            "--time-stamp-precision=nano", "-U", "-s", "0", "-w", "-",
                                            GOOSE_FILTER], stdout=packets, stderr=errors)
            stack.callback(stop_capture, process)
            points.append(({"node": node, "role": f"host_lan_{lane}", "interface_id": index,
                            "interface": interface, "direction": "inout"}, path, stats, process))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        statements = [stats.read_text() for _, _, stats, _ in points]
        if any(process.poll() is not None for _, _, _, process in points):
            raise RuntimeError(f"Host TAP capture failed to open: {statements}")
        if all("listening on" in statement for statement in statements):
            return points
        time.sleep(0.05)
    raise RuntimeError("Host TAP capture did not confirm readiness at all points.")


def complete_capture(statistics):
    return all(row.get("dropped_by_kernel") == 0 and row.get("dropped_by_interface", 0) == 0
               and row["exit_code"] == 0 for row in statistics)


def scenario_file(path, publisher):
    last_action = make_scenario(path, publisher, 5)
    data = read_json(path)
    data["name"] = "GOOSE GNS3 PRP Suspend phases"
    write_json(path, data)
    return last_action


def run_timed(output, deployment, label, trace_program, host_taps, background_mode=None, background_rate=10,
              *, cancelled=None, progress=None, prepare=None, restore=None):
    from project_isolation import run_guard
    confirm_dev()
    project = confirm_project(deployment)
    output.mkdir()
    with run_guard(project["project_id"], output, prepare=prepare):
        try:
            return _run_timed(output, deployment, label, trace_program, host_taps, background_mode,
                              background_rate, cancelled=cancelled, progress=progress)
        finally:
            if restore is not None:
                restore()


def _run_timed(output, deployment, label, trace_program, host_taps, background_mode, background_rate,
               *, cancelled, progress):
    def update(stage, message):
        if progress is not None:
            progress(stage, message)

    def wait(stamp):
        if cancelled is None:
            return wait_for(stamp)
        if cancelled.wait(max(0, (stamp - time.monotonic_ns()) / 1e9)):
            raise InterruptedError("Прогон остановлен оператором.")

    confirm_dev()
    project, _, routes, _ = validate_deployment(deployment)
    plan = read_json(Path(project["path"]) / "goose-prp-plan.json")
    before = snapshot(deployment, plan, project)
    verify_gns3(plan, before)
    verify_linux(plan, before)
    write_json(output / "topology-before.json", before)
    devices = runtime_devices(deployment, output, before)
    publisher = deployment["nodes"][PUBLISHER]
    subscribers = [deployment["nodes"][name] for name in SUBSCRIBERS]
    source = devices[publisher]
    containers = {node: target["container"] for node, target in devices.items()}
    publisher_target = {publisher: source}
    write_json(output / "devices.json", devices)
    write_json(output / "run-ready.json", {"version": 1, "project_id": project["project_id"], "publisher": publisher,
                                           "subscribers": subscribers, "devices": devices})
    scenario = output / "scenario.json"
    last_action = scenario_file(scenario, publisher)
    _, _, actions = read_scenario(scenario)
    journal = output / "timed-plan.jsonl"
    options = SimpleNamespace(scenario=scenario, project=None, journal=journal, lead_ms=12000, check_targets=False)
    temporary = output / "points"
    temporary.mkdir()
    faults = []
    with ExitStack() as stack:
        points = capture_points(stack, devices, temporary, publisher, "prp")
        host_points = capture_host_taps(stack, devices, temporary, len(points), project["project_id"]) if host_taps else []
        bg_resources = stack.enter_context(ExitStack())
        monitor = deployment["nodes"]["uso-02"]
        bg_points = (capture_background(stack, temporary, len(points) + len(host_points), monitor, devices[monitor])
                     if background_mode is not None else [])
        trace = start_trace(stack, trace_program, output) if trace_program else None
        first_clock = clock_snapshot(containers)
        write_json(output / "clock-before.json", first_clock)
        counters_start = counters(devices)
        stop_background = (start_background(bg_resources, deployment, output, background_mode, background_rate)
                           if background_mode is not None else lambda: None)
        _, start, _ = timed_scenario.stage(options, resolved=(project["project_id"], actions, publisher_target),
                                           cancelled=cancelled)
        print(f"GNS3 PRP run armed at CLOCK_MONOTONIC {start}", flush=True)
        update("running", "Расписание загружено. Обе LAN работают.")
        for index, lane in enumerate(("a", "b")):
            route = routes[lane.upper()]
            wait(start + (4000 + index * 8000) * MS)
            restored = False
            try:
                down = change_suspension(route, True, source, lane)
                update("running", f"LAN {lane.upper()} приостановлена. Проверяется приём по второй LAN.")
                wait(start + (8000 + index * 8000) * MS)
                up = change_suspension(route, False, source, lane)
                restored = True
                update("running", f"LAN {lane.upper()} восстановлена.")
            finally:
                if not restored:
                    suspension(route, False)
            faults.append({"id": "fault_" + lane, "lane": lane, "link_id": route.rsplit("/", 1)[1],
                           "down": down, "up": up})
            write_json(output / "faults.json", {"mechanism": FAULT_MECHANISM, "faults": faults})
            print(f"GNS3 LAN {lane.upper()} suspended and restored", flush=True)

        publisher_log = output / f"{publisher}.log"
        wait(start + (last_action + 1000) * MS)
        copy_log(source, publisher_log)
        timing = timed_scenario.analyze(journal, {publisher: publisher_log})
        applies = [group["host_deadline_ns"] + row["apply_lateness_ns"][1]
                   for group in timing["groups"] for row in group["steps"] if row["status"] == "applied"]
        update("running", "Изменения выполнены. Записывается установившийся обмен.")
        wait(max([start + last_action * MS, *applies]) + IDLE_MS * MS)
        client = Path(timed_scenario.__file__).with_name("device_control_client.py").read_text(encoding="utf-8")
        update("finalizing", "Активная фаза завершена. Записывается хвост захвата.")
        active = ScenarioRuns.stop_active_traffic(client, publisher_target, stop_background, first_clock)
        write_json(output / "traffic-counters.json", {"initial": counters_start, "final": counters(devices),
                                                      "active_stop": active})
        wait(active["active_end_mono_ns"] + CAPTURE_TAIL_MS * MS)
        stop_mono, stop_wall, _ = capture_finish(points + host_points + bg_points, output)
        statistics = read_json(output / "capture-stats.json")
        complete = complete_capture(statistics[:len(points)])
        bg_resources.close()
        if trace and trace.poll() is None:
            trace.send_signal(signal.SIGINT)
        write_json(output / "clock-after.json", clock_snapshot(containers))
        for node, target in devices.items():
            copy_log(target, output / f"{node}.log")
        write_json(output / "timing.json", timed_scenario.analyze(journal, {publisher: publisher_log}))
        final = snapshot(deployment, plan, project)
        verify_gns3(plan, final)
        verify_linux(plan, final)
        if observed_containers(deployment) != {name: {key: devices[deployment["nodes"][name]][key]
                                                       for key in ("container", "pid")} for name in DEVICE_NAMES}:
            raise ValueError("Container identity changed during the experiment.")
        write_json(output / "topology-after.json", final)
        goose = read_json(output / f"{publisher}.config.json")["publications"][0]["goose"]
        manifest = {
            "version": 1, "mode": "prp", "topology_kind": "gns3-cloud-tap", "capture": "capture.pcapng",
            "publisher": publisher, "subscribers": subscribers, "stream": {
                key: goose[key] for key in ("appid", "gocb_ref", "dataset_ref", "conf_rev")},
            "points": [point for point, _, _, _ in points],
            "phases": network_phases(start, active["active_end_mono_ns"], faults, first_clock),
            "faults": faults, "fault_mechanism": FAULT_MECHANISM, "capture_complete": complete,
            "observer_start_mono_ns": first_clock["mono_after_ns"], "observer_stop_mono_ns": stop_mono,
            "capture_start_ns": first_clock["wall_ns"], "capture_stop_ns": stop_wall,
            "measurement_end_ns": active["active_end_ns"], "capture_tail_ms": CAPTURE_TAIL_MS,
            "active_after_last_change_ms": IDLE_MS, "background": "lan-" + background_mode
            if background_mode in {"a", "ab"} else "none", "project": project["project_id"],
            "dev_vm": str(DEV), "image_id": deployment["image_id"], "label": label,
            "scheduler_trace_exit_code": trace.returncode if trace else None,
            **({"host_points": [point for point, _, _, _ in host_points], "host_capture_complete": complete_capture(
                statistics[len(points):len(points) + len(host_points)])} if host_points else {}),
            **({"background_points": [point for point, _, _, _ in bg_points], "background_capture_complete":
                complete_capture(statistics[len(points) + len(host_points):])} if bg_points else {}),
        }
        manifest_path = output / "redundancy-manifest.json"
        write_json(manifest_path, manifest)
        for _, path, stats, _ in points + host_points + bg_points:
            path.unlink()
            stats.unlink()
        temporary.rmdir()
        if trace:
            trace_stop(trace)
            manifest["scheduler_trace_exit_code"] = trace.returncode
            write_json(manifest_path, manifest)
    print(f"GNS3 PRP evidence saved in {output}", flush=True)


def interrupted(_signum, _frame):
    raise InterruptedError("Run interrupted.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--experiment-label", default="gns3-prp-no-background")
    parser.add_argument("--trace-program", type=Path)
    parser.add_argument("--host-taps", action="store_true", help="capture eight additional OVS-facing TAP points")
    parser.add_argument("--controlled-load", choices=("none", "a", "ab"), help="include equal source and capture topology for a load series")
    parser.add_argument("--background-rate-mbps", type=int, default=10)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    try:
        if not 1 <= args.background_rate_mbps <= 20:
            raise ValueError("Background rate must be between 1 and 20 Mbit/s per LAN.")
        confirm_dev()
        deployment = read_json(args.deployment)
        lock_path = Path("/run/lock/goose-prp-dev-timed.lock")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            program = args.trace_program.resolve(strict=True) if args.trace_program else None
            run_timed(args.output.resolve(), deployment, args.experiment_label, program,
                      args.host_taps or args.controlled_load is not None, args.controlled_load, args.background_rate_mbps)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP GNS3 timed run: {error}\n")


if __name__ == "__main__":
    main()
