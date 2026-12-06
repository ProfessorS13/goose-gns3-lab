"""Run the five-phase GOOSE scenario on the actual goose-hsr-dev GNS3 links."""

import argparse
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace


def load_deployer():
    filename = Path(__file__).with_name("deploy-goose-hsr-gns3.py")
    spec = importlib.util.spec_from_file_location("goose_hsr_gns3_deploy", filename)
    deployer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deployer)
    return deployer


def runtime_devices(tools, hsr, deployment, observed, output):
    from goose_prp_gns3_timed import process_identity
    from live_link_probe import ACTIVE_RUN_CODE, remote_run

    devices = {}
    for name in hsr.POSITIONS:
        target = observed[name]
        cid = target["container"]
        node = target["node_id"]
        profile = tools.run("docker", "exec", cid, "cat", f"{hsr.VOLUME}/device.json", text=False)
        hsr.require(hsr.sha256(profile).hexdigest() == deployment["configuration_sha256"][name],
                    f"{name}: GOOSE configuration changed.")
        (output / f"{node}.config.json").write_bytes(profile)
        experiment = json.loads(profile)["experiment"]["experiment_id"]
        log_root = f"{hsr.VOLUME}/logs"
        runtime = remote_run(["docker", "exec", "-i", cid, "python3", "-", log_root, "/proc", name],
                             source=ACTIVE_RUN_CODE).strip()
        devices[node] = {**target, **process_identity(cid, runtime), "name": name, "run": runtime,
                         "pid": target["host_pid"], "links": {"a": {}, "b": {}},
                         "log": f"{log_root}/{experiment}/{name}/{runtime}.log"}
    return devices


def port_info(tools, hsr, device, adapter):
    pid = device["host_pid"]
    iface = f"eth{adapter}"
    hsr.require(Path(f"/proc/{pid}/ns/net").stat().st_ino == device["netns_inode"],
                f"Network namespace changed for {device['node_id']}.")
    row, = json.loads(tools.run("nsenter", "-t", pid, "-n", "ip", "-j", "link", "show", "dev", iface))
    hsr.require(row["ifindex"] == device["interfaces"][iface], f"{device['node_id']}: {iface} changed.")
    return {"node_id": device["node_id"], "netns_inode": device["netns_inode"], "ifindex": row["ifindex"],
            "interface": iface, "up": "UP" in row["flags"], "carrier": "LOWER_UP" in row["flags"]}


def link_change(tools, hsr, deployment, edge, devices, *, up, recover=False, before_mutation=None):
    from goose_prp_gns3_acceptance import suspension

    hsr.require(edge in {"A", "B"}, "Only the two links adjacent to the publisher are fault targets.")
    _, _, links = hsr.checked_layout(tools, deployment)
    link = links[edge]
    ends = [(devices[name], adapter) for name, adapter in hsr.EDGES[edge]]
    route = f"projects/{deployment['project_id']}/links/{link['link_id']}"
    before_ns = time.monotonic_ns()
    before = [port_info(tools, hsr, device, adapter) for device, adapter in ends]
    if not recover:
        hsr.require(link["suspend"] is up and not link["capturing"]
                    and all(row["up"] is not up and row["carrier"] is not up for row in before),
                    f"Ring edge {edge} does not match the starting state of the fault step.")
    elif link["capturing"]:
        raise ValueError(f"Ring edge {edge} is being captured manually. Refusing to change it during recovery.")
    if before_mutation is not None:
        before_mutation()
    if not up:
        suspension(route, True)
    for device, adapter in ends:
        current = port_info(tools, hsr, device, adapter)
        if current["up"] is not up:
            tools.run("nsenter", "-t", device["host_pid"], "-n", "ip", "link", "set", "dev",
                      current["interface"], "up" if up else "down")
    if up:
        suspension(route, False)
    until = time.monotonic() + 2
    while True:
        after = [port_info(tools, hsr, device, adapter) for device, adapter in ends]
        api_status = tools.api("GET", route)
        if api_status["suspend"] is not up and all(row["up"] is up and row["carrier"] is up for row in after):
            return {"before_ns": before_ns, "after_ns": time.monotonic_ns(), "carrier": int(up),
                    "link_id": link["link_id"], "suspend": api_status["suspend"],
                    "endpoints_before": before, "endpoints_after": after}
        if time.monotonic() >= until:
            raise RuntimeError(f"GNS3 did not confirm Suspend/Resume and Linux carrier at both ends of ring edge {edge}.")
        time.sleep(.025)


def stable_devices(devices):
    return {name: {**device, "logical": {key: value for key, value in device["logical"].items()
                                        if key != "seq_nr"}}
            for name, device in devices.items()}


def restore_service(tools, hsr, receipt, deployment):
    _, _, links = hsr.checked_layout(tools, deployment)
    hsr.require(not any(link["capturing"] or link["suspend"] for link in links.values()),
                "Unexpected manual capture or suspension. Refusing to restart the HSR project.")
    hsr.project_request(tools, deployment, "POST", "/nodes/stop", {})
    until = time.monotonic() + 12
    while time.monotonic() < until:
        _, nodes, _ = hsr.checked_layout(tools, deployment)
        if all(node["status"] == "stopped" for node in nodes.values()):
            hsr.start(tools, receipt, deployment)
            return
        time.sleep(.2)
    raise RuntimeError("GNS3 did not confirm that all dedicated HSR nodes stopped.")


def scenario_run(tools, hsr, deployment, receipt, output, *, cancelled=None, progress=print):
    from project_isolation import run_guard
    tools.confirm_dev()
    project = hsr.checked_project(tools, deployment)
    output.mkdir()
    with run_guard(project["project_id"], output):
        return _scenario_run(tools, hsr, deployment, receipt, output, cancelled=cancelled, progress=progress)


def _scenario_run(tools, hsr, deployment, receipt, output, *, cancelled, progress):
    from goose_prp_gns3_timed import copy_log
    from goose_redundancy_run import (CAPTURE_TAIL_MS, IDLE_MS, MS, capture_finish, capture_points, counters,
                                      make_scenario, network_phases, wait_for)
    from reconcile_goose_capture import clock_snapshot
    from run_scenario import read_scenario
    from scenario_lifecycle import ScenarioRuns
    import timed_scenario

    def wait(stamp):
        if cancelled is None:
            return wait_for(stamp)
        if cancelled.wait(max(0, (stamp - time.monotonic_ns()) / 1e9)):
            raise InterruptedError("Прогон HSR остановлен оператором.")

    project, links, observed = hsr.snapshot(tools, deployment)
    hsr.require(not any(link["capturing"] or link["suspend"] for link in links.values()),
                "Resume the four HSR links and stop manual captures before the timed run.")
    tools.write_json(output / "topology-before.json", {"project": project, "links": links, "devices": observed})
    points_directory = output / "points"
    points_directory.mkdir()
    devices = runtime_devices(tools, hsr, deployment, observed, output)
    publisher = deployment["nodes"]["kc-01"]
    source = devices[publisher]
    targets = {publisher: source}
    containers = {node: target["container"] for node, target in devices.items()}
    tools.write_json(output / "devices.json", devices)
    scenario = output / "scenario.json"
    last_action = make_scenario(scenario, publisher, 5)
    spec = tools.read_json(scenario)
    tools.write_json(scenario, {**spec, "name": "GOOSE GNS3 HSR ring edge failure phases"})
    _, _, actions = read_scenario(scenario)
    journal = output / "timed-plan.jsonl"
    options = SimpleNamespace(scenario=scenario, project=None, journal=journal, lead_ms=12000, check_targets=False)
    entered_stage = False
    try:
        with ExitStack() as stack:
            points = capture_points(stack, devices, points_directory, publisher, "hsr")
            first = clock_snapshot(containers)
            tools.write_json(output / "clock-before.json", first)
            start_counters = counters(devices)
            entered_stage = True
            _, start, _ = timed_scenario.stage(options, resolved=(project["project_id"], actions, targets),
                                               cancelled=cancelled)
            progress("Расписание HSR загружено. Кольцо замкнуто.")
            faults = []
            for index, edge in enumerate(("A", "B")):
                wait(start + (4000 + index * 8000) * MS)
                with ExitStack() as recovery:
                    def on_mutation():
                        recovery.callback(link_change, tools, hsr, deployment, edge, observed, up=True, recover=True)

                    down = link_change(tools, hsr, deployment, edge, observed, up=False, before_mutation=on_mutation)
                    progress(f"Линия {edge} отключена в GNS3. Carrier на обоих концах отсутствует.")
                    wait(start + (8000 + index * 8000) * MS)
                    up = link_change(tools, hsr, deployment, edge, observed, up=True)
                    recovery.pop_all()
                lane = edge.lower()
                faults.append({"id": "fault_" + lane, "lane": lane, "link_id": links[edge]["link_id"],
                               "down": down, "up": up})
                tools.write_json(output / "faults.json", {"mechanism": "carrier", "faults": faults})
                progress(f"Линия {edge} восстановлена. Carrier подтверждён на обоих концах.")

            publisher_log = output / f"{publisher}.log"
            wait(start + (last_action + 1000) * MS)
            copy_log(source, publisher_log)
            timing = timed_scenario.analyze(journal, {publisher: publisher_log})
            applies = [group["host_deadline_ns"] + step["apply_lateness_ns"][1]
                       for group in timing["groups"] for step in group["steps"] if step["status"] == "applied"]
            progress("Выполнены изменения DataSet. Записывается установившийся обмен.")
            wait(max([start + last_action * MS, *applies]) + IDLE_MS * MS)
            control = Path(timed_scenario.__file__).with_name("device_control_client.py").read_text(encoding="utf-8")
            active = ScenarioRuns.stop_active_traffic(control, targets, lambda: None, first)
            tools.write_json(output / "traffic-counters.json", {"initial": start_counters, "final": counters(devices),
                                                                 "active_stop": active})
            wait(active["active_end_mono_ns"] + CAPTURE_TAIL_MS * MS)
            stop_mono, stop_wall, complete = capture_finish(points, output)
            tools.write_json(output / "clock-after.json", clock_snapshot(containers))
            for node, device in devices.items():
                copy_log(device, output / f"{node}.log")
            tools.write_json(output / "timing.json", timed_scenario.analyze(journal, {publisher: publisher_log}))
            _, final_links, final_devices = hsr.snapshot(tools, deployment)
            tools.write_json(output / "topology-after.json", {"project": project, "links": final_links,
                                                               "devices": final_devices})
            hsr.require(stable_devices(final_devices) == stable_devices(observed)
                        and all(not link["suspend"] and not link["capturing"] for link in final_links.values()),
                        "GNS3 state or container identity changed during the timed run.")
            goose = tools.read_json(output / f"{publisher}.config.json")["publications"][0]["goose"]
            tools.write_json(output / "redundancy-manifest.json", {
                "version": 1, "mode": "hsr", "topology_kind": "gns3-docker-udp", "capture": "capture.pcapng",
                "publisher": publisher, "subscribers": [node for node in devices if node != publisher],
                "stream": {key: goose[key] for key in ("appid", "gocb_ref", "dataset_ref", "conf_rev")},
                "points": [point for point, _, _, _ in points],
                "phases": network_phases(start, active["active_end_mono_ns"], faults, first),
                "faults": faults, "fault_mechanism": "carrier", "capture_complete": complete,
                "observer_start_mono_ns": first["mono_after_ns"], "observer_stop_mono_ns": stop_mono,
                "capture_start_ns": first["wall_ns"], "capture_stop_ns": stop_wall,
                "measurement_end_ns": active["active_end_ns"], "capture_tail_ms": CAPTURE_TAIL_MS,
                "active_after_last_change_ms": IDLE_MS, "background": "none", "project": project["project_id"],
                "dev_vm": str(tools.DEV), "image_id": deployment["image_id"],
            })
            for _, path, statistics, _ in points:
                path.unlink()
                statistics.unlink()
            points_directory.rmdir()
    finally:
        if entered_stage:
            restore_service(tools, hsr, receipt, deployment)


def interrupted(_number, _frame):
    raise InterruptedError("Прогон HSR прерван.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--deployment", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if os.name != "posix":
        parser.exit(1, "GNS3 HSR timed run must be launched on GNS3 VM GOOSE Dev.\n")
    import fcntl

    sys.path.insert(0, str(args.repo.resolve(strict=True) / "tools"))
    import goose_prp_gns3 as tools

    hsr = load_deployer()
    signal.signal(signal.SIGTERM, interrupted)
    try:
        hsr.require(os.geteuid() == 0, "Use sudo only on GNS3 VM GOOSE Dev.")
        tools.confirm_dev()
        receipt = args.deployment.resolve(strict=True)
        deployment = tools.read_json(receipt)
        hsr.require(deployment["stage"] == "running", "The deployment is not running. Use the HSR deployer start command.")
        output = args.output.resolve()
        project = hsr.checked_project(tools, deployment)
        hsr.require(output.parent.is_dir() and output.name not in {"", ".", ".."} and not output.exists()
                    and (output.is_relative_to(Path(project["path"]) / "goose-hsr-runs")
                         or output.is_relative_to(Path("/var/tmp"))),
                    "Use a new output directory under this HSR project or /var/tmp.")
        fd = os.open("/run/lock/goose-hsr-dev-timed.lock", os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            scenario_run(tools, hsr, deployment, receipt, output, progress=lambda message: print(message, flush=True))
        print(f"GOOSE HSR evidence saved in {output}", flush=True)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"GNS3 HSR timed run: {error}\n")


if __name__ == "__main__":
    main()
