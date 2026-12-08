"""Temporarily reserve a vCPU for the dedicated source during a GNS3 measurement."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


# A pipe lease restores the old masks if the panel exits while the container is running.
_PUBLISHER_LEASE = """
import json, os, sys
from pathlib import Path
source_cpu = int(sys.argv[1])
def publisher(path):
    try:
        return (path.name.isdigit() and (path / 'comm').read_text().strip().startswith('goose-device')
                and b'--config' in (path / 'cmdline').read_bytes().split(b'\\0'))
    except FileNotFoundError:
        return False
pid, = [p for p in Path('/proc').iterdir() if publisher(p)]
tasks = pid / 'task'
saved = {}
try:
    for task in tasks.iterdir():
        tid = int(task.name)
        mask = os.sched_getaffinity(tid)
        rest = mask - {source_cpu}
        if not rest:
            raise ValueError('Publisher affinity would be empty')
        saved[tid] = (mask, (task/'stat').read_text().rsplit(')',1)[1].split()[19])
        os.sched_setaffinity(tid, rest)
    print(json.dumps({'source_cpu': source_cpu, 'publisher_container_pid': int(pid.name),
                      'publisher_masks': {t:sorted(os.sched_getaffinity(t)) for t in saved},
                      'publisher_original_masks': {t:sorted(v[0]) for t,v in saved.items()}}), flush=True)
    sys.stdin.buffer.read()
finally:
    for tid, (mask, start) in saved.items():
        task = tasks / str(tid)
        try:
            if (task/'stat').read_text().rsplit(')',1)[1].split()[19] == start:
                os.sched_setaffinity(tid, mask)
        except ProcessLookupError:
            pass
        except FileNotFoundError:
            pass
"""


@contextmanager
def reserve_source_cpu(kc_container):
    from command_output import fail_command

    allowed = sorted(os.sched_getaffinity(0))
    if len(allowed) < 2:
        raise ValueError("Separate vCPUs required for publisher and source")
    source_cpu = allowed[-1]
    cmd = ["docker", "exec", "-i", kc_container, "python3", "-c", _PUBLISHER_LEASE, str(source_cpu)]
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="backslashreplace") as err, subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True
    ) as lease:
        line = ""
        try:
            line = lease.stdout.readline()
            if not line:
                raise ValueError("Could not verify the publisher affinity")
            yield json.loads(line)
        finally:
            lease.stdin.close()
            if lease.wait(timeout=10):
                err.seek(0)
                fail_command(lease.returncode, cmd, line + lease.stdout.read(), err.read())


@contextmanager
def calibration_cpus():
    original = os.sched_getaffinity(0)
    if original != {0, 1, 2, 3}:
        raise ValueError(f"Expected four available vCPUs on the calibration VM, got {original}")
    try:
        os.sched_setaffinity(0, {0, 1, 2})
        yield {"source_cpu": 3, "observer_cpus": sorted(os.sched_getaffinity(0))}
    finally:
        os.sched_setaffinity(0, original)


def _project_processes(project, devices, bridges):
    containers = {row["container"]: name for name, row in devices.items() if name != "bg-01"}
    expected_names = {"kc-01", "uso-01", "uso-02", "uso-03"}
    if set(containers.values()) != expected_names or len(containers) != len(expected_names) or not bridges:
        raise ValueError("Missing project container or uBridge inventory")
    docker = json.loads(subprocess.check_output(["docker", "inspect", *containers], timeout=10))
    processes = {}
    for row in docker:
        name = containers[row["Id"]]
        if row["Name"] != f"/GNS3.{name}.{project}" or not row["State"]["Running"]:
            raise ValueError(f"Unexpected container identity for {name}")
        init = str(row["State"]["Pid"])
        entry, = [line[3:] for line in Path(f"/proc/{init}/cgroup").read_text().splitlines() if line.startswith("0::")]
        members = (Path("/sys/fs/cgroup") / entry.lstrip("/") / "cgroup.procs").read_text().split()
        if init not in members or row["Id"] not in entry:
            raise ValueError(f"Cannot verify container cgroup for {name}")
        processes.update({int(pid): name for pid in members})
    for row in bridges:
        proc = Path("/proc") / str(row["pid"])
        cwd = (proc / "cwd").resolve(strict=True)
        if (cwd != Path(row["cwd"]) or project not in cwd.parts or
                (proc / "comm").read_text().strip() != "ubridge"):
            raise ValueError(f"Project uBridge changed: {proc.name}")
        processes[int(proc.name)] = f"ubridge/{cwd.name}"
    return processes


def _start_ticks(path):
    return int((path / "stat").read_text().rsplit(")", 1)[1].split()[19])


def _inventory(processes):
    result = {}
    for pid, owner in processes.items():
        for task in (Path("/proc") / str(pid) / "task").iterdir():
            tid = int(task.name)
            result[tid] = {"pid": pid, "owner": owner, "start_ticks": _start_ticks(task),
                           "mask": sorted(os.sched_getaffinity(tid))}
    return result


def _lease_project_threads(request, receipt):
    processes = _project_processes(request["project"], request["devices"], request["bridges"])
    original = _inventory(processes)
    before = {"original": original}
    receipt.write_text(json.dumps(before, indent=2))
    changed = {}
    try:
        for tid, row in original.items():
            cpus = set(row["mask"]) & {0, 1, 2}
            if not cpus or _start_ticks(Path("/proc") / str(tid)) != row["start_ticks"]:
                raise ValueError(f"Unusable mask or changed TID {tid}")
            changed[tid] = row
            os.sched_setaffinity(tid, cpus)
        active = _inventory(processes)
        if active.keys() != original.keys() or any(
                row["start_ticks"] != original[tid]["start_ticks"] or
                set(row["mask"]) != (set(original[tid]["mask"]) & {0, 1, 2})
                for tid, row in active.items()):
            raise ValueError("Project thread inventory or effective masks changed during setup")
        before["active"] = active
        receipt.write_text(json.dumps(before, indent=2))
        print("ready", flush=True)
        # A detached helper receives EOF and restores the masks even if its parent exits.
        sys.stdin.buffer.read()
        final = _inventory(_project_processes(request["project"], request["devices"], request["bridges"]))
        before["at_end"] = final
        if final != active:
            raise ValueError("Project thread inventory or effective masks changed during the window")
    finally:
        restored, errors = {}, []
        # A thread cloned by a pinned sibling inherits its mask. On churn reject the
        # window and restore that inherited mask as well whenever its baseline is known.
        for tid, row in before.get("at_end", {}).items():
            if tid in original:
                continue
            candidates = {tuple(old["mask"]) for old in original.values() if old["pid"] == row["pid"]}
            if len(candidates) == 1 and set(row["mask"]) == (set(next(iter(candidates))) & {0, 1, 2}):
                changed[tid] = {**row, "mask": list(next(iter(candidates)))}
            else:
                errors.append(f"{tid}: no verified original mask for new thread")
        for tid, row in changed.items():
            task = Path("/proc") / str(row["pid"]) / "task" / str(tid)
            try:
                if _start_ticks(task) != row["start_ticks"]:
                    raise ValueError("TID identity changed")
                os.sched_setaffinity(tid, row["mask"])
                restored[tid] = sorted(os.sched_getaffinity(tid))
                if restored[tid] != row["mask"]:
                    raise ValueError("Affinity readback differs")
            except (OSError, ValueError) as error:
                errors.append(f"{tid}: {error}")
        before.update(restored=restored, restoration_errors=errors)
        receipt.write_text(json.dumps(before, indent=2))
        if errors:
            raise ValueError(f"Failed to restore project masks: {errors}")


@contextmanager
def project_thread_window(directory, project, devices, bridges):
    receipt = directory / "project-affinity.json"
    with (directory / "project-affinity.stderr").open("w") as log, subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, "project-window", str(receipt)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True, start_new_session=True) as lease:
        try:
            lease.stdin.write(json.dumps({"project": project, "devices": devices, "bridges": bridges}) + "\n")
            lease.stdin.flush()
            if lease.stdout.readline().strip() != "ready":
                raise ValueError(f"Project CPU lease failed; see {log.name}")
            yield
        finally:
            lease.stdin.close()
            if lease.wait():
                raise ValueError(f"Project CPU verification failed; see {log.name} and {receipt}")


if __name__ == "__main__" and sys.argv[1:2] == ["project-window"]:
    _lease_project_threads(json.loads(sys.stdin.buffer.readline()), Path(sys.argv[2]))
