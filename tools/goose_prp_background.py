"""Prepare temporary, isolated background sources for one timed GNS3 PRP run."""

import json
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

from goose_prp_background_source import destination
from goose_prp_gns3 import OWNER, ovs, read_json, run, write_json
from goose_redundancy_run import stop_capture


LANES = ("a", "b")
DESTINATIONS = {lane: destination(lane).hex(":") for lane in LANES}
FRAME_BYTES = 1200
ROOT_LINK = Path("/sys/class/net")
ROOT_NETNS = Path("/run/netns")
PORT_OWNER = "goose-prp-background"


def ns_identity(name):
    stat = (ROOT_NETNS / name).stat()
    return stat.st_dev, stat.st_ino


def delete_ns(name, identity):
    if not (ROOT_NETNS / name).exists():
        return
    if ns_identity(name) != identity:
        raise ValueError(f"Background namespace identity changed: {name}.")
    run("ip", "netns", "del", name)


def delete_veth(name, ifindex):
    interface = ROOT_LINK / name
    if not interface.exists():
        return
    if int((interface / "ifindex").read_text()) != ifindex:
        raise ValueError(f"Background interface identity changed: {name}.")
    run("ip", "link", "del", "dev", name)


def delete_port(bridge, name, token):
    current = ovs("--if-exists", "get", "Port", name, f"external_ids:{PORT_OWNER}").strip('"')
    if not current:
        return
    if current != token or ovs("port-to-br", name) != bridge:
        raise ValueError(f"Background port ownership or bridge changed: {name}.")
    ovs("del-port", bridge, name)


def attach(stack, deployment, token):
    result = {}
    for lane in LANES:
        network = deployment["networks"][lane.upper()]
        bridge = network["bridge"]
        if (ovs("get", "Bridge", bridge, f"external_ids:{OWNER}").strip('"') != deployment["project_id"]
                or set(ovs("list-ports", bridge).splitlines()) != set(network["ports"].values())):
            raise ValueError(f"LAN {lane.upper()}: bridge ownership or ports do not match the deployment.")
        namespace, host, peer = (f"goose-prp-bg-{token}-{lane}", f"bg{token}{lane}h", f"bg{token}{lane}n")
        run("ip", "netns", "add", namespace)
        stack.callback(delete_ns, namespace, ns_identity(namespace))
        run("ip", "link", "add", "name", host, "type", "veth", "peer", "name", peer)
        stack.callback(delete_veth, host, int((ROOT_LINK / host / "ifindex").read_text()))
        run("ip", "link", "set", "dev", peer, "netns", namespace)
        run("ip", "-n", namespace, "link", "set", "dev", peer, "alias", token)
        run("ip", "-n", namespace, "link", "set", "dev", peer, "up")
        run("ip", "link", "set", "dev", host, "up")
        ovs("add-port", bridge, host, "--", "set", "Port", host, f"external_ids:{PORT_OWNER}={token}",
            "other_config:priority-tags=if-nonzero")
        stack.callback(delete_port, bridge, host, token)
        if int(ovs("get", "Interface", host, "ofport")) <= 0:
            raise ValueError(f"LAN {lane.upper()}: background port is not forwarding.")
        result[lane] = {"namespace": namespace, "bridge": bridge, "host": host, "interface": peer}
    return result


def capture_background(stack, output, first_index, node, target):
    points = []
    for offset, lane in enumerate(LANES):
        interface = "eth" + str(offset)
        index = first_index + offset
        packets, stats = output / f"{index}.pcap", output / f"{index}.log"
        expression = (f"ether dst {DESTINATIONS[lane]} and "
                      "(ether[12:2] = 0x88b5 or (ether[12:2] = 0x8100 and ether[16:2] = 0x88b5))")
        with packets.open("wb") as frames, stats.open("wb") as diagnostics:
            proc = subprocess.Popen(["nsenter", "-t", str(target["pid"]), "-n", "tcpdump", "-n", "-i", interface,
                                     "-Q", "in", "--time-stamp-precision=nano", "-U", "-s", "64", "-w", "-", expression],
                                    stdout=frames, stderr=diagnostics)
        stack.callback(stop_capture, proc)
        points.append(({"node": node, "role": f"background_{lane}", "interface_id": index, "interface": interface,
                        "direction": "in", "destination_mac": DESTINATIONS[lane]}, packets, stats, proc))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        statements = [stats.read_text() for _, _, stats, _ in points]
        if any(proc.poll() is not None for _, _, _, proc in points):
            raise ValueError(f"Background capture cannot start: {statements}")
        if all("listening on" in statement for statement in statements):
            return points
        time.sleep(0.05)
    raise ValueError("Background capture did not become ready.")


def stop_process(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


def port_stats(name):
    link, = json.loads(run("ip", "-s", "-j", "link", "show", "dev", name))
    return {"ifindex": link["ifindex"], "stats": link.get("stats64", link.get("stats"))}


def start_background(stack, deployment, output, mode, rate):
    token = uuid4().hex[:8]
    ports = attach(stack, deployment, token)
    samples = {lane: {"injection": point, "initial": port_stats(point["host"]), "offered": None}
               for lane, point in ports.items()}
    loaded = [] if mode == "none" else list(mode)
    processes = {}
    for lane in loaded:
        ready = output / f"background-source-{lane}-ready.json"
        receipt = output / f"background-source-{lane}.json"
        point = ports[lane]
        with (output / f"background-source-{lane}.log").open("wb") as log:
            proc = subprocess.Popen(["ip", "netns", "exec", point["namespace"], sys.executable, "-B", "-u",
                                     str(Path(__file__).with_name("goose_prp_background_source.py")),
                                     "--interface", point["interface"], "--lane", lane, "--rate-mbps", str(rate),
                                     "--expected-alias", token,
                                     "--frame-bytes", str(FRAME_BYTES), "--ready", str(ready), "--output", str(receipt),
                                     "--samples", str(output / f"background-source-{lane}-samples.jsonl")],
                                    stdout=log, stderr=subprocess.STDOUT)
        stack.callback(stop_process, proc)
        processes[lane] = proc, ready, receipt
    deadline = time.monotonic() + 6
    while any(not ready.is_file() for _, ready, _ in processes.values()):
        if any(proc.poll() is not None for proc, _, _ in processes.values()) or time.monotonic() >= deadline:
            raise ValueError("A background source did not confirm readiness. See background-source logs.")
        time.sleep(0.05)

    def stop():
        before = time.monotonic_ns()
        for proc, _, _ in processes.values():
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
        for lane, (proc, ready, receipt) in processes.items():
            proc.wait(timeout=5)
            samples[lane]["offered"] = read_json(receipt) if receipt.is_file() else None
            samples[lane]["source_ready"] = read_json(ready)
            samples[lane]["source_exit_code"] = proc.returncode
        after = time.monotonic_ns()
        for lane, point in ports.items():
            samples[lane]["final"] = port_stats(point["host"])
        write_json(output / "background.json", {
            "format": "goose-prp-load/v1", "mode": mode, "loaded_lanes": loaded,
            "offered_mbps_per_lane": rate, "frame_bytes": FRAME_BYTES, "rate_units": "decimal Mb/s of L2 frame bytes",
            "stop_bounds_mono_ns": [before, after] if processes else None, "lanes": samples,
        })
        return [before, after] if processes else None

    return stop
