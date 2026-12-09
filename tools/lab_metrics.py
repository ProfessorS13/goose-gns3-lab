"""Calculate and persist traffic samples from cumulative Linux TAP counters."""
from collections import deque
from contextlib import closing
import json
import logging
import os
from pathlib import Path
from platform import release
import sqlite3
import time


VM_RESOURCES = "vm-resources.json"
VM_RESOURCE_SAMPLES = "vm-resources.jsonl"


def vm_sample(proc=Path("/proc")):
    stats = {parts[0]: parts[1:] for line in (proc / "stat").read_text().splitlines()
             if (parts := line.split())}
    cpu = [int(value) for value in stats["cpu"][:8]]
    memory = {key: int(value.split()[0]) for line in (proc / "meminfo").read_text().splitlines()
              for key, value in [line.split(":", 1)] if key in ("MemTotal", "MemAvailable")}
    pressure = {}
    for resource in ("cpu", "memory", "io"):
        path = proc / "pressure" / resource
        if path.is_file():
            fields = (proc / "pressure" / resource).read_text().splitlines()[0].split()
            if fields[0] == "some":
                pressure[resource] = int(next(value[6:] for value in fields if value.startswith("total=")))
    return {"mono_ns": time.monotonic_ns(), "cpu_ticks": sum(cpu), "busy_ticks": sum(cpu[:3]) + sum(cpu[5:7]),
            "steal_ticks": cpu[7], "runnable": int(stats["procs_running"][0]),
            "available_kib": memory["MemAvailable"], "memory_kib": memory["MemTotal"],
            "pressure_total_us": pressure}


def sample_vm_resources(target, stopped):
    try:
        with target.open("w", encoding="utf-8") as log:
            while True:
                log.write(json.dumps(vm_sample(), allow_nan=False) + "\n")
                log.flush()
                if stopped.is_set():
                    break
                stopped.wait(1)
    except (OSError, ValueError, IndexError, StopIteration, KeyError) as error:
        logging.warning("VM resource sampling %s: %s", target.parent.name, error)


def resource_summary(path):
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as source:
        samples = [json.loads(line) for line in source if line.endswith("\n")]
    if not samples:
        return None
    first, last = samples[0], samples[-1]
    elapsed = last["mono_ns"] - first["mono_ns"]
    ticks = last["cpu_ticks"] - first["cpu_ticks"]
    busy = last["busy_ticks"] - first["busy_ticks"]
    steal = last["steal_ticks"] - first["steal_ticks"]
    return {"format": "goose-vm-resources/v1", "vcpus": os.cpu_count(), "kernel": release(),
            "samples": len(samples), "duration_s": elapsed / 1e9,
            "max_sample_gap_s": max((b["mono_ns"] - a["mono_ns"] for a, b in zip(samples, samples[1:])),
                                    default=0) / 1e9,
            "min_available_mib": min(row["available_kib"] for row in samples) / 1024,
            "memory_total_mib": first["memory_kib"] / 1024,
            "cpu_busy_pct": 100 * busy / ticks if 0 <= busy <= ticks and ticks else None,
            "cpu_steal_pct": 100 * steal / ticks if 0 <= steal <= ticks and ticks else None,
            "max_runnable": max(row["runnable"] for row in samples),
            "pressure_pct": {
                resource: (last["pressure_total_us"][resource] - initial) * 100_000 / elapsed
                for resource, initial in first["pressure_total_us"].items()
                if elapsed > 0 and last["pressure_total_us"].get(resource, -1) >= initial
            }}


class MetricHistory:
    retention_s = 24 * 3600
    schema = """
    CREATE TABLE IF NOT EXISTS samples (
        boot TEXT NOT NULL, link TEXT NOT NULL, at_ns INTEGER NOT NULL,
        series TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY (boot, link, at_ns, series)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS samples_age ON samples(boot, at_ns);
    CREATE TABLE IF NOT EXISTS changes (
        boot TEXT NOT NULL, at_ns INTEGER NOT NULL, run TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY (boot, at_ns, run)
    ) WITHOUT ROWID;
    """

    def __init__(self, state, project):
        self.path = state / project / "history" / "metrics.sqlite3"
        self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.last_prune = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(self.schema)

    def connect(self):
        return sqlite3.connect(self.path, timeout=0.1)

    def store(self, telemetry):
        rows = []
        for item in telemetry["traffic_links"]:
            link = item["id"]
            if sample := telemetry[link]["sample"]:
                rows.append((self.boot, link, round(sample["at"] * 1e9), "", json.dumps(sample)))
            for pair in telemetry["delivery"].get(link, ()):
                if sample := pair["latest"]:
                    rows.append((self.boot, link, round(sample["at"] * 1e9), pair["id"], json.dumps(pair)))
        if not rows:
            return
        with closing(self.connect()) as db, db:
            db.executemany("INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?)", rows)
            now = time.monotonic_ns()
            if now - self.last_prune > 900 * 10**9:
                cutoff = now - self.retention_s * 10**9
                for table in ("samples", "changes"):
                    db.execute(f"DELETE FROM {table} WHERE boot = ? AND at_ns < ?", (self.boot, cutoff))
                self.last_prune = now

    def mark(self, run, event):
        with closing(self.connect()) as db, db:
            payload = {key: event[key] for key in ("node", "kind", "status")}
            payload.update(stream=event.get("stream"), fields=[row["field"] for row in event.get("changes", ())])
            db.execute("INSERT OR IGNORE INTO changes VALUES (?,?,?,?)",
                       (self.boot, event["reported_monotonic_ns"], run, json.dumps(payload, ensure_ascii=False)))

    def changes_between(self, db, start, end):
        return [dict(json.loads(data), at=at / 1e9, run=run) for at, run, data in db.execute(
            "SELECT at_ns, run, data FROM changes WHERE boot = ? AND at_ns >= ? AND at_ns < ? ORDER BY at_ns",
            (self.boot, start, end))]

    def recent_changes(self):
        now = time.monotonic_ns()
        with closing(self.connect()) as db:
            return self.changes_between(db, now - 30 * 10**9, now)

    def read(self, link, before):
        end = before or time.monotonic_ns()
        start = max(0, end - 900 * 10**9)
        samples, delivery = [], {}
        floor = max(0, time.monotonic_ns() - self.retention_s * 10**9)
        start = max(start, floor)
        with closing(self.connect()) as db:
            for series, data in db.execute(
                    "SELECT series, data FROM samples WHERE boot = ? AND link = ? AND at_ns >= ? AND at_ns < ?"
                    " ORDER BY at_ns", (self.boot, link, start, end)):
                item = json.loads(data)
                if series:
                    latest = item.pop("latest")
                    delivery.setdefault(series, dict(item, samples=[]))["samples"].append(latest)
                else:
                    samples.append(item)
            changes = self.changes_between(db, start, end)
            older = db.execute(
                "SELECT MAX(at_ns) FROM samples WHERE boot = ? AND link = ? AND at_ns >= ? AND at_ns < ?",
                (self.boot, link, floor, start)).fetchone()[0]
        return {"samples": samples, "delivery": list(delivery.values()), "changes": changes,
                "before": str(older + 1) if older is not None else None}


class TapHistory:
    window = 120
    counters = {"speed": "bytes", "packets": "packets", "drops": "dropped"}

    def __init__(self):
        self.points = deque(maxlen=self.window + 1)
        self.previous = None
        self.latest = None

    def add(self, now, interface=None, stats=None, limit_bps=None):
        if interface is None:
            if self.previous is not None:
                self.points.append({"at": now})
                self.previous = None
            self.latest = None
            return
        egress = {"status": "unavailable", "limit_bps": limit_bps, "tx_bps": None, "tx_l2_bps": None,
                  "avg_frame_bytes": None, "utilization_pct": None}
        point = {"at": now, "egress": egress}
        if self.previous:
            before, previous_interface, previous_stats, previous_limit = self.previous
            elapsed = now - before
            if interface == previous_interface and 0 < elapsed <= 6:
                point["interval_s"] = elapsed
                for metric, counter in self.counters.items():
                    rates = []
                    for direction in ("rx", "tx"):
                        first = previous_stats[direction].get(counter)
                        last = stats[direction].get(counter)
                        delta = None if first is None or last is None or last < first else last - first
                        rates.append(delta * 8 / 1000 / elapsed if metric == "speed" and delta is not None
                                     else delta / elapsed if metric == "packets" and delta is not None
                                     else delta)
                    point[metric] = rates
                if point["speed"][1] is not None:
                    egress["tx_l2_bps"] = point["speed"][1] * 1000
                packet_rate = point["packets"][1]
                if egress["tx_l2_bps"] is not None and packet_rate is not None:
                    egress["tx_bps"] = egress["tx_l2_bps"] + 24 * 8 * packet_rate
                    if packet_rate > 0:
                        egress["avg_frame_bytes"] = egress["tx_l2_bps"] / (8 * packet_rate)
                    if limit_bps is not None and limit_bps > 0 and limit_bps == previous_limit:
                        egress.update(status="available", utilization_pct=100 * egress["tx_bps"] / limit_bps)
        self.previous = (now, interface, stats, limit_bps)
        self.points.append(point)
        self.latest = point

    def recent(self, now):
        while self.points and self.points[0]["at"] < now - self.window:
            self.points.popleft()
        return list(self.points)


class PortLoadWindow:
    """TX L1 occupancy from interface deltas, with monotonic nanosecond endpoints."""
    period_ns = 100_000_000

    def __init__(self):
        self.samples = deque(maxlen=32)
        self.first = None

    def add(self, at, ifindex, octets, packets):
        sample = (at, ifindex, octets, packets)
        if self.samples:
            prev, identity, prev_bytes, prev_packets = self.samples[-1]
            if (identity != ifindex or not 0 < at - prev <= 3*self.period_ns//2
                    or octets < prev_bytes or packets < prev_packets):
                self.samples.clear()
        if not self.samples:
            self.first = sample
        self.samples.append(sample)

    def rates(self):
        if len(self.samples) < 2:
            return {}
        end, _, octets, packets = self.samples[-1]

        def interval(start):
            elapsed = end - start[0]
            size, count = octets - start[2], packets - start[3]
            return {"interval_ns": elapsed, "tx_bytes": size, "tx_packets": count,
                    "bps": (size + 24 * count) * 8_000_000_000 / elapsed,
                    "tx_l2_bps": size * 8_000_000_000 / elapsed,
                    "avg_frame_bytes": size / count if count else None}

        result = {"mean": interval(self.first), "sampled_ns": end}
        for key, width in (("100ms", self.period_ns), ("1s", 10*self.period_ns)):
            start = min(self.samples, key=lambda row: abs(end - width - row[0]))
            if abs(end - width - start[0]) <= self.period_ns//2:
                result[key] = interval(start)
        return result
