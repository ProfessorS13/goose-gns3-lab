"""Record instance-scoped scheduler and AF_PACKET events for a GNS3 PRP trial."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import re
import signal
import subprocess
from threading import Event
import time
from uuid import UUID, uuid4

from goose_prp_gns3 import NAME, api, confirm_dev, read_json, write_json


TRACEFS = Path("/sys/kernel/tracing")
PROC = Path("/proc")
TRACE_LINE = re.compile(r"-(\d+)\s+(?:\([^)]*\)\s+)?\[(\d+)\].*?\s+(\d+)\.(\d+):\s+(.*)")
US = 1_000


def task_path(tid):
    return PROC / str(int(tid))


def socket_for(device):
    proc = task_path(device["host_tid"])
    fds = {}
    for fd in (proc / "fd").iterdir():
        try:
            target = fd.readlink().as_posix()
        except FileNotFoundError:
            continue
        if match := re.fullmatch(r"socket:\[(\d+)\]", target):
            fds[match[1]] = int(fd.name)
    matches = []
    for line in (proc / "net/packet").read_text().splitlines()[1:]:
        pointer, _, sock_type, _, iface, running, _, _, inode = line.split()
        if inode in fds and int(iface) == device["interfaces"]["prp0"] and sock_type == "3" and running == "1":
            matches.append({"address": int(pointer, 16), "fd": fds[inode], "inode": int(inode)})
    if len(matches) != 1 or not matches[0]["address"]:
        raise ValueError("Could not identify the unique live raw socket bound to prp0.")
    return matches[0]


def selected_devices(ready):
    project = str(UUID(ready["project_id"]))
    record = api("GET", f"projects/{project}")
    actual = {node["node_id"]: node for node in api("GET", f"projects/{project}/nodes")
              if node["node_type"] == "docker"}
    nodes = ready["devices"]
    if record["project_id"] != project or record["name"] != NAME or set(actual) != set(nodes):
        raise ValueError("Tracing is limited to the four nodes of the verified PRP development project.")
    for node, device in nodes.items():
        tid = device["host_tid"]
        process = task_path(tid)
        init = task_path(device["pid"])
        if (actual[node]["name"] != device["name"] or device["host_pid"] != tid or not isinstance(tid, int)
                or process.joinpath("exe").readlink() != Path("/usr/local/bin/goose-device")
                or process.joinpath("ns/pid").readlink() != init.joinpath("ns/pid").readlink()
                or b"/opt/goose-prp/device.json\0" not in process.joinpath("cmdline").read_bytes()):
            raise ValueError(f"{device['name']}: trace target identity changed.")
    if len({device["host_tid"] for device in nodes.values()}) != len(nodes):
        raise ValueError("Trace targets have duplicate host IDs.")
    return nodes


def put(path, value):
    path.write_text(str(value) + "\n", encoding="ascii")


def create_instance(stack, name, size):
    path = TRACEFS / "instances" / name
    path.mkdir()
    stack.callback(path.rmdir)
    put(path / "tracing_on", 0)
    put(path / "trace_clock", "mono")
    if "[mono]" not in (path / "trace_clock").read_text():
        raise ValueError("The trace instance did not select CLOCK_MONOTONIC.")
    put(path / "buffer_size_kb", size)
    return path


def enable(instance, event, expression):
    path = instance / "events" / event
    put(path / "filter", expression)
    put(path / "enable", 1)


def listed(values, field):
    return " || ".join(f"{field} == {value}" for value in values)


def marker(instance, name):
    before = time.monotonic_ns()
    put(instance / "trace_marker", name)
    return [before, time.monotonic_ns()]


def capture_instance(instance, output, label):
    put(instance / "tracing_on", 0)
    data = (instance / "trace").read_text(encoding="utf-8")
    (output / (label + ".trace")).write_text(data, encoding="utf-8")
    cpu_stats = {}
    for file in sorted(instance.glob("per_cpu/cpu*/stats")):
        fields = dict(tuple(part.strip() for part in line.split(":", 1))
                      for line in file.read_text().splitlines() if ":" in line)
        cpu_stats[file.parent.name] = fields
    zero_loss = bool(cpu_stats) and all(int(row[key]) == 0 for row in cpu_stats.values()
                                       for key in ("overrun", "commit overrun", "dropped events"))
    return data, cpu_stats, zero_loss


def rows(data):
    for line in data.splitlines():
        match = TRACE_LINE.search(line)
        if not match:
            continue
        pid, cpu, seconds, decimals, body = match.groups()
        if event := re.match(r"^(\w+):\s*(.*)$", body):
            name, details = event.groups()
        elif event := re.match(r"^sys_(\w+)\((.*)\)$", body):
            name, details = "sys_enter_" + event[1], event[2]
        elif event := re.match(r"^sys_(\w+)\s+->\s+(0x[\da-fA-F]+)$", body):
            name, details = "sys_exit_" + event[1], event[2]
        else:
            continue
        stamp = int(seconds) * 1_000_000_000 + int(decimals[:9].ljust(9, "0"))
        yield int(pid), int(cpu), stamp, name, details


def verified_markers(trace_rows, marks):
    observed = {}
    for _, _, stamp, name, details in trace_rows:
        if name == "tracing_mark_write" and details.strip() in marks:
            observed[details.strip()] = stamp
    ordered = [observed.get(name) for name in marks]
    valid = (all(stamp is not None and low - US <= stamp <= high for stamp, (low, high) in zip(ordered, marks.values()))
             and ordered[0] < ordered[1])
    return ordered, valid


def append_scheduler(trace_rows, nodes):
    by_tid = {item["tid"]: item["events"] for item in nodes.values()}
    selected_fds = {item["tid"]: item["socket"]["fd"] for item in nodes.values() if "socket" in item}
    inflight = {tid: None for tid in selected_fds}

    def add(tid, at, cpu, kind, **fields):
        if tid in by_tid:
            by_tid[tid].append({"t_ns": at, "cpu": cpu, "kind": kind, **fields})

    for tid, cpu, stamp, name, details in trace_rows:
        if name in ("sched_wakeup", "sched_waking"):
            if target := re.search(r"\bpid=(\d+)", details):
                add(int(target[1]), stamp, cpu, name.removeprefix("sched_"), waker_tid=tid)
        elif name == "sched_switch":
            switch = re.search(r"\bprev_pid=(\d+).*\bprev_state=(\S+)\s+==>\s+.*\bnext_pid=(\d+)", details)
            if switch:
                add(int(switch[1]), stamp, cpu, "switch_out", state=switch[2])
                add(int(switch[3]), stamp, cpu, "switch_in")
        elif name == "sys_enter_recvmsg" and tid in selected_fds:
            inflight[tid] = stamp
            add(tid, stamp, cpu, "recv_enter", fd=selected_fds[tid])
        elif name == "sys_exit_recvmsg" and tid in selected_fds:
            if inflight[tid] is not None:
                word = details.rstrip().split()[-1]
                value = int(word, 16)
                if value >= 2**63:
                    value -= 2**64
                add(tid, stamp, cpu, "recv_exit", ret=value, fd=selected_fds[tid], enter_ns=inflight[tid])
                inflight[tid] = None
        elif name == "sys_exit_clock_nanosleep":
            add(tid, stamp, cpu, "timer_sleep_exit")


def write_trace_json(path, document):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(document, separators=(",", ":")) + "\n", encoding="utf-8")
    temporary.replace(path)


def trace(ready_path, output):
    confirm_dev()
    ready = read_json(ready_path)
    active = selected_devices(ready)
    if output.parent.resolve() != ready_path.parent.resolve():
        raise ValueError("Trace output must share the trial directory with run-ready.json.")
    output.mkdir()
    token = uuid4().hex[:10]
    boot_id = (PROC / "sys/kernel/random/boot_id").read_text().strip()
    nodes = {key: {"name": row["name"], "tid": row["host_tid"], "events": []} for key, row in active.items()}
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    with ExitStack() as stack:
        scheduler = create_instance(stack, f"goose-prp-{token}-sched", 32768)
        tids = [node["tid"] for node in nodes.values()]
        enable(scheduler, "sched/sched_switch", listed(tids, "prev_pid") + " || " + listed(tids, "next_pid"))
        enable(scheduler, "sched/sched_wakeup", listed(tids, "pid"))
        enable(scheduler, "syscalls/sys_exit_clock_nanosleep", listed(tids, "common_pid"))
        receivers = {}
        for key in ready["subscribers"]:
            node = nodes[key]
            try:
                socket = socket_for(active[key])
                with ExitStack() as probe_stack:
                    instance = create_instance(probe_stack, f"goose-prp-{token}-rx{len(receivers)}", 2048)
                    enable(instance, "sock/sk_data_ready", f"family == 17 && skaddr == 0x{socket['address']:x}")
                    stack.enter_context(probe_stack.pop_all())
                node["socket"] = {field: socket[field] for field in ("fd", "inode")}
                receivers[key] = instance
            except (OSError, ValueError) as error:
                node["socket_error"] = str(error)
        receiver_filter = [f"(common_pid == {nodes[key]['tid']} && fd == {nodes[key]['socket']['fd']})" for key in receivers]
        if receivers:
            enable(scheduler, "syscalls/sys_enter_recvmsg", " || ".join(receiver_filter))
            enable(scheduler, "syscalls/sys_exit_recvmsg", listed([nodes[key]["tid"] for key in receivers], "common_pid"))
        instances = {"scheduler": scheduler, **receivers}
        marker_bounds = {key: {} for key in instances}
        first, last = "goose-prp-trace-start", "goose-prp-trace-stop"
        for key, instance in instances.items():
            put(instance / "tracing_on", 1)
            marker_bounds[key][first] = marker(instance, first)
        write_json(output / "ready.json", {"clock": "monotonic", "boot_id": boot_id, "ready_ns": time.monotonic_ns()})
        stop.wait()
        for key, instance in instances.items():
            marker_bounds[key][last] = marker(instance, last)
            put(instance / "tracing_on", 0)
        trace_stats = {}
        for key, instance in instances.items():
            label = key if key == "scheduler" else nodes[key]["name"] + "-socket"
            raw, cpu_stats, zero_loss = capture_instance(instance, output, label)
            points = list(rows(raw))
            coverage, verified = verified_markers(points, marker_bounds[key])
            meta = {"coverage_ns": coverage, "valid": verified and zero_loss,
                    "marker_bounds": marker_bounds[key], "cpu_stats": cpu_stats}
            trace_stats[key] = meta
            if key == "scheduler":
                append_scheduler(points, nodes)
            else:
                events = [{"t_ns": stamp, "cpu": cpu, "kind": "socket_ready"}
                          for _, cpu, stamp, name, _ in points if name == "sk_data_ready"]
                nodes[key]["socket_valid"] = meta["valid"] and bool(events)
                nodes[key]["socket_coverage_ns"] = coverage
                nodes[key]["events"].extend(events)
        for row in nodes.values():
            row["events"].sort(key=lambda event: event["t_ns"])
        verified = trace_stats["scheduler"]
        write_trace_json(output / "scheduler.json", {"clock": "monotonic", "boot_id": boot_id, "resolution_ns": US,
                                                      "valid": verified["valid"], "coverage_ns": verified["coverage_ns"],
                                                      "nodes": nodes, "tracepoints": trace_stats})


def reparse(folder):
    path = folder / "scheduler.json"
    parsed = read_json(path)
    for node in parsed["nodes"].values():
        node["events"] = [event for event in node["events"] if event["kind"] == "socket_ready"]
    raw = (folder / "scheduler.trace").read_text(encoding="utf-8")
    append_scheduler(rows(raw), parsed["nodes"])
    for node in parsed["nodes"].values():
        node["events"].sort(key=lambda event: event["t_ns"])
    write_trace_json(path, parsed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--ready", type=Path)
    selection.add_argument("--reparse", type=Path, metavar="TRACE_FOLDER")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.reparse:
            reparse(args.reparse.resolve())
        elif args.output:
            trace(args.ready, args.output)
        else:
            parser.error("--ready requires --output")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"GOOSE PRP trace: {error}\n")


if __name__ == "__main__":
    main()
