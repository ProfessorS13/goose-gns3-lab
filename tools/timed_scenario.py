"""Stage a scenario on the GNS3 Linux host and analyze device timing logs offline."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.request import urlopen
from uuid import UUID, uuid4

from device_control_client import MAX_CONTROL_REQUEST_BYTES
from live_link_probe import ACTIVE_RUN_CODE, discover_container, remote_run
from reconcile_goose_capture import assignments, clock_snapshot
from run_scenario import materialize_values, read_scenario, validate_values


def runtime_config(target):
    pid = target["run"].split("-")[1]
    source = """
import os
from pathlib import Path
import sys
process = Path("/proc") / sys.argv[1]
arguments = process.joinpath("cmdline").read_bytes().split(bytes([0]))
config = Path(os.fsdecode(arguments[arguments.index(b"--config") + 1]))
if not config.is_absolute():
    config = process / "cwd" / config
print(config.read_text(encoding="utf-8"))
"""
    return json.loads(remote_run(["docker", "exec", "-i", target["container"], "python3", "-", pid], source=source))


def request(client_source, target, command):
    result = subprocess.run(
        ["docker", "exec", "-i", target["container"], "python3", "-c", client_source, target["run"]],
        input=json.dumps(command, separators=(",", ":"), allow_nan=False).encode(),
        capture_output=True, check=True, timeout=6,
    )
    reply = json.loads(result.stdout)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply


def load_targets(arguments):
    targets = {}
    for node, value in assignments(arguments):
        node = str(UUID(node))
        container, _, run = value.partition(":")
        if (node in targets or not re.fullmatch(r"[0-9a-f]{12,64}", container)
                or not re.fullmatch(r"dev-[1-9][0-9]*-[0-9]+", run)):
            raise ValueError("Expected unique NODE_UUID=CONTAINER_ID:DEVICE_RUN mappings.")
        targets[node] = {"container": container, "run": run}
    if len({row["container"] for row in targets.values()}) != len(targets):
        raise ValueError("Each scenario node must use a different Docker container.")
    return targets


def resolve_project(gns3, project, actions):
    base = gns3.rstrip("/") + "/v2/projects"
    with urlopen(base, timeout=5) as response:
        candidates = [row for row in json.load(response)
                      if project in (row["name"], row["project_id"])]
    if len(candidates) != 1:
        raise ValueError(f"Expected exactly one GNS3 project named or identified by {project!r}.")
    selected = candidates[0]
    if selected["status"] != "opened":
        raise ValueError(f"Open {selected['name']!r} in GNS3 before loading a scenario.")
    project_id = str(UUID(selected["project_id"]))
    with urlopen(f"{base}/{project_id}/nodes", timeout=5) as response:
        nodes = json.load(response)
    containers = remote_run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"])
    targets = {}
    resolved = {}
    unique_steps = set()
    for action in actions:
        if action.node not in resolved:
            matches = [row for row in nodes if action.node in (row["node_id"], row["name"])]
            if len(matches) != 1:
                raise ValueError(f"{action.node}: expected exactly one matching GNS3 node.")
            node = matches[0]
            if node["node_type"] != "docker" or node["status"] != "started":
                raise ValueError(f"{node['name']}: start the GOOSE Docker node in GNS3 first.")
            node_id = str(UUID(node["node_id"]))
            if node_id not in targets:
                container = discover_container(containers, node["name"], project_id)
                reported = node["properties"].get("container_id") or ""
                if not re.fullmatch(r"[0-9a-f]{12,64}", reported) or not container.startswith(reported):
                    raise ValueError(f"{node['name']}: GNS3 and Docker report different containers.")
                try:
                    run = remote_run(
                        ["docker", "exec", "-i", container, "python3", "-",
                         "/opt/goose-device/artifacts/logs", "/proc", node["name"]],
                        source=ACTIVE_RUN_CODE,
                    ).strip()
                except subprocess.CalledProcessError as error:
                    reason = (error.stderr or "").strip() if error.returncode == 1 else ""
                    raise ValueError(f"{node['name']}: no verified GOOSE runtime. {reason}") from error
                if not re.fullmatch(r"dev-[1-9][0-9]*-[0-9]+", run):
                    raise ValueError(f"{node['name']}: unexpected device run identifier.")
                targets[node_id] = {"container": container, "run": run, "name": node["name"]}
            resolved[action.node] = node_id
        key = (action.at_ms, resolved[action.node], action.stream)
        if key in unique_steps:
            raise ValueError(f"{action.at_ms} ms: the same publication was targeted twice.")
        unique_steps.add(key)
    return project_id, [replace(action, node=resolved[action.node]) for action in actions], targets


def stage(args, *, resolved=None, cancelled=None):
    source, name, actions = read_scenario(args.scenario, allow_names=bool(args.project))
    project_id = None
    if resolved is not None:
        project_id, actions, targets = resolved
    elif args.project:
        project_id, actions, targets = resolve_project(args.gns3, args.project, actions)
    else:
        targets = load_targets(args.target)
    if {item.node for item in actions} != set(targets):
        raise ValueError("Supply exactly one target for each scenario node.")
    if args.check_targets:
        print(json.dumps({"project_id": project_id, "targets": targets}, indent=2))
        return
    client_source = Path(__file__).with_name("device_control_client.py").read_text(encoding="utf-8")
    plan_id = uuid4().hex
    clocks = clock_snapshot({node: row["container"] for node, row in targets.items()})
    offsets = {}
    for node, clock in clocks["tap_clocks"].items():
        if clock["boot_id"] != clocks["boot_id"]:
            raise ValueError(f"{node}: container is on another Linux boot.")
        offsets[node] = clock["monotonic_offset_ns"] - clocks["monotonic_offset_ns"]

    with args.journal.open("x", encoding="utf-8") as journal:
        def record(event, **data):
            journal.write(json.dumps({"event": event, "id": plan_id, **data}, allow_nan=False) + "\n")
            journal.flush()

        record("plan_created", format="goose-timed-plan/v1", name=name, project_id=project_id,
               scenario_sha256=sha256(source).hexdigest(), targets=targets, clocks=clocks)
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            def phase(action, plans=None):
                pending = {}
                for node, target in targets.items():
                    command = {"action": action, "id": plan_id}
                    if plans is not None:
                        command["actions"] = plans[node]
                    pending[node] = pool.submit(request, client_source, target, command)
                success = True
                for node, future in pending.items():
                    try:
                        if future.result().get("status") != "ok":
                            raise ValueError("unexpected acknowledgement")
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        record("phase_error", node=node, phase=action, error=str(error))
                        success = False
                    else:
                        record("phase_ack", node=node, phase=action)
                return success

            preparing = False
            try:
                reads = {(action.node, action.stream) for action in actions}
                pending = {(node, stream): pool.submit(request, client_source, targets[node],
                                                       {"action": "get", "stream": stream})
                           for node, stream in reads}
                initial = {key: future.result() for key, future in pending.items()}
                configs = {node: pool.submit(runtime_config, targets[node])
                           for node in {action.node for action in actions if isinstance(action.values, dict)}}
                fields = {node: {pub["stream_id"]: pub["dataset"] for pub in future.result()["publications"]}
                          for node, future in configs.items()}
                values = {key: item["values"] for key, item in initial.items()}
                plans = defaultdict(list)
                for index, action in enumerate(actions, 1):
                    if isinstance(action.values, dict):
                        dataset = fields[action.node][action.stream]
                        validate_values(action, dataset, index)
                        values[action.target] = materialize_values(action, dataset, values[action.target])
                    else:
                        values[action.target] = action.values
                    plans[action.node].append({"stream": action.stream, "values": values[action.target],
                                               "revision": initial[action.target]["revision"],
                                               "deadline_ns": action.at_ms * 1_000_000 + offsets[action.node]})
                start = time.clock_gettime_ns(time.CLOCK_MONOTONIC) + args.lead_ms * 1_000_000
                for steps in plans.values():
                    for step in steps:
                        step["deadline_ns"] += start
                if any(len(steps) > 64 or not 0 < steps[0]["deadline_ns"] <= steps[-1]["deadline_ns"] < 2**63
                       for steps in plans.values()):
                    raise ValueError("Plan exceeds the device limit of 64 actions or the deadline range.")
                for node, steps in plans.items():
                    command = {"action": "prepare", "id": plan_id, "actions": steps}
                    if len(json.dumps(command, separators=(",", ":")).encode()) > MAX_CONTROL_REQUEST_BYTES:
                        raise ValueError(f"{node}: plan exceeds the {MAX_CONTROL_REQUEST_BYTES}-byte device control limit.")
                record("plan_ready", host_start_ns=start, actions=plans, offsets_ns=offsets)
                if cancelled is not None and cancelled.is_set():
                    raise ValueError("Прогон остановлен оператором.")
                preparing = True
                if not phase("prepare", plans):
                    raise ValueError("One or more devices rejected preparation.")
                first_deadline = min(steps[0]["deadline_ns"] - offsets[node] for node, steps in plans.items())
                if time.clock_gettime_ns(time.CLOCK_MONOTONIC) + 6_000_000_000 >= first_deadline:
                    raise ValueError("Not enough time left to arm the plan. Increase --lead-ms.")
                if cancelled is not None and cancelled.is_set():
                    raise ValueError("Прогон остановлен оператором.")
                if not phase("arm") or time.clock_gettime_ns(time.CLOCK_MONOTONIC) >= first_deadline:
                    raise ValueError("Unable to confirm arming before the first deadline.")
            except (KeyboardInterrupt, OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                if preparing:
                    phase("cancel")
                record("plan_finished", status="arming_failed", error=str(error))
                raise
            record("plan_finished", status="armed")
    print(plan_id)
    return plan_id, start, targets


def read_actions(path, plan_id, run):
    data = path.read_bytes()
    if not data.endswith(b"\n"):
        raise ValueError(f"{path}: missing complete device log.")
    steps = {}
    finish = None
    for line in data.decode("utf-8").splitlines():
        if not line.startswith(("event=TIMED_ACTION ", "event=TIMED_PLAN_FINISHED ")):
            continue
        head, _, tail = line.partition(" detail=")
        details = dict(item.split("=", 1) for item in tail.split())
        if details.get("id") != plan_id:
            continue
        fields = dict(item.split("=", 1) for item in head.split())
        if fields["run"] != run or fields["detail_truncated"] != "0":
            raise ValueError(f"{path}: invalid timing event or a different device run.")
        if fields["event"] == "TIMED_PLAN_FINISHED":
            if finish is not None:
                raise ValueError(f"{path}: duplicate plan completion.")
            finish = details
        else:
            index = int(details["step"])
            if index in steps or finish is not None:
                raise ValueError(f"{path}: duplicate step or step after plan completion.")
            steps[index] = dict(details, stream=fields["stream"])
    return sha256(data).hexdigest(), steps, finish


def analyze(journal, logs):
    data = journal.read_bytes()
    rows = [json.loads(line) for line in data.splitlines()]
    if (not data.endswith(b"\n") or len(rows) < 2 or rows[0].get("event") != "plan_created"
            or rows[0].get("format") != "goose-timed-plan/v1"
            or rows[-1].get("event") != "plan_finished"
            or rows[-1].get("status") not in ("armed", "arming_failed")):
        raise ValueError("Expected a finalized arming journal.")
    created = rows[0]
    plan_id = created["id"]
    armed = rows[-1]["status"] == "armed"
    report = {"format": "goose-timed-report/v1", "id": plan_id,
              "scenario_sha256": created["scenario_sha256"], "journal_sha256": sha256(data).hexdigest(),
              "boot_id": created["clocks"]["boot_id"], "arming_status": rows[-1]["status"],
              "arming_error": rows[-1].get("error"), "status": "incomplete"}
    prepared = [row for row in rows if row.get("event") == "plan_ready"]
    if not prepared and not armed and len(rows) == 2 and rows[-1].get("id") == plan_id:
        return dict(report, device_logs={}, device_statuses={}, groups=[])
    if len(prepared) != 1 or any(row.get("id") != plan_id for row in rows):
        raise ValueError("Unexpected records in the arming journal.")
    plan = prepared[0]
    expected_nodes = set(plan["actions"])
    if not expected_nodes or expected_nodes != set(created["targets"]) or expected_nodes != set(plan["offsets_ns"]):
        raise ValueError("Inconsistent planned device set.")
    if armed and any({row["node"] for row in rows if row.get("event") == "phase_ack"
                      and row.get("phase") == phase} != expected_nodes for phase in ("prepare", "arm")):
        raise ValueError("Missing device acknowledgements.")
    if set(logs) - expected_nodes:
        raise ValueError("A device log was supplied for a node outside the plan.")

    groups = defaultdict(list)
    provenance = {}
    devices = {}
    for node, planned in plan["actions"].items():
        log_path = logs.get(node)
        run = created["targets"][node]["run"]
        offset = plan["offsets_ns"][node]
        observed, finish = {}, None
        if log_path is not None:
            digest, observed, finish = read_actions(log_path, plan_id, run)
            provenance[node] = {"file": log_path.name, "sha256": digest, "run": run}
        if set(observed) - set(range(1, len(planned) + 1)):
            raise ValueError(f"{node}: unexpected step in device log.")
        devices[node] = finish["status"] if finish else "incomplete"
        if finish and (int(finish["total"]) != len(planned) or int(finish["processed"]) != len(observed)):
            raise ValueError(f"{node}: inconsistent completion record.")
        for index, step in enumerate(planned, 1):
            at = step["deadline_ns"] - offset
            record = {"node": node, "stream": step["stream"], "step": index, "status": "missing"}
            result = observed.get(index)
            if result is not None:
                status = result["status"]
                if int(result["deadline_ns"]) != step["deadline_ns"] or result["stream"] != step["stream"]:
                    raise ValueError(f"{node}: timing event disagrees with the plan.")
                decision = int(result["decision_ns"]) - offset
                before, after = (int(result[key]) for key in ("apply_before_ns", "apply_after_ns"))
                if decision < at or (status == "applied" and not decision <= before - offset <= after - offset):
                    raise ValueError(f"{node}: invalid timestamp order.")
                record.update(status=status, decision_lateness_ns=decision - at)
                if status == "applied":
                    record["apply_lateness_ns"] = [before - offset - at, after - offset - at]
            groups[at].append(record)

    summary = []
    for deadline, steps in sorted(groups.items()):
        bounds = [step["apply_lateness_ns"] for step in steps if "apply_lateness_ns" in step]
        complete = armed and all(step["status"] in ("applied", "no_change") for step in steps)
        spread = None
        if complete and len(bounds) >= 2:
            lower = max(0, max(lo for lo, _ in bounds) - min(hi for _, hi in bounds))
            upper = max(hi - lo for i, (_, hi) in enumerate(bounds)
                        for j, (lo, _) in enumerate(bounds) if i != j)
            spread = [lower, upper]
        summary.append({"host_deadline_ns": deadline, "steps": steps, "complete": complete,
                        "applied_count": len(bounds), "apply_span_ns": spread})
    complete = all(row["complete"] for row in summary) and all(state == "completed" for state in devices.values())
    return dict(report, device_logs=provenance, device_statuses=devices,
                status="complete" if complete else "incomplete", groups=summary)


DEFAULT_DEADLINES_US = {"max_late_us": 1000, "max_skew_us": 1000}


def validate_deadlines(profile):
    if profile is None:
        return dict(DEFAULT_DEADLINES_US)
    if (not isinstance(profile, dict) or profile.keys() != DEFAULT_DEADLINES_US.keys()
            or any(type(value) is not int or not 1 <= value <= 1_000_000 for value in profile.values())):
        raise ValueError("Задайте пределы опоздания и разброса целыми числами от 1 до 1000000 мкс.")
    return dict(profile)


def deadline_verdict(report, profile):
    failures = []
    if report["status"] != "complete" or not report["groups"]:
        return {"status": "unverified", "violations": failures}
    worst_lateness = 0
    worst_skew = None
    for group in report["groups"]:
        deadline = group["host_deadline_ns"]
        for step in group["steps"]:
            measured = (step["decision_lateness_ns"] if step["status"] == "no_change"
                        else step["apply_lateness_ns"][1])
            worst_lateness = max(worst_lateness, measured)
            if measured > profile["max_late_us"] * 1_000:
                failures.append({"kind": "lateness", "deadline_ns": deadline, "node": step["node"],
                                 "stream": step["stream"], "step": step["step"], "measured_ns": measured,
                                 "limit_us": profile["max_late_us"]})
        span = group["apply_span_ns"]
        if span is not None:
            worst_skew = max(worst_skew or 0, span[1])
            if span[1] > profile["max_skew_us"] * 1_000:
                failures.append({"kind": "skew", "deadline_ns": deadline, "measured_ns": span[1],
                                 "limit_us": profile["max_skew_us"]})
    return {"status": "violated" if failures else "verified", "violations": failures,
            "worst_lateness_ns": worst_lateness, "worst_skew_ns": worst_skew}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("stage")
    run.add_argument("scenario", type=Path)
    selection = run.add_mutually_exclusive_group(required=True)
    selection.add_argument("--project", help="GNS3 project name or UUID. Discover the active container and device run.")
    selection.add_argument("--target", action="append", metavar="NODE=CONTAINER:RUN")
    run.add_argument("--gns3", default="http://127.0.0.1")
    run.add_argument("--lead-ms", type=int, default=15000)
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--journal", type=Path)
    mode.add_argument("--check-targets", action="store_true", help="List resolved targets without staging actions.")
    report = commands.add_parser("report")
    report.add_argument("journal", type=Path)
    report.add_argument("--log", action="append", default=[], metavar="NODE=LOG")
    report.add_argument("--max-late-us", type=int, default=DEFAULT_DEADLINES_US["max_late_us"])
    report.add_argument("--max-skew-us", type=int, default=DEFAULT_DEADLINES_US["max_skew_us"])
    args = parser.parse_args()
    try:
        if args.command == "stage":
            if args.lead_ms < 8000:
                raise ValueError("--lead-ms must be at least 8000.")
            stage(args)
        else:
            pairs = [(str(UUID(node)), Path(path)) for node, path in assignments(args.log)]
            if len(dict(pairs)) != len(pairs):
                raise ValueError("Supply at most one log for each node.")
            limits = validate_deadlines({"max_late_us": args.max_late_us, "max_skew_us": args.max_skew_us})
            timing = analyze(args.journal, dict(pairs))
            verdict = deadline_verdict(timing, limits)
            print(json.dumps(dict(timing, deadlines=limits, deadline_result=verdict), indent=2))
            if verdict["status"] != "verified":
                parser.exit(2)
    except KeyboardInterrupt:
        parser.exit(130, "Interrupted. Check device logs for actions already armed.\n")
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
