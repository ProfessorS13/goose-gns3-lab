"""Check GNS3 link capture and single-LAN suspension on the dedicated PRP project."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import time
from uuid import UUID, uuid4

from goose_prp_gns3 import api, confirm_dev, confirm_project, observed_containers, read_json, run, write_json


PUBLISHER = "kc-01"
SUBSCRIBERS = ("uso-01", "uso-02", "uso-03")
PROBE = "uso-02"
PROJECT = "goose-prp-dev"
LANES = {"A": 0, "B": 1}
WINDOW_S = 1.5
FILTER = "goose.appid == 1003 && goose.gocbRef == \"kc01/LLN0$GO$gcbCommands\""
LOG_SAMPLE = r"""
import json
import os
from pathlib import Path
import re
import sys

name = sys.argv[1]
offset = int(sys.argv[2])
logs = []
for process in Path('/proc').glob('[0-9]*'):
    try:
        if process.joinpath('exe').readlink().name != 'goose-device':
            continue
        for fd in process.joinpath('fd').iterdir():
            try:
                path = fd.readlink()
            except FileNotFoundError:
                continue
            if re.fullmatch(r'dev-[1-9][0-9]*-[0-9]+\.log', path.name) and path.parent.name == name:
                logs.append(path)
    except (FileNotFoundError, ProcessLookupError):
        continue
if len(logs) != 1:
    sys.exit(f'{name}: expected one active GOOSE log, found {len(logs)}')
path, = logs
with path.open('rb') as source:
    end = source.seek(0, 2)
    start = offset if offset >= 0 else max(0, end - 65536)
    if not start <= end <= start + 16 * 1024 * 1024:
        sys.exit(f'{name}: unexpected GOOSE log size at this sample')
    source.seek(start)
    payload = source.read(end - start)
    valid, found, _ = payload.rpartition(b'\n')
    end = start + len(valid) + len(found)
    identity = os.fstat(source.fileno()).st_ino
rows = [row.decode('utf-8') for row in valid.splitlines()
        if row.startswith(b'event=RX_FRAME_ACCEPTED ') and b' stream=kc01.commands ' in row]
print(json.dumps({'log': str(path), 'inode': identity, 'end': end, 'accepted': len(rows),
                  'last': rows[-1] if rows else None}))
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_link(prefix, lane, device, nodes, switch, identifier):
    link_id = str(UUID(identifier))
    route = f"{prefix}/links/{link_id}"
    link = api("GET", route)
    endpoints = {(item["node_id"], item["adapter_number"], item["port_number"]) for item in link["nodes"]}
    port = (PUBLISHER, *SUBSCRIBERS).index(device)
    require(link.get("link_id") == link_id and endpoints == {
        (nodes[device], LANES[lane], 0), (nodes[switch], 0, port),
    }, f"{device} LAN {lane}: link binding differs from the deployment plan.")
    require(not link["suspend"] and not link["capturing"],
            f"{device} LAN {lane}: resume the link and stop any previous capture before acceptance.")
    return route


def validate_deployment(deployment):
    project_id = str(UUID(deployment["project_id"]))
    require(deployment["name"] == PROJECT, "Expected the goose-prp-dev deployment record.")
    prefix = f"projects/{project_id}"
    project = confirm_project(deployment)
    require(project["status"] == "opened", "The expected PRP project must be open.")
    nodes = {node["name"]: node for node in api("GET", prefix + "/nodes")}
    switches = {lane: deployment["networks"][lane]["node"] for lane in LANES}
    require(switches == {lane: f"OVS-LAN-{lane}" for lane in LANES}, "Unexpected Cloud node names.")
    required = {PUBLISHER, *SUBSCRIBERS, *switches.values()}
    require(set(nodes) == required, "Actual GNS3 nodes differ from the expected PRP topology.")
    ids = {name: str(UUID(node["node_id"])) for name, node in nodes.items()}
    require(ids == {name: str(UUID(node)) for name, node in deployment["nodes"].items()},
            "Actual GNS3 node IDs differ from the deployment record.")
    running = observed_containers(deployment)
    containers = {name: running[name]["container"] for name in SUBSCRIBERS}
    down, monitors = {}, {}
    for lane in LANES:
        for device in (PUBLISHER, *SUBSCRIBERS):
            route = verify_link(prefix, lane, device, ids, switches[lane], deployment["links"][lane][device])
            if device == PUBLISHER:
                down[lane] = route
            elif device == PROBE:
                monitors[lane] = route
    return project, containers, down, monitors


def sample_logs(containers, previous=None):
    observed = {}
    for name, cid in containers.items():
        offset = previous[name]["end"] if previous is not None else -1
        result = json.loads(run("docker", "exec", cid, "python3", "-c", LOG_SAMPLE, name, str(offset)))
        if previous is not None:
            require((result["log"], result["inode"]) == (previous[name]["log"], previous[name]["inode"]),
                    f"{name}: active GOOSE log changed during observation.")
        observed[name] = result
    return observed


def suspension(route, suspend):
    link = api("PUT", route, {"suspend": suspend})
    require(link["suspend"] == suspend and api("GET", route)["suspend"] == suspend,
            f"GNS3 did not confirm suspend={suspend} on {route}.")


@contextmanager
def suspended(route):
    try:
        suspension(route, True)
        time.sleep(0.25)
        yield
    finally:
        suspension(route, False)
        time.sleep(0.25)


def capture_file(project, reply, name):
    path = Path(reply["capture_file_path"]).resolve()
    require(path.is_relative_to(Path(project["path"]).resolve()) and path.name == name,
            "GNS3 returned a capture file outside the expected project.")
    return path


def capture_rows(path, lane):
    result = subprocess.run(["tshark", "-n", "-r", "-", "-Y", FILTER, "-T", "fields",
                             "-e", "goose.stNum", "-e", "goose.sqNum", "-e", "vlan.id", "-e", "vlan.priority",
                             "-e", "prp.trailer.prp_sequence_nr", "-e", "prp.trailer.prp_lan"],
                            input=path.read_bytes(), capture_output=True, timeout=20, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    entries = [tuple(line.split("\t")) for line in result.stdout.decode("utf-8").splitlines()]
    lane_id = 10 + LANES[lane]
    require(all(len(row) == 6 and row[2:4] == ("0", "4") and row[4] and int(row[5], 0) == lane_id
                for row in entries), f"LAN {lane}: expected VID 0 / PCP 4 and PRP lane {lane_id} on each GOOSE frame.")
    return {(row[0], row[1], row[4]) for row in entries}, len(entries)


def measure_phase(project, phase, monitoring, containers, output, token, blocked=None):
    captures = {}
    fired = []
    try:
        for lane, route in monitoring.items():
            name = f"prp-{token}-{phase}-{lane.lower()}.pcap"
            fired.append((route, name))
            reply = api("POST", route + "/start_capture", {"data_link_type": "DLT_EN10MB", "capture_file_name": name})
            require(reply["capturing"], f"GNS3 did not start capture on subscriber LAN {lane}.")
            captures[lane] = capture_file(project, reply, name)
        before = sample_logs(containers)
        time.sleep(WINDOW_S)
        after = sample_logs(containers, before)
    finally:
        stop_errors = []
        for route, name in reversed(fired):
            try:
                current = api("GET", route)
                if current["capturing"] and current["capture_file_name"] == name:
                    reply = api("POST", route + "/stop_capture", {})
                    require(not reply["capturing"], f"GNS3 capture still active on {route}.")
            except (OSError, ValueError, KeyError) as error:
                stop_errors.append(str(error))
        if stop_errors:
            raise ValueError("; ".join(stop_errors))

    match = {}
    for lane, source in captures.items():
        destination = output / source.name
        destination.write_bytes(source.read_bytes())
        pairs, count = capture_rows(destination, lane)
        match[lane] = {"file": destination.name, "frames": count, "pairs": pairs}
    common = len(match["A"]["pairs"] & match["B"]["pairs"])
    for row in match.values():
        del row["pairs"]
    passed = all(row["accepted"] > 0 for row in after.values()) and all(
        count["frames"] == 0 if lane == blocked else count["frames"] > 0 for lane, count in match.items()
    ) and (blocked is not None or common > 0)
    return {"id": phase, "blocked_lane": blocked, "passed": passed, "capture": match,
            "common_frame_keys": common, "subscriber_logs": after}


def acceptance(deployment, output):
    confirm_dev()
    project, containers, controls, monitoring = validate_deployment(deployment)
    output.mkdir()
    token = uuid4().hex[:10]
    phases = []
    try:
        phases.append(measure_phase(project, "both-up", monitoring, containers, output, token))
        for lane, route in controls.items():
            with suspended(route):
                phases.append(measure_phase(project, "hold-" + lane.lower(), monitoring, containers, output, token, lane))
        phases.append(measure_phase(project, "restored", monitoring, containers, output, token))
    finally:
        state = {lane: api("GET", route)["suspend"] for lane, route in controls.items()}
        passed = len(phases) == 4 and all(phase["passed"] for phase in phases) and not any(state.values())
        summary = {"project_id": project["project_id"], "name": PROJECT, "fault_operation": "gns3-link-suspend",
                   "subscriber_capture_node": PROBE, "status": "pass" if passed else "fail",
                   "final_suspended": state, "phases": phases}
        write_json(output / "acceptance.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        summary = acceptance(read_json(args.deployment), args.output.resolve())
        print(json.dumps({"status": summary["status"], "output": str(args.output.resolve())}, ensure_ascii=False))
        return 0 if summary["status"] == "pass" else 1
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP GNS3 acceptance: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
