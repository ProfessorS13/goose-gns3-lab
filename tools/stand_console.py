"""Read-only engineering console inventory, traffic counters and measurement lease."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
from threading import Lock, Thread
import time
from uuid import UUID, uuid5

import background_node as bg
from lab_devices import read_devices
from lab_metrics import PortLoadWindow
from lab_ovs import members, rows
from ovs_tc import TAG, UINT_MAX
from scenario_traffic import NPS_FRAME_BYTES, NPS_PCP, TARGETS


LEASE = Path("/run/gns3-lab-polling/measurement.lock")
PROC_LOCKS = Path("/proc/locks")


class ConsoleLocked(ValueError):
    pass


class SnapshotCache:
    """Share heavy read-only observations. Kernel work always runs outside the cache lock."""
    def __init__(self, ttl=1.5, clock=time.monotonic):
        self.ttl = ttl
        self.clock = clock
        self.lock = Lock()
        self.latest = {}
        self.pending = {}

    def peek(self, key):
        with self.lock:
            entry = self.latest.get(key)
            return entry[1] if entry else None

    def forget_project(self, project):
        with self.lock:
            for entries in (self.latest, self.pending):
                for key in list(entries):
                    if key[0] == project:
                        del entries[key]

    def read(self, key, read, *, fresh=False):
        with self.lock:
            previous = self.latest.get(key)
            if not fresh and previous and self.clock() - previous[0] < self.ttl:
                return previous[1]
            future = self.pending.get(key)
            if future is None:
                future = self.pending[key] = Future()
                leader = True
            else:
                leader = False
        if not leader:
            return previous[1] if previous and not fresh else future.result()
        try:
            value = read()
            with self.lock:
                if self.pending.get(key) is future:
                    self.latest[key] = self.clock(), value
            future.set_result(value)
            return value
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                if self.pending.get(key) is future:
                    del self.pending[key]


def exclusive_owner(path, proc_locks):
    """Observe the flock without temporarily acquiring a lease against a starting run."""
    record = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(record.st_mode):
        raise OSError("Некорректный файл измерительной блокировки.")
    for line in proc_locks.read_text().splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        major, minor, inode = fields[5].split(":")
        if (os.makedev(int(major, 16), int(minor, 16)), int(inode)) == (record.st_dev, record.st_ino):
            return int(fields[4])
    return False


def lock_status(panel, terminal):
    run = panel.scenario_runs.status()
    scenario = bool(run and run.get("status") not in terminal)
    known, owner = True, False
    try:
        owner = exclusive_owner(LEASE, PROC_LOCKS)
    except FileNotFoundError:
        # A fresh host may have no lock yet. Only allow writes after the guard creates it.
        known, owner = False, None
    except (OSError, ValueError):
        known, owner = False, None
    reason = ("Активен сценарий испытаний." if scenario else
              "Активна измерительная блокировка или переключение проекта." if owner else
              "Состояние измерительной блокировки неизвестно." if not known else "")
    owner_id = run.get("id") if scenario else (owner or None)
    generation = sha256(json.dumps([known, owner, owner_id, scenario]).encode()).hexdigest()[:16]
    return {"blocked": bool(reason), "reason": reason, "scenario_active": scenario,
            "measurement_active": bool(owner) if known else None, "owner": owner_id,
            "generation": generation, "status_known": known}


@contextmanager
def shared_lease():
    """A settings write and the VM-wide exclusive measurement must not overlap."""
    from fcntl import flock, LOCK_NB, LOCK_SH
    try:
        fd = os.open(LEASE, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ConsoleLocked("Состояние измерительной блокировки не подтверждено.") from exc
    with os.fdopen(fd, "rb") as stream:
        try:
            flock(stream.fileno(), LOCK_SH | LOCK_NB)
        except BlockingIOError as exc:
            raise ConsoleLocked("Активна измерительная блокировка или переключение проекта.") from exc
        yield


def background_detail(project, node, peers, locked):
    target_id = TARGETS[project][1]
    target = peers.get(target_id)
    data = {"target_node_id": target_id, "target_name": target["name"] if target else None,
            "pcp": NPS_PCP, "vid": 0, "frame_bytes": NPS_FRAME_BYTES, "limit_bps": None,
              "source": "profile", "state": "unknown", "qdisc": None, "generator_count": None}
    if node["status"] != "started":
        data["state"] = "stopped"
        return data
    if locked:
        return data
    try:
        cid = bg.running_container(project, node)
        interface, = [p["name"] for p in node["ports"] if p["adapter_number"] == 0 and p["port_number"] == 0]
        rows = json.loads(subprocess.check_output(
            ["docker", "exec", cid, "tc", "-s", "-j", "qdisc", "show", "dev", interface], timeout=6))
        qdisc = next((r for r in rows if r.get("root") is True), {})
        data["qdisc"] = qdisc
        rate = qdisc.get("options", {}).get("rate")
        if qdisc.get("kind") == "tbf" and type(rate) is int:
            data["limit_bps"] = rate * 8
        # Docker uses the PID column to select the container's processes.
        processes = subprocess.check_output(["docker", "top", cid, "-eo", "pid,args"], text=True, timeout=6)
        sources = []
        for line in processes.splitlines()[1:]:
            columns = line.split()
            if len(columns) < 2 or not columns[0].isdecimal():
                raise ValueError("Не удалось прочитать строку PID/команда в docker top.")
            command = columns[1:]
            if Path(command[0]).name == "goose-bg-source":
                sources.append(command)
        data["generator_count"] = len(sources)
        if not sources:
            data["state"] = "idle"
        else:
            data.update(state="running", source="process", frame_bytes=None, pcp=None, vid=None)
            if len(sources) == 1 and len(sources[0]) == 7 and sources[0][1:3] == ["live", TARGETS[project][0]]:
                data.update(frame_bytes=int(sources[0][4]), pcp=int(sources[0][5]), vid=0)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        data["error"] = str(exc)
    return data


def ovs_outputs(bridges):
    """Project bridges only, excluding LOCAL and monitor-only destinations."""
    inventory = rows("Bridge", ("name","ports","mirrors"), list(bridges))
    owner = {uid:b["name"] for b in inventory for uid in members(b["ports"])}
    mirror_ids = list({uid for b in inventory for uid in members(b["mirrors"])})
    monitors = {uid for r in rows("Mirror", ("output_port",), mirror_ids) for uid in members(r["output_port"])}
    return {p["name"]: {"bridge": owner[p["_uuid"]], "labelled": TAG in p["external_ids"]}
            for p in rows("Port", ("_uuid","name","external_ids"), list(owner))
            if p["name"] != owner[p["_uuid"]] and p["_uuid"] not in monitors}


def kernel_pairs(interfaces, outputs, sys_net):
    candidates = {r["ifindex"]:r for r in interfaces if r["ifname"] in outputs
                  and r.get("linkinfo",{}).get("info_kind") == "veth" and r.get("link_netnsid") is None}
    by_name = {r["ifname"]:idx for idx,r in candidates.items()}
    peers = {}
    for idx, row in candidates.items():
        peer = row.get("link_index") or by_name.get(row.get("link"))
        if peer is None:
            try:
                peer = int((sys_net / row["ifname"] / "iflink").read_text())
            except (OSError,ValueError):
                continue
        peers[idx] = peer
    for idx, other in peers.items():
        if idx < other and peers.get(other) == idx:
            a,b = candidates[idx]["ifname"], candidates[other]["ifname"]
            if outputs[a]["bridge"] != outputs[b]["bridge"]:
                yield a,b


def port_topology(panel, nodes, bridges, qdiscs=None):
    names = {node["node_id"]: node["name"] for node in nodes}
    switches = panel.switch_nodes()
    mappings = panel.switch_mappings(nodes)
    outputs = ovs_outputs(bridges)
    if qdiscs is None:
        qdiscs = json.loads(subprocess.check_output(["tc", "-j", "qdisc", "show"], timeout=3))
    shaped = {r.get("dev") for r in qdiscs if r.get("root") and r.get("kind") == "htb"}
    ports = {p:{"node_id":bridges[owner["bridge"]], "bridge":owner["bridge"], "peer_node_id":None}
             for p,owner in outputs.items() if owner["labelled"] or p in shaped}
    for link in panel.request("links"):
        for end in link["nodes"]:
            tap = mappings.get((end["node_id"], end["port_number"]))
            if tap not in outputs or end["node_id"] not in switches:
                continue
            other, = [part for part in link["nodes"] if part is not end]
            ports[tap] = {"node_id": end["node_id"], "peer_node_id": other["node_id"],
                          "bridge": panel.switch_bridge(end["node_id"])}
    # Include mapped outputs without a link so the console can report a missing peer.
    for (node_id, number), tap in mappings.items():
        if tap in outputs and node_id in switches and tap not in ports:
            ports[tap] = {"node_id": node_id, "bridge": panel.switch_bridge(node_id), "peer_node_id": None}
        if tap in ports and ports[tap]["node_id"] == node_id:
            ports[tap]["port_number"] = number
    interfaces = json.loads(subprocess.check_output(["ip", "-j", "-d", "link", "show"], timeout=3))
    links = []
    for a,b in kernel_pairs(interfaces, outputs, Path("/sys/class/net")):
        ends = []
        for port,peer in ((a,b),(b,a)):
            bridge = outputs[port]["bridge"]
            node = bridges[bridge]
            ports.setdefault(port, {}).update(node_id=node, bridge=bridge, peer_node_id=bridges[outputs[peer]["bridge"]])
            ends.append({"node_id":node,"bridge":bridge,"name":names[node],"tap":port})
        identity = str(uuid5(UUID(panel.args.project), "/".join(["veth",*sorted([a,b])])))
        links.append({"id":identity,"ends":ends})
    return ports, links


def remember_ports(panel, ports, nodes, bridges):
    shape = [ports, bridges, sorted((n["node_id"],n["name"],n["node_type"]) for n in nodes)]
    revision = sha256(json.dumps(shape,sort_keys=True).encode()).hexdigest()
    panel.console_inventory = time.monotonic(), tuple(ports), revision
    return revision


def inventory(panel, terminal, snapshots=None):
    project = panel.args.project
    nodes = panel.request("nodes")
    peers = {row["node_id"]: row for row in nodes}
    bridges = panel.scenario_bridges(nodes)
    node_bridges = {node: bridge for bridge, node in bridges.items()}
    switches = panel.switch_nodes()
    registered = read_devices(panel.args.state, project)
    locked = lock_status(panel, terminal)["blocked"]
    background = peers.get(bg.node_id(project)) if project in TARGETS else None
    def load(kind, read):
        return snapshots.read((project, kind), read) if snapshots is not None and not locked else read()
    with ThreadPoolExecutor(max_workers=1) as pool:
        topology = pool.submit(load, "port-topology", lambda: port_topology(panel, nodes, bridges))
        detail = None
        if background is not None:
            detail = load("background-detail", lambda: background_detail(project, background, peers, locked))
        ports, links = topology.result()
    result = []
    for row in nodes:
        item = row["node_id"]
        data = {k: row[k] for k in ("node_id", "name", "node_type", "status")}
        if all(type(row.get(axis)) in (int, float) for axis in ("x", "y")):
            data.update(x=row["x"], y=row["y"])
        data["kind"] = "other"
        if item in switches:
            data.update(kind="ovs", bridge=node_bridges.get(item) or panel.switch_bridge(item))
        elif row["node_type"] == "docker":
            props = row.get("properties") or {}
            data["mac"] = props.get("mac_address") or next(
                (p.get("mac_address") for p in row.get("ports", []) if p.get("adapter_number") == 0), None)
            if project in TARGETS and item == bg.node_id(project):
                data.update(kind="background", background=detail)
            else:
                try:
                    cfg = panel.device_config(row["name"], item, registered=registered)
                except LookupError:
                    pass
                else:
                    data.update(kind="device", config=cfg)
        result.append(data)
    revision = remember_ports(panel,ports,nodes,bridges)
    return {"project_id": project, "nodes": result, "ports": ports, "kernel_links": links, "topology_revision":revision,
            "limits": {"rate_kbps": [1, 10_000_000], "queue_limit": [1, UINT_MAX], "htb_bytes": [1, UINT_MAX],
                       "quantum_bytes": [1, UINT_MAX]}}


def interface_counters(ports, qdiscs, sys_net):
    result = {}
    for port in ports:
        local = [r for r in qdiscs if r.get("dev") == port]
        root = next((r for r in local if r.get("root")), {})
        ets = next((r for r in local if r.get("kind") == "ets"), {})
        major = ets.get("handle")
        queues = {}
        for row in local:
            parent = row.get("parent", "")
            if major and parent.startswith(major) and row.get("kind") in {"bfifo", "pfifo"}:
                band = int(parent.split(":")[1], 16) - 1
                queues[f"Q{band}"] = {k:row.get(k) for k in ("packets", "bytes", "drops")}
        entry = {"drops": root.get("drops"), "queues": queues}
        try:
            carrier = (sys_net / port / "carrier").read_text().strip()
            entry["carrier"] = int(carrier) if carrier in ("0", "1") else None
        except OSError:
            entry["carrier"] = None
        for field in ("tx_bytes", "tx_packets"):
            try:
                entry[field] = int((sys_net / port / "statistics" / field).read_text())
            except (OSError, ValueError):
                entry[field] = None
        result[port] = entry
    return result


@contextmanager
def counter_lease(panel, terminal):
    with panel.scenario_runs.console_poll_lock, shared_lease():
        run = panel.scenario_runs.status()
        if run and run["status"] not in terminal:
            raise ConsoleLocked("Активен сценарий испытаний.")
        yield


class PortLoadSampler:
    """Only sample while the console has a consumer. tc is never called at 10 Hz."""

    def __init__(self, sys_net=Path("/sys/class/net")):
        self.sys_net = sys_net
        self.lock = Lock()
        self.ports = ()
        self.revision = None
        self.windows = {}
        self.worker = None
        self.until = 0

    def stop(self):
        with self.lock:
            self.until = 0
            self.windows.clear()

    def snapshot(self, panel, terminal, ports, revision):
        with self.lock:
            if self.revision != revision or time.monotonic() >= self.until:
                self.windows.clear()
            self.revision, self.ports = revision, tuple(ports)
            self.until = time.monotonic() + 4
            if self.worker is None:
                self.worker = Thread(target=self._run, args=(panel, terminal), daemon=True)
                self.worker.start()
            return {port: window.rates() for port, window in self.windows.items()}

    def _read(self):
        for port in self.ports:
            path = self.sys_net / port
            try:
                ifindex = int((path / "ifindex").read_text())
                before = time.monotonic_ns()
                tx_bytes = int((path / "statistics/tx_bytes").read_text())
                tx_packets = int((path / "statistics/tx_packets").read_text())
                at = (before + time.monotonic_ns()) // 2
                if int((path / "ifindex").read_text()) != ifindex:
                    self.windows.pop(port, None)
                    continue
            except (OSError, ValueError):
                self.windows.pop(port, None)
                continue
            if port not in self.windows:
                self.windows[port] = PortLoadWindow()
            self.windows[port].add(at, ifindex, tx_bytes, tx_packets)

    def _run(self, panel, terminal):
        due = time.monotonic_ns()
        while True:
            try:
                with counter_lease(panel, terminal), self.lock:
                    if time.monotonic() >= self.until:
                        self.worker = None
                        self.windows.clear()
                        return
                    self._read()
            except (ConsoleLocked, OSError, LookupError, ValueError):
                with self.lock:
                    self.until = 0
                    self.worker = None
                    self.windows.clear()
                    return
            now = time.monotonic_ns()
            due += max(1, (now-due)//PortLoadWindow.period_ns + 1) * PortLoadWindow.period_ns
            time.sleep(max(0, due-now) / 1e9)


def counters(panel, terminal):
    gate = lock_status(panel, terminal)
    if gate["blocked"]:
        if sampler := getattr(panel, "port_load", None):
            sampler.stop()
        return {"paused": True, "ports": {}, "sampled_at": time.monotonic(), **gate}
    try:
        with counter_lease(panel, terminal):
            return _read_counters(panel, terminal)
    except ConsoleLocked as error:
        panel.port_load.stop()
        return {"paused": True, "ports": {}, "sampled_at": time.monotonic(), "reason": str(error)}


def _read_counters(panel, terminal):
    snapshot = json.loads(subprocess.check_output(["tc", "-s", "-j", "qdisc", "show"], timeout=3))
    cache = getattr(panel, "console_inventory", None)
    if cache is None or time.monotonic() - cache[0] >= 5:
        nodes = panel.request("nodes")
        bridges = panel.scenario_bridges(nodes)
        ports, _ = port_topology(panel,nodes,bridges,snapshot)
        revision = remember_ports(panel,ports,nodes,bridges)
    else:
        _, ports, revision = cache
    result = interface_counters(ports, snapshot, Path("/sys/class/net"))
    loads = panel.port_load.snapshot(panel, terminal, ports, revision)
    for port, counters in result.items():
        counters["tx_l1"] = loads.get(port, {})
    return {"paused": False, "ports": result,
            "sampled_at": time.monotonic(), "topology_revision":revision}
