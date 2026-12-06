"""Run an isolated GOOSE redundancy or direct control experiment on the development VM."""

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from types import SimpleNamespace
from urllib.request import urlopen
from uuid import UUID, uuid4
from zipfile import ZipFile

from capture_goose_taps import GOOSE_FILTER
from live_link_probe import ACTIVE_RUN_CODE, remote_run
import ovs_failover_acceptance as failover
from reconcile_goose_capture import clock_snapshot
from run_scenario import read_scenario
from scenario_lifecycle import ScenarioRuns
import timed_scenario


DEV = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")
DEMO = "70513301-9584-4153-8d63-efad9f24c7f8"
DEMO_NODES = ("kc-01", "uso-01", "uso-02", "uso-03")
STREAM = "kc01.commands"
LOG_ROOT = "/opt/goose-device/artifacts/logs"
MS = 1_000_000
CAPTURE_TAIL_MS = 5000
IDLE_MS = 30_000
LANES = {"a": "eth0", "b": "eth1"}
LOGICAL = {"prp": "prp0", "hsr": "hsr0", "direct": "eth0"}
OVS_FAILOVER = ("rstp", "lacp")
OVS_OWNER = "goose-redundancy-run"
HSR_FILTER = " or (ether[12:2] = 0x892f) or ((ether[12:2] = 0x8100 or ether[12:2] = 0x88a8) and ether[16:2] = 0x892f)"


def command(*args, text=True, timeout=20):
    return subprocess.check_output(tuple(map(str, args)), text=text, timeout=timeout)


def ns(pid, *args):
    return command("nsenter", "-t", pid, "-n", *args)


def write_json(path, document):
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def demo_snapshot():
    names = {f"GNS3.{name}.{DEMO}" for name in DEMO_NODES}
    rows = command("docker", "ps", "-a", "--no-trunc", "--format", "{{.Names}} {{.ID}}").splitlines()
    containers = {name: cid for name, cid in (row.split() for row in rows) if name in names}
    state = {name: command("docker", "inspect", "--format", "{{.Id}} {{.State.Status}} {{.State.Pid}}",
                           cid).strip() for name, cid in containers.items()}
    with urlopen(f"http://127.0.0.1/v2/projects/{DEMO}", timeout=5) as response:
        status = json.load(response)["status"]
    return {"project_status": status, "containers": state}


def configure(reference, names, output, experiment, mode):
    devices = {}
    with ZipFile(reference) as archive:
        archived = json.loads(archive.read("devices.json"))
        source = {row["name"]: node for node, row in archived.items()}
        for name in names:
            config = json.loads(archive.read(f"{source[name]}.config.json"))
            config["device"]["interface"] = LOGICAL[mode]
            config["experiment"]["experiment_id"] = experiment
            key = "publications" if name == "kc-01" else "subscriptions"
            config[key] = [entry for entry in config[key] if entry["stream_id"] == STREAM]
            if len(config[key]) != 1:
                raise ValueError(f"{name}: expected one {STREAM} configuration.")
            config["subscriptions" if name == "kc-01" else "publications"] = []
            node = str(uuid4())
            target = {"name": name, "config": output / f"{node}.config.json"}
            write_json(target["config"], config)
            devices[node] = target
    return devices


def containers_for(stack, devices, token, image):
    for target in devices.values():
        name = target["name"]
        cid = command("docker", "run", "-d", "--network", "none", "--label", f"goose.redundancy={token}",
                      "--name", f"goose-isolated-{token}-{name}", "--mount",
                      f"type=bind,src={target['config']},dst=/bench.json,readonly", "--entrypoint", "sleep",
                      image, "infinity").strip()
        stack.callback(command, "docker", "rm", "-f", cid)
        pid = int(command("docker", "inspect", "--format", "{{.State.Pid}}", cid))
        target.update(container=cid, pid=pid, links={})


def move_link(peer, pid, local):
    command("ip", "link", "set", "dev", peer, "netns", pid)
    ns(pid, "ip", "link", "set", "dev", peer, "name", local)
    ns(pid, "ethtool", "-K", local, "rxvlan", "off")
    ns(pid, "ip", "link", "set", "dev", local, "up")


def clean_host_interface(name, token):
    if not (Path("/sys/class/net") / name).exists():
        return
    actual = (Path("/sys/class/net") / name / "ifalias").read_text().strip()
    if actual != token:
        raise RuntimeError(f"Owner changed for temporary interface {name}.")
    command("ip", "link", "del", "dev", name)


def launch_ovs_ports(stack, devices, token, bridge_selection, *, rstp=False, allowed_ports=None):
    for index, target in enumerate(devices.values()):
        links = {}
        for lane, bridge in bridge_selection(target).items():
            host = f"g{token}{index}{lane}h"
            peer = f"g{token}{index}{lane}p"
            command("ip", "link", "add", "name", host, "type", "veth", "peer", "name", peer)
            command("ip", "link", "set", "dev", host, "alias", token)
            stack.callback(clean_host_interface, host, token)
            if allowed_ports is not None:
                allowed_ports.add(host)
            move_link(peer, target["pid"], LANES[lane])
            command("ethtool", "-K", host, "rxvlan", "off")
            parameters = ["other_config:priority-tags=if-nonzero"]
            if rstp:
                parameters.append("other_config:rstp-port-admin-edge=true")
            command("ovs-vsctl", "add-port", bridge, host, "--", "set", "Port", host, *parameters)
            command("ip", "link", "set", "dev", host, "up")
            links[lane] = host
        target["links"] = links


def clean_bridge(bridge, token, allowed_ports):
    owner = command("ovs-vsctl", "--if-exists", "get", "Bridge", bridge, f"external_ids:{OVS_OWNER}").strip()
    if not owner:
        return
    ports = set(command("ovs-vsctl", "list-ports", bridge).splitlines())
    if owner.strip('"') != token or not ports <= allowed_ports:
        raise RuntimeError(f"Refusing to remove {bridge} after its owner or attachments changed.")
    command("ovs-vsctl", "del-br", bridge)


def launch_ovs(stack, devices, token, bridges):
    allowed_ports = set()
    for bridge in bridges.values():
        command("ovs-vsctl", "add-br", bridge, "--", "set", "Bridge", bridge, f"external_ids:{OVS_OWNER}={token}",
                "rstp_enable=false", "stp_enable=false")
        stack.callback(clean_bridge, bridge, token, allowed_ports)
        command("ip", "link", "set", "dev", bridge, "up")
    launch_ovs_ports(stack, devices, token, lambda _: bridges, allowed_ports=allowed_ports)


def clean_failover(token, resources):
    errors = []
    failover.cleanup(token, resources, errors)
    if errors:
        raise RuntimeError(f"Could not clean up OVS comparison resources: {errors}")


def launch_failover(stack, devices, token, topology, output):
    resources = {"planned_bridges": [], "allowed_ports": set(), "owned_bridges": set(), "namespaces": {}, "links": {}}
    stack.callback(clean_failover, token, resources)
    layout = failover.build(topology, token, resources, add_probe_endpoints=False)
    buses = layout["bridges"]
    for bridge in buses:
        command("ip", "link", "set", "dev", bridge, "up")
    launch_ovs_ports(stack, devices, token, lambda target: {"a": buses[target["name"] != "kc-01"]},
                     rstp=topology == "rstp", allowed_ports=resources["allowed_ports"])
    layout["edges"] = {node: target["links"]["a"] for node, target in devices.items()}
    transport = list(layout["bonds"]) or [port for wire in layout["wires"].values() for port in wire]
    for port in transport:
        failover.ovs("set", "Port", port, "other_config:priority-tags=if-nonzero")
    with (output / "convergence.jsonl").open("w", encoding="utf-8") as diagnostics:
        failover.settle(topology, layout, set(layout["wires"]), resources, diagnostics)
    return layout, resources["links"]


def launch_ring(stack, devices, token):
    ring = list(devices.items())
    for index, (left, right) in enumerate(zip(ring, ring[1:] + ring[:1])):
        left_node, left_target = left
        right_node, right_target = right
        pair = (f"g{token}{index}l", f"g{token}{index}r")
        command("ip", "link", "add", "name", pair[0], "type", "veth", "peer", "name", pair[1])
        for name in pair:
            # Once moved, Docker namespace removal owns the interface lifetime.
            stack.callback(subprocess.run, ["ip", "link", "del", "dev", name], capture_output=True, timeout=5)
        move_link(pair[0], left_target["pid"], "eth1")
        move_link(pair[1], right_target["pid"], "eth0")
        left_target["links"]["b"] = {"peer": right_node, "pid": right_target["pid"], "interface": "eth0"}
        right_target["links"]["a"] = {"peer": left_node, "pid": left_target["pid"], "interface": "eth1"}


def start_redundancy(devices, mode):
    if mode == "direct":
        return
    protocol = ("proto", "1") if mode == "prp" else ("proto", "0", "version", "1")
    for target in devices.values():
        pid = target["pid"]
        ns(pid, "ip", "link", "add", "name", LOGICAL[mode], "type", "hsr", "slave1", "eth0", "slave2", "eth1",
           *protocol)
        ns(pid, "ip", "link", "set", "dev", LOGICAL[mode], "up")


def attach_status(devices, bridges, mode):
    switches = {}
    for lane, bridge in bridges.items():
        expected = {target["links"][lane] for target in devices.values()}
        actual = set(command("ovs-vsctl", "list-ports", bridge).splitlines())
        if actual != expected:
            raise ValueError(f"Unexpected attachments on {bridge}.")
        datapath = {}
        for port in sorted(actual):
            ofport = int(command("ovs-vsctl", "get", "Interface", port, "ofport"))
            priority_tags = command("ovs-vsctl", "get", "Port", port, "other_config:priority-tags").strip()
            if ofport < 1 or priority_tags.strip('"') != "if-nonzero":
                raise ValueError(f"OVS port {port} is not ready or configured to preserve priority tags.")
            datapath[port] = {"ofport": ofport, "priority_tags": priority_tags.strip('"')}
        switches[lane] = {"bridge": bridge, "ports": datapath}
    endpoints = {}
    for node, target in devices.items():
        interfaces = json.loads(ns(target["pid"], "ip", "-d", "-j", "link", "show"))
        endpoints[node] = {"name": target["name"], "host_ports": target["links"], "interfaces": interfaces}
        for lane in target["links"]:
            if not carrier(target, lane):
                raise ValueError(f"{target['name']}: LAN {lane} is down before the run.")
    return {"mode": mode, "bridges": switches, "endpoints": endpoints,
            "ovs_version": command("ovs-vsctl", "--version").splitlines()[0]}


def start_application(target):
    cid = target["container"]
    command("docker", "exec", "-d", "-e", "GOOSE_LIVE_RX=1", cid, "/usr/local/bin/goose-device",
            "--config", "/bench.json", "--control-dir", "/run/goose-device-control")
    until = time.monotonic() + 5
    while time.monotonic() < until:
        try:
            run = remote_run(["docker", "exec", "-i", cid, "python3", "-", LOG_ROOT, "/proc", target["name"]],
                             source=ACTIVE_RUN_CODE).strip()
        except subprocess.CalledProcessError as error:
            last_error = error.stderr
            time.sleep(0.15)
        else:
            config = json.loads(target["config"].read_text(encoding="utf-8"))
            return {"container": cid, "name": target["name"], "run": run,
                    "log": f"{LOG_ROOT}/{config['experiment']['experiment_id']}/{target['name']}/{run}.log"}
    raise RuntimeError(f"{target['name']}: device runtime did not open a log. {last_error}")


def stop_capture(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=10)


def capture_points(stack, devices, temporary, publisher, mode):
    points = []
    for node, target in devices.items():
        transmit = node == publisher
        direction = "out" if transmit else "in"
        logical = "logical_tx" if transmit else "logical_rx"
        roles = [(logical, LOGICAL[mode])]
        if mode != "direct":
            roles.extend(("lan_" + lane, iface) for lane, iface in LANES.items())
        for role, iface in roles:
            index = len(points)
            path = temporary / f"{index}.pcap"
            stats = temporary / f"{index}.log"
            with path.open("wb") as packets, stats.open("wb") as errors:
                proc = subprocess.Popen(["nsenter", "-t", str(target["pid"]), "-n", "tcpdump", "-n", "-i", iface,
                                         "-Q", direction, "--time-stamp-precision=nano", "-U", "-s", "0", "-w", "-",
                                         GOOSE_FILTER + (HSR_FILTER if mode == "hsr" and role.startswith("lan_") else "")],
                                        stdout=packets, stderr=errors)
            stack.callback(stop_capture, proc)
            points.append(({"node": node, "role": role, "interface_id": index, "interface": iface,
                            "direction": direction}, path, stats, proc))
    until = time.monotonic() + 5
    while time.monotonic() < until:
        statements = [stats.read_text() for _, _, stats, _ in points]
        if any(proc.poll() is not None for _, _, _, proc in points):
            raise RuntimeError(f"Capture failed to open: {statements}")
        if all("listening on" in statement for statement in statements):
            return points
        time.sleep(0.05)
    raise RuntimeError("Capture did not confirm readiness at all points.")


def capture_finish(points, folder):
    stop_mono = time.monotonic_ns()
    stop_wall = time.time_ns()
    for _, _, _, proc in points:
        if proc.poll() is not None:
            raise RuntimeError("Capture exited before the observation window closed.")
        proc.send_signal(signal.SIGINT)
    rows = []
    for point, _, stats, proc in points:
        code = proc.wait(timeout=10)
        details = stats.read_text()
        pairs = re.findall(r"^(\d+) packets? (captured|received by filter|dropped by kernel|dropped by interface)$",
                           details, re.MULTILINE)
        rows.append({**point, **{key.replace(" ", "_"): int(value) for value, key in pairs},
                     "exit_code": code, "diagnostics": details})
    with (folder / "capture.pcapng").open("wb") as output:
        subprocess.run(["mergecap", "-I", "none", "-w", "-", *(str(path) for _, path, _, _ in points)],
                       stdout=output, check=True, timeout=30)
    complete = all(row.get("dropped_by_kernel") == 0 and row.get("dropped_by_interface", 0) == 0
                   and row["exit_code"] == 0 for row in rows)
    write_json(folder / "capture-stats.json", rows)
    return stop_mono, stop_wall, complete


def wait_for(stamp):
    while (remaining := stamp - time.monotonic_ns()) > 0:
        time.sleep(remaining / 1e9)


def carrier(target, lane):
    attached = target["links"][lane]
    if isinstance(attached, dict) and "observe" in attached:
        reply = command("ip", "-j", "link", "show", "dev", attached["observe"])
    else:
        reply = ns(target["pid"], "ip", "-j", "link", "show", "dev", LANES[lane])
    link, = json.loads(reply)
    return "LOWER_UP" in link["flags"]


def change_carrier(target, lane, up):
    before = time.monotonic_ns()
    if carrier(target, lane) == up:
        raise ValueError(f"LAN {lane}: initial state differs from the fault plan.")
    link = target["links"][lane]
    state = "up" if up else "down"
    if isinstance(link, str):
        command("ip", "link", "set", "dev", link, state)
    elif "observe" in link:
        command("ip", "link", "set", "dev", link["interface"], state)
    else:
        ns(link["pid"], "ip", "link", "set", "dev", link["interface"], state)
    limit = time.monotonic_ns() + 1_000 * MS
    while time.monotonic_ns() < limit:
        if carrier(target, lane) == up:
            return {"before_ns": before, "after_ns": time.monotonic_ns(), "carrier": int(up)}
        time.sleep(0.02)
    raise RuntimeError(f"LAN {lane}: the device did not observe the requested carrier state.")


def make_scenario(scenario, publisher, batches):
    actions = []
    for offset in range(batches):
        for step in (500, 1500, 2500):
            value = len(actions) % 2 == 0
            actions.append({"at_ms": offset * 4000 + step, "node": publisher, "stream": STREAM,
                            "values": {"command_1": value, "command_2": value}})
    write_json(scenario, {"version": 1, "name": "GOOSE isolated carrier phases", "actions": actions})
    return actions[-1]["at_ms"]


def network_phases(start, end, faults, anchor):
    rows = []
    wall_offset = anchor["wall_ns"] - (anchor["mono_after_ns"] + anchor["mono_before_ns"]) // 2

    def phase(identity, lower, upper, blocked=None):
        # Exclude the time uncertainty around each observed carrier transition.
        rows.append({"id": identity, "start_ns": lower + wall_offset, "end_ns": upper + wall_offset,
                     "start_mono_ns": lower, "end_mono_ns": upper,
                     "lan_a_up": blocked != "a", "lan_b_up": blocked != "b"})

    name = "baseline"
    for fault in faults:
        phase(name, start, fault["down"]["before_ns"] - MS)
        phase(fault["id"], fault["down"]["after_ns"] + MS, fault["up"]["before_ns"] - MS, fault["lane"])
        start = fault["up"]["after_ns"] + MS
        name = "after_" + fault["id"]
    phase(name, start, end)
    return rows


def counters(devices):
    result = {}
    for node, target in devices.items():
        result[node] = {}
        for lane, attached in target["links"].items():
            before = time.monotonic_ns()
            prefix = [] if isinstance(attached, str) else ["nsenter", "-t", target["pid"], "-n"]
            port = attached if isinstance(attached, str) else LANES[lane]
            link = json.loads(command(*prefix, "ip", "-s", "-j", "link", "show", "dev", port))
            qdisc = json.loads(command(*prefix, "tc", "-s", "-j", "qdisc", "show", "dev", port))
            result[node][lane] = {"link": link, "qdisc": qdisc, "sample_bounds_mono_ns": [before, time.monotonic_ns()]}
    return result


def run(args):
    bios = UUID(Path("/sys/class/dmi/id/product_uuid").read_text().strip())
    if os.geteuid() != 0 or DEV not in (bios, UUID(bytes_le=bios.bytes)):
        raise ValueError("Use sudo only on GNS3 VM GOOSE Dev.")
    output = args.output.resolve()
    if output.parent.parent != Path("/var/tmp") or not output.parent.name.startswith("goose-prp-"):
        raise ValueError("Use a new output directory under /var/tmp/goose-prp-*/.")
    if not re.fullmatch(r"[0-9A-Za-z_-]+", output.name):
        raise ValueError("Invalid output folder name.")
    image = command("docker", "image", "inspect", "--format", "{{.Id}}", args.image).strip()
    topology = args.mode
    mode = "direct" if topology in OVS_FAILOVER else topology
    names = DEMO_NODES[:args.subscribers + 1]
    output.mkdir()
    token = uuid4().hex[:8]
    project = str(uuid4())
    temporary = output / "points"
    temporary.mkdir()
    devices = configure(args.reference, names, output, topology + "-" + token, mode)
    publisher = next(iter(devices))
    batches = 3 if args.subscribers == 1 else 5
    if topology == "direct":
        lanes = ""
    elif topology == "rstp" or args.subscribers == 1:
        lanes = "a"
    else:
        lanes = "ab"
    scenario = output / "scenario.json"
    last_action = make_scenario(scenario, publisher, batches)
    reference_hash = sha256(args.reference.read_bytes()).hexdigest()
    bridge_lanes = {"prp": "ab", "direct": "a", "hsr": ""}
    bridges = {lane: f"gb{token}{lane}" for lane in bridge_lanes[mode] if topology not in OVS_FAILOVER}
    demo_before = demo_snapshot()
    try:
        with ExitStack() as stack:
            containers_for(stack, devices, token, image)
            failover_layout = None
            fault_target = devices[publisher]
            if topology in OVS_FAILOVER:
                failover_layout, link_ids = launch_failover(stack, devices, token, topology, output)
                fault_target = {"links": {key: {"interface": ports[0], "observe": ports[1]}
                                          for key, ports in failover_layout["wires"].items()}}
            elif bridges:
                launch_ovs(stack, devices, token, bridges)
            else:
                launch_ring(stack, devices, token)
            start_redundancy(devices, mode)
            attached = attach_status(devices, bridges, mode)
            write_json(output / "topology.json", {**attached, "topology_kind": topology, "transit": failover_layout})
            points = capture_points(stack, devices, temporary, publisher, mode)
            runtimes = {node: start_application(target) for node, target in devices.items()}
            write_json(output / "devices.json", runtimes)
            journal = output / "timed-plan.jsonl"
            containers = {node: row["container"] for node, row in runtimes.items()}
            first_clock = clock_snapshot(containers)
            write_json(output / "clock-before.json", first_clock)
            observer_start = first_clock["mono_after_ns"]
            counters_start = counters(devices)
            _, _, actions = read_scenario(scenario)
            options = SimpleNamespace(scenario=scenario, project=None, journal=journal, lead_ms=12000,
                                      check_targets=False)
            publisher_target = {publisher: runtimes[publisher]}
            _, start, _ = timed_scenario.stage(options, resolved=(project, actions, publisher_target))
            print(f"Run armed on {len(devices)} isolated devices", flush=True)
            faults, convergence = [], []
            for index, lane in enumerate(lanes):
                wait_for(start + (4000 + index * 8000) * MS)
                if failover_layout:
                    failover.owned_links(failover_layout["wires"][lane], link_ids)
                down = change_carrier(fault_target, lane, False)
                if failover_layout:
                    wait_for(start + (7200 + index * 8000) * MS)
                    sample = failover.snapshot(topology, failover_layout, link_ids)
                    expected = set(failover_layout["wires"]) - {lane}
                    convergence.append({"lane": lane, "event": "down", "match": failover.expected_state(
                        topology, failover_layout, sample, expected), "sample": sample})
                wait_for(start + (8000 + index * 8000) * MS)
                if failover_layout:
                    failover.owned_links(failover_layout["wires"][lane], link_ids)
                up = change_carrier(fault_target, lane, True)
                if failover_layout:
                    wait_for(start + (11200 + index * 8000) * MS)
                    sample = failover.snapshot(topology, failover_layout, link_ids)
                    expected = set(failover_layout["wires"])
                    convergence.append({"lane": lane, "event": "up", "match": failover.expected_state(
                        topology, failover_layout, sample, expected), "sample": sample})
                faults.append({"id": "fault_" + lane, "lane": lane, "down": down, "up": up})
                print(f"Confirmed carrier cut and restoration on {lane.upper()}", flush=True)
            if convergence:
                write_json(output / "convergence.json", convergence)

            last_log = output / f"{publisher}.log"
            wait_for(start + (last_action + 1000) * MS)
            target = runtimes[publisher]
            last_log.write_bytes(command("docker", "exec", target["container"], "cat", target["log"], text=False))
            timing = timed_scenario.analyze(journal, {publisher: last_log})
            apply = [group["host_deadline_ns"] + row["apply_lateness_ns"][1]
                     for group in timing["groups"] for row in group["steps"] if row["status"] == "applied"]
            wait_for(max([start + last_action * MS, *apply]) + IDLE_MS * MS)
            control = Path(timed_scenario.__file__).with_name("device_control_client.py").read_text(encoding="utf-8")
            active = ScenarioRuns.stop_active_traffic(control, publisher_target, lambda: None, first_clock)
            counters_end = counters(devices)
            write_json(output / "traffic-counters.json", {"initial": counters_start, "final": counters_end,
                                                          "active_stop": active})
            wait_for(active["active_end_mono_ns"] + CAPTURE_TAIL_MS * MS)
            stop_mono, stop_utc, complete = capture_finish(points, output)
            last_clock = clock_snapshot(containers)
            write_json(output / "clock-after.json", last_clock)
            for node, target in runtimes.items():
                (output / f"{node}.log").write_bytes(command("docker", "exec", target["container"], "cat",
                                                             target["log"], text=False))
            write_json(output / "timing.json", timed_scenario.analyze(journal, {publisher: last_log}))
            goose = json.loads(devices[publisher]["config"].read_text(encoding="utf-8"))["publications"][0]["goose"]
            stream = {key: goose[key] for key in ("appid", "gocb_ref", "dataset_ref", "conf_rev")}
            phases = network_phases(start, active["active_end_mono_ns"], faults, first_clock)
            write_json(output / "redundancy-manifest.json", {
                "version": 1, "mode": mode, "topology_kind": topology, "capture": "capture.pcapng", "publisher": publisher,
                "subscribers": [node for node in devices if node != publisher], "stream": stream,
                "points": [point for point, _, _, _ in points], "phases": phases, "faults": faults,
                "capture_complete": complete, "observer_start_mono_ns": observer_start,
                "observer_stop_mono_ns": stop_mono, "capture_start_ns": first_clock["wall_ns"],
                "capture_stop_ns": stop_utc,
                "measurement_end_ns": active["active_end_ns"], "capture_tail_ms": CAPTURE_TAIL_MS,
                "active_after_last_change_ms": IDLE_MS, "background": "none", "image_id": image,
                "reference_sha256": reference_hash, "project": project,
            })
            for _, path, stats, _ in points:
                path.unlink()
                stats.unlink()
            temporary.rmdir()
    finally:
        demo_after = demo_snapshot()
        write_json(output / "isolation.json", {"dev_vm": str(DEV), "demo_before": demo_before,
                                               "demo_after": demo_after, "unchanged": demo_before == demo_after})
    print(f"GOOSE {topology.upper()} evidence saved in {output}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True, help="Reference control ZIP with device profiles")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--subscribers", type=int, choices=(1, 3), required=True)
    parser.add_argument("--image", required=True, help="Already built local Docker image")
    parser.add_argument("--mode", choices=(*LOGICAL, *OVS_FAILOVER), default="prp")
    parser.add_argument("--run", action="store_true", required=True)
    options = parser.parse_args()
    try:
        run(options)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
