"""Exclusive project selection and evidence for measurement runs on a GNS3 VM."""
import argparse
from contextlib import ExitStack, contextmanager, nullcontext
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time
from urllib.request import Request, urlopen
from uuid import UUID

import measurement_qos
from command_output import checked_output
from lab_ovs import bridge_lock


DEFAULT_GNS3 = "http://127.0.0.1:80"
MONITOR = "gns3-goose-monitor.service"
POLLING = "/opt/gns3-lab-panel/scripts/gns3_polling.py"


def _api(gns3, path, method="GET"):
    request = Request(gns3.rstrip("/") + "/v2/projects" + path, method=method,
                      data=b"{}" if method == "POST" else None,
                      headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:3181"})
    with urlopen(request, timeout=100) as response:
        body = response.read()
        return json.loads(body) if body.strip() else None


def _projects(gns3):
    rows = []
    for row in _api(gns3, ""):
        project = str(UUID(row["project_id"]))
        item = {"project_id": project, "name": row["name"], "status": row["status"],
                "path": row.get("path"), "nodes": []}
        if row["status"] == "opened":
            for n in _api(gns3, "/" + project + "/nodes"):
                item["nodes"].append({"node_id": str(UUID(n["node_id"])), "name": n["name"],
                                      "node_type": n["node_type"], "status": n["status"],
                                      "container_id": (n.get("properties") or {}).get("container_id")})
        rows.append(item)
    return rows


def _containers():
    cmd = ["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"]
    lines = checked_output(cmd, text=True, timeout=30).splitlines()
    result = []
    for line in lines:
        identifier, name = line.split("\t")
        if not re.fullmatch(r"[a-f0-9]{64}", identifier):
            raise ValueError(f"Unknown running Docker ID: {identifier}")
        result.append({"id": identifier, "name": name})
    return result


def _helper_cmd(action):
    args = ["/usr/bin/python3", "-I", "-B", POLLING, action]
    return args if os.geteuid() == 0 else ["sudo", "-n", *args]


class Helper:
    def __init__(self, process):
        self.process = process

    def reply(self):
        line = self.process.stdout.readline()
        if not line:
            raise ValueError("Polling lease unavailable: " + self.process.stderr.read().strip())
        data = json.loads(line)
        if not data["ok"]:
            raise ValueError(data["error"])
        return data.get("value")

    def command(self, action, unit=None):
        self.process.stdin.write(json.dumps({"action": action, "unit": unit}) + "\n")
        self.process.stdin.flush()
        return self.reply()


@contextmanager
def _lease():
    with subprocess.Popen(_helper_cmd("lease"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        helper = Helper(process)
        helper.reply()
        try:
            yield helper
        finally:
            process.stdin.close()  # EOF restores pause state before dropping the VM-wide flock.
            if process.wait():
                raise ValueError("Failed to restore polling: " + process.stderr.read().strip())


def collect_inventory(project_id, *, gns3=DEFAULT_GNS3, _helper=None):
    result = {"project_id": str(UUID(str(project_id))), "start_ns": time.time_ns(), "errors": []}
    for name, operation in (("projects", lambda: _projects(gns3)), ("containers", _containers),
                            ("polling", lambda: _helper.command("status") if _helper else
                             json.loads(checked_output(_helper_cmd("status"), text=True, timeout=60)))):
        try:
            result[name] = operation()
            if name == "polling":
                result[name] = dict(result[name])
                result["ubridges"] = result[name].pop("ubridges")
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result["errors"].append(f"{name}: {error}")
    result["end_ns"] = time.time_ns()
    return result


def target_unit(project, units):
    scoped = f"gns3-goose-autostart-{project}.service"
    if scoped in units and units[scoped].get("project_id", project) != project:
        raise ValueError(f"{scoped} is bound to a different project")
    found = [name for name, row in units.items()
             if name != MONITOR and row.get("project_id", project if name == scoped else None) == project]
    if len(found) > 1:
        raise ValueError(f"Multiple watchers configured for {project}: {found}")
    return found[0] if found else "none"


def evaluate_inventory(snapshot, *, require_paused=True):
    errors = list(snapshot.get("errors", []))
    project = snapshot["project_id"]
    if not all(name in snapshot for name in ("projects", "containers", "ubridges", "polling")):
        return errors + ["Incomplete isolation inventory"]
    projects = snapshot["projects"]
    target = [p for p in projects if p["project_id"] == project and p["status"] == "opened"]
    for item in projects:
        if item["project_id"] != project and item["status"] != "closed":
            errors.append(f"Foreign project {item['name']} is {item['status']}")
    if len(target) != 1:
        errors.append("The selected GNS3 project is not open")
    nodes = target[0]["nodes"] if len(target) == 1 else []
    docker = {n["container_id"]: n for n in nodes if n["node_type"] == "docker" and n["status"] in {"started","suspended"}}
    for c in snapshot["containers"]:
        n = docker.get(c["id"])
        if not n or c["name"] != f"GNS3.{n['name']}.{project}":
            errors.append(f"Foreign or unverified running Docker container {c['name']} ({c['id']})")
    active = {c["id"] for c in snapshot["containers"]}
    for cid, n in docker.items():
        if not cid or cid not in active:
            errors.append(f"No matching running Docker ID for node {n['name']}")
    root = target[0].get("path") if target else None
    owners = {}
    if root and PurePosixPath(root).is_absolute():
        for n in nodes:
            if n["status"] in {"started","suspended"}:
                backend = n["node_type"]
                if backend in {"cloud","ethernet_hub","ethernet_switch","nat","frame_relay_switch","atm_switch"}:
                    backend = "builtin"
                owners[str(PurePosixPath(root)/"project-files"/backend/n["node_id"])] = n["node_id"]
    seen = set()
    for u in snapshot["ubridges"]:
        cwd = u.get("cwd")
        if (cwd not in owners or u.get("stdout") != f"{cwd}/ubridge.log"
                or not any(PurePosixPath(arg).name == "gns3server" for arg in u.get("parent_argv", []))):
            errors.append(f"Foreign or unverified uBridge PID {u['pid']}, cwd={cwd}")
        elif cwd in seen:
            errors.append(f"Duplicate uBridge PID {u['pid']} for node {owners[cwd]}")
        seen.add(cwd)
    polling = snapshot["polling"]
    try:
        selected = target_unit(project, polling["units"])
    except ValueError as error:
        return errors + [str(error)]
    if require_paused and polling["paused"] is not True:
        errors.append("Measurement polling is not paused")
    for name, row in polling["units"].items():
        if name != MONITOR and ((name == selected) != (row["enabled"] == "enabled")
                                or row["enabled"] not in {"enabled", "disabled"}):
            errors.append(f"Unexpected watcher enablement: {name} {row['enabled']}")
        running = row["state"] == "active" and row["pid"] > 0
        idle = row["state"] == "inactive" and row["pid"] == 0
        if not idle and not (running and not polling["paused"] and not require_paused and name in (selected, MONITOR)):
            errors.append(f"Unexpected polling process/state: {name} {row['state']} pid={row['pid']}")
    return errors


def verdict(snapshot, failures):
    return dict(snapshot, passed=not failures, single_project_exclusive=not failures, violations=failures,
                opened_projects=[p["project_id"] for p in snapshot["projects"] if p["status"]=="opened"]
                if "projects" in snapshot else None,
                running_containers=[c["id"] for c in snapshot["containers"]] if "containers" in snapshot else None,
                ubridge_count=len(snapshot["ubridges"]) if "ubridges" in snapshot else None,
                polling_paused=snapshot.get("polling",{}).get("paused"))


def preflight(project_id, *, gns3=DEFAULT_GNS3, _helper=None, require_paused=True):
    snapshot = collect_inventory(project_id, gns3=gns3, _helper=_helper)
    failures = evaluate_inventory(snapshot, require_paused=require_paused)
    return verdict(snapshot,failures)


def _check(snapshot):
    if not snapshot["passed"]:
        raise ValueError("Project isolation: " + " | ".join(snapshot["violations"]))
    return snapshot


def _select(project, gns3, helper):
    rows = _api(gns3, "")
    target, = [r for r in rows if r["project_id"] == project]
    if any(r["status"] not in {"closed", "opened"} for r in rows):
        raise ValueError("GNS3 project state transition in progress")
    state = helper.command("status")
    selected = target_unit(project, state["units"])
    for row in rows:
        if row["project_id"] != project and row["status"] == "opened":
            prefix = "/" + str(UUID(row["project_id"]))
            _api(gns3, prefix + "/nodes/stop", "POST")
            _api(gns3, prefix + "/close", "POST")
    if target["status"] == "closed":
        _api(gns3, "/" + project + "/open", "POST")
    wanted = {selected} if selected != "none" else set()
    watchers = {name:row for name,row in state["units"].items() if name != MONITOR}
    enabled = {name for name,row in watchers.items() if row["enabled"] == "enabled"}
    active = {name for name,row in watchers.items() if row["state"] != "inactive" or row["pid"]}
    if enabled != wanted or (not state["paused"] and active != wanted) or (state["paused"] and active):
        helper.command("select", selected)


def select_exclusive(project_id, *, gns3=DEFAULT_GNS3):
    project = str(UUID(str(project_id)))
    with _lease() as helper:
        _select(project, gns3, helper)
        return _check(preflight(project, gns3=gns3, _helper=helper, require_paused=False))


class Guard:
    def __init__(self, project, folder, gns3, qos_panel):
        self.project = project
        self.folder = folder
        self.gns3 = gns3
        self.helper = None
        self.qos_panel = qos_panel
        self.qos_bridges = set()
        self.on_postflight = None

    def finish_under_lease(self, exc_type, error, traceback):
        if self.on_postflight is not None:
            self.on_postflight(error)

    def record(self, label, snapshot):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", label):
            raise ValueError("Invalid isolation evidence label")
        dest = self.folder / f"project-isolation-{label}.json"
        with dest.open("x", encoding="utf-8") as file:
            json.dump(snapshot, file, ensure_ascii=False, indent=2)
            file.write("\n")

    def checkpoint(self, label):
        snapshot = preflight(self.project, gns3=self.gns3, _helper=self.helper)
        self.record(label, snapshot)
        _check(snapshot)
        if self.qos_panel is not None and (label in {"before", "capture-ready"} or label.endswith("-before")):
            measurement_qos.require_matrix(self.project, self.qos_panel,
                                           evidence=self.folder / f"project-qos-{label}.json")
        return snapshot


@contextmanager
def run_guard(project_id, evidence_dir, *, gns3=DEFAULT_GNS3, prepare=None, switch=True,
              qos_panel=measurement_qos.PANEL, series_lease=None):
    project = str(UUID(str(project_id)))
    folder = Path(evidence_dir)
    folder.mkdir(parents=True, exist_ok=True)
    guard = Guard(project, folder, gns3, qos_panel)
    if any((folder/f"project-isolation-{label}.json").exists() for label in ("before","after")):
        raise ValueError("This directory already contains isolation evidence")
    try:
        # A paired series retains the same host-wide flock across project changes
        # and restoration. Standalone callers still own and release their lease.
        with (_lease() if series_lease is None else nullcontext(series_lease)) as helper, ExitStack() as bridge_locks:
            guard.helper = helper
            bridge_locks.push(guard.finish_under_lease)
            ready = None
            try:
                if switch:
                    _select(project, gns3, helper)
                ready = preflight(project, gns3=gns3, _helper=helper, require_paused=False)
                _check(ready)
                if prepare:
                    if ready["polling"]["paused"]:
                        helper.command("resume")
                    prepare()
                if not ready["polling"]["paused"] or prepare:
                    helper.command("pause")
                if qos_panel is not None and project in measurement_qos.PORTS:
                    from ovs_profiles import nps_project_ports
                    for bridge in sorted(nps_project_ports(project)):
                        bridge_locks.enter_context(bridge_lock(bridge))
                        guard.qos_bridges.add(bridge)
                guard.checkpoint("before")
                yield guard
            except BaseException as error:
                # Preserve the preparation/run exception even if the final gate also fails.
                if not (folder/"project-isolation-before.json").exists():
                    observed = ready if ready is not None and not ready["passed"] else preflight(
                        project, gns3=gns3, _helper=helper)
                    guard.record("before", verdict(observed, [*observed["violations"], str(error)]))
                observed = preflight(project, gns3=gns3, _helper=helper)
                observed["run_error"] = str(error)
                guard.record("after", observed)
                raise
            else:
                guard.checkpoint("after")
    except BaseException as error:
        for phase in ("before","after"):
            if not (folder/f"project-isolation-{phase}.json").exists():
                # A contended invocation must not poll Docker/GNS3 inside someone else's measurement.
                unknown = {"project_id":project, "observed":False,"at_ns":time.time_ns()}
                guard.record(phase, verdict(unknown,[f"Measurement {phase} unavailable: {error}"]))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gns3", default=DEFAULT_GNS3)
    subs = parser.add_subparsers(dest="action",required=True)
    for action in ("select","preflight","run"):
        sub = subs.add_parser(action)
        sub.add_argument("--project", required=True, type=UUID)
        if action == "run":
            sub.add_argument("--evidence",required=True,type=Path)
            sub.add_argument("command",nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.action == "run":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            parser.error("Pass the measurement command after --")
        with run_guard(args.project,args.evidence,gns3=args.gns3):
            subprocess.run(command,check=True)
        return
    snapshot = (select_exclusive(args.project,gns3=args.gns3) if args.action=="select" else
                preflight(args.project,gns3=args.gns3))
    if args.action == "preflight" and snapshot["passed"]:
        try:
            matrix = measurement_qos.read_matrix(args.project)
            if matrix is not None:
                snapshot["qos"] = {**matrix["preflight"], "revision": matrix["revision"]}
                snapshot["passed"] = snapshot["qos"]["passed"]
                snapshot["violations"].extend(snapshot["qos"]["violations"])
        except (OSError, ValueError) as error:
            snapshot["passed"] = False
            snapshot["violations"].append(str(error))
    print(json.dumps(snapshot,ensure_ascii=False,indent=2))
    if not snapshot["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
