"""Select one VM project watcher and suspend GNS3 polling around a measurement.

Run on the GNS3 VM. Use status to identify the project via its live --config.
select UNIT records the initial autostart enablement and activity, then keeps
only UNIT enabled and running. pause stops watchers and the card monitor and
blocks their activation for this boot. resume restores the pre-pause activity.
restore restores the autostart configuration recorded by the first select.
"""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from tempfile import NamedTemporaryFile


AUTOSTART = re.compile(r"gns3-(?:goose-autostart(?:-[A-Za-z0-9_-]+)?|timing-autostart)\.service")
TIMING = "gns3-timing-autostart.service"
MONITOR = "gns3-goose-monitor.service"
PROCESSES = {"gns3_autostart.py", "live_monitor.py"}
RUNTIME = Path("/run/gns3-lab-polling")
ISOLATION = Path("/var/lib/gns3-lab-polling/isolation.json")
PAUSE = RUNTIME / "pause.json"
CONDITION = f"[Unit]\nConditionPathExists=!{PAUSE}\n"


def systemctl(*arguments):
    return subprocess.check_output(["systemctl", "--no-pager", *arguments], text=True)


def pollers():
    found = {}
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = os.fsdecode(path.read_bytes()).split("\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        if not re.fullmatch(r"python[0-9.]*", Path(argv[0]).name):
            continue
        script = next((Path(arg).name for arg in argv[1:] if not arg.startswith("-")), "")
        if script in PROCESSES:
            process = {"script": script}
            if script == "gns3_autostart.py":
                config = Path(argv[argv.index("--config") + 1])
                if not config.is_absolute():
                    config = path.parent / "cwd" / config
                process["config"] = str(config)
            found[int(path.parent.name)] = process
    return found


def inventory():
    listing = systemctl("list-unit-files", "--type=service", "--no-legend",
                        "gns3-goose-autostart*.service", TIMING, MONITOR)
    names = [line.split()[0] for line in listing.splitlines() if line.strip()]
    names = [name for name in names if AUTOSTART.fullmatch(name) or name == MONITOR]
    if not names:
        raise ValueError("No GOOSE polling services found")
    values = systemctl("show", "--property=Id,ActiveState,MainPID,UnitFileState,ExecStart", *names)
    processes = pollers()
    result = {}
    for block in values.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines())
        name, pid = props["Id"], int(props["MainPID"])
        if name not in names:
            raise ValueError(f"Unexpected systemd unit: {name}")
        details = processes.pop(pid, None)
        if props["ActiveState"] == "active":
            expected = "live_monitor.py" if name == MONITOR else "gns3_autostart.py"
            if not details or details["script"] != expected:
                raise ValueError(f"Cannot verify {name} MainPID {pid} as {expected}")
            if expected == "gns3_autostart.py":
                details["project_id"] = json.loads(Path(details["config"]).read_bytes())["project_id"]
        if AUTOSTART.fullmatch(name) and not details:
            config = re.search(r"(?:^|\s)--config\s+(/[^\s;]+)", props["ExecStart"])
            if not config:
                raise ValueError(f"Unknown project configuration for {name}")
            details = {"config": config[1], "project_id": json.loads(Path(config[1]).read_bytes())["project_id"]}
        result[name] = dict(state=props["ActiveState"], enabled=props["UnitFileState"],
                            pid=pid, **(details or {}))
    if processes:
        raise ValueError(f"Pollers outside dedicated systemd services: {processes}")
    return result


def store(path, data):
    path.parent.mkdir(mode=0o755, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(handle.name, path)


def condition_path(unit):
    return Path("/run/systemd/system") / (unit + ".d") / "85-goose-measurement.conf"


def pause_services(units):
    if not PAUSE.exists():
        store(PAUSE, {name: row["state"] == "active" for name, row in units.items()})
    saved = json.loads(PAUSE.read_bytes())
    if set(saved) != set(units):
        raise ValueError("Polling services changed during the pause. Resume before selecting a new scope.")
    for name in saved:
        path = condition_path(name)
        path.parent.mkdir(exist_ok=True)
        if path.exists() and path.read_text() != CONDITION:
            raise ValueError(f"Different systemd override already exists: {path}")
        path.write_text(CONDITION)
    systemctl("daemon-reload")
    systemctl("stop", *saved)
    if any(row["state"] != "inactive" for row in inventory().values()):
        raise ValueError("A polling service did not stop")


def resume_services(units):
    if not PAUSE.exists():
        return
    saved = json.loads(PAUSE.read_bytes())
    for name in saved:
        path = condition_path(name)
        if path.exists():
            if path.read_text() != CONDITION:
                raise ValueError(f"Different systemd override: {path}")
            path.unlink()
    systemctl("daemon-reload")
    for name, active in saved.items():
        if active and name in units:
            systemctl("start", name)
    if any(inventory_row["state"] != "active" for name, inventory_row in inventory().items()
           if saved.get(name)):
        raise ValueError("A previously active polling service did not start")
    PAUSE.unlink()


def select_project(units, selected):
    watchers = {name: row for name, row in units.items() if AUTOSTART.fullmatch(name)}
    if selected != "none" and selected not in watchers:
        raise ValueError("Select an exact autostart unit from status")
    if any(row["enabled"] not in {"enabled", "disabled"} for row in watchers.values()):
        raise ValueError("Autostart service has nonstandard enablement; inspect status")
    saved = json.loads(ISOLATION.read_bytes()) if ISOLATION.exists() else {}
    saved.update({name: row for name, row in watchers.items() if name not in saved})
    store(ISOLATION, saved)
    for name, row in watchers.items():
        if name != selected:
            if row["state"] == "active":
                systemctl("stop", name)
            if row["enabled"] == "enabled":
                systemctl("disable", name)
    if selected != "none":
        systemctl("enable", "--now", selected)
    for name, row in inventory().items():
        if AUTOSTART.fullmatch(name) and (row["state"], row["enabled"]) != (
                ("active", "enabled") if name == selected else ("inactive", "disabled")):
            raise ValueError(f"Autostart selection failed for {name}: {row}")


def restore_projects(units):
    if not ISOLATION.exists():
        return
    saved = json.loads(ISOLATION.read_bytes())
    for name, row in saved.items():
        if units[name]["enabled"] != row["enabled"]:
            systemctl("enable" if row["enabled"] == "enabled" else "disable", name)
        if units[name]["state"] != row["state"]:
            systemctl("start" if row["state"] == "active" else "stop", name)
    for name, row in inventory().items():
        if name in saved and any(row[key] != saved[name][key] for key in ("state", "enabled")):
            raise ValueError(f"Autostart restore failed for {name}: {row}")
    ISOLATION.unlink()


def ubridge_owners():
    rows = []
    for path in Path("/proc").glob("[0-9]*/comm"):
        identified = False
        try:
            if path.read_text().strip().lower() != "ubridge":
                continue
            proc = path.parent
            identified = True
            ppid = int(proc.joinpath("stat").read_text().rsplit(")", 1)[1].split()[1])
            rows.append(dict(pid=int(proc.name), cwd=os.readlink(proc / "cwd"),
                             stdout=os.readlink(proc / "fd/1"), ppid=ppid,
                             parent_argv=os.fsdecode((Path("/proc")/str(ppid)/"cmdline").read_bytes()).split("\0")[:-1]))
        except (FileNotFoundError, ProcessLookupError) as error:
            if identified and path.exists():
                rows.append(dict(pid=int(path.parent.name), error=str(error)))
    return rows


def poll_status():
    return {"paused": PAUSE.exists(), "selection_saved": ISOLATION.exists(),
            "units": inventory(), "ubridges": ubridge_owners()}


def lease_session():
    # Close stdin (including after a caller crash) to restore the entry pause mode.
    initial_pause = PAUSE.exists()
    def stop(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    print(json.dumps({"ok": True}), flush=True)
    try:
        for line in sys.stdin:
            data = json.loads(line)
            action = data["action"]
            if action == "finish":
                break
            try:
                if action == "select":
                    was_paused = PAUSE.exists()
                    if was_paused:
                        resume_services(inventory())
                    select_project(inventory(), data["unit"])
                    if was_paused:
                        pause_services(inventory())
                elif action == "pause":
                    pause_services(inventory())
                elif action == "resume":
                    resume_services(inventory())
                elif action != "status":
                    raise ValueError("Invalid polling lease command")
                reply = {"ok": True, "value": poll_status()}
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                reply = {"ok": False, "error": str(error)}
            print(json.dumps(reply), flush=True)
    finally:
        if initial_pause and not PAUSE.exists():
            pause_services(inventory())
        if not initial_pause and PAUSE.exists():
            resume_services(inventory())


def acquire_measurement(stream):
    """Let an in-flight console read finish; competing measurements fail fast."""
    from fcntl import flock, LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN
    deadline = time.monotonic() + 1
    while True:
        try:
            flock(stream, LOCK_EX | LOCK_NB)
            return
        except BlockingIOError:
            try:
                flock(stream, LOCK_SH | LOCK_NB)
            except BlockingIOError:
                raise ValueError("A measurement or project switch already owns the VM lock") from None
            flock(stream, LOCK_UN)
            if time.monotonic() >= deadline:
                raise ValueError("An active console operation owns the VM lock") from None
            time.sleep(0.01)


def main():
    from fcntl import flock, LOCK_EX

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("select").add_argument("unit")
    for name in ("status", "pause", "resume", "restore", "lease"):
        commands.add_parser(name)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run as root to verify MainPID and systemd state")
    RUNTIME.mkdir(mode=0o755, exist_ok=True)
    with ExitStack() as stack:
        if args.action != "status":
            measurement = stack.enter_context((RUNTIME / "measurement.lock").open("a"))
            acquire_measurement(measurement)
        if args.action == "lease":
            lease_session()
            return
        lock = stack.enter_context((RUNTIME / "lock").open("a"))
        flock(lock, LOCK_EX)
        if args.action == "status":
            print(json.dumps(poll_status(), indent=2))
            return
        units = inventory()
        if args.action in {"select", "pause"} and any(row["state"] not in {"active", "inactive"} for row in units.values()):
            raise ValueError("Polling unit in transition or failed; inspect status")
        if args.action in {"select", "restore"} and PAUSE.exists():
            raise ValueError("Resume polling before changing the project selection")
        if args.action == "select":
            select_project(units, args.unit)
        elif args.action == "pause":
            pause_services(units)
        elif args.action == "resume":
            resume_services(units)
        elif args.action == "restore":
            restore_projects(units)
        print(json.dumps({"paused": PAUSE.exists(), "selection_saved": ISOLATION.exists(),
                          "units": units if args.action == "status" else inventory()}, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
