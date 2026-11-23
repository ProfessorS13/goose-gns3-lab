"""Keep bounded, incremental evidence from each active subscriber's journal."""
from collections import deque
import json
import logging
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread
import time

from goose_receive import EVENTS, MS, join_events, receive_event


class JournalReader:
    def __init__(self, target, script, boot, host_offset):
        self.target = target
        self.script = script
        self.boot = boot
        self.host_offset = host_offset
        self.stop = Event()
        self.lock = Lock()
        self.process = None
        self.state = None
        self.thread = Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        while not self.stop.is_set():
            try:
                self.session()
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                if not self.stop.is_set():
                    logging.warning("GOOSE receive journal %s unavailable: %s", self.target.name, error)
            with self.lock:
                self.state = None
            self.stop.wait(2)

    def session(self):
        command = ["docker", "exec", "-i", self.target.container, "python3", "-u", "-c", self.script,
                   self.target.experiment, self.target.name]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, encoding="utf8")
        try:
            with self.lock:
                self.process = process
                if self.stop.is_set():
                    return
            hello = json.loads(process.stdout.readline())
            if hello["boot"] != self.boot or type(hello["offset_ns"]) is not int:
                raise ValueError("несовместимые часы подписчика")
            shift = hello["offset_ns"] - self.host_offset
            since = None
            events = deque(maxlen=50_000)
            supported = set()
            for line in process.stdout:
                if self.stop.is_set():
                    break
                batch = json.loads(line)
                checked = batch["checked_ns"] - shift
                if batch["status"] != "ok":
                    events.clear()
                    supported.clear()
                    since = None
                    with self.lock:
                        self.state = None
                    continue
                if since is None:
                    since = checked
                rows = []
                for raw in batch["records"]:
                    fields = dict(token.split("=", 1) for token in raw.split())
                    if (fields["device"] != self.target.name or fields["experiment"] != self.target.experiment
                            or fields["event"] not in EVENTS):
                        raise ValueError("журнал содержит события другого устройства или опыта")
                    row = receive_event(fields)
                    if row["event"] == "RX_FRAME_ACCEPTED":
                        supported.add(row["stream"])
                    rows.append(row)
                earliest = (checked + shift - 125_000 * MS) // MS
                events = deque((row for row in events if row["mono_ms"] >= earliest), maxlen=events.maxlen)
                if len(events) + len(rows) > events.maxlen:
                    events.clear()
                    since = checked
                else:
                    events.extend(rows)
                with self.lock:
                    self.state = since, checked, shift, frozenset(supported), tuple(events)
        finally:
            with self.lock:
                self.process = None
                if not process.stdin.closed:
                    process.stdin.close()
            process.stdout.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def close(self):
        self.stop.set()
        with self.lock:
            if self.process is not None and not self.process.stdin.closed:
                self.process.stdin.close()

    def snapshot(self):
        with self.lock:
            return self.state


def open_journals(targets, source):
    if not targets:
        return {}
    try:
        script = source.read_text(encoding="utf8")
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        _, seconds, nanos = next(row.split() for row in Path("/proc/self/timens_offsets").read_text().splitlines()
                                 if row.split()[:1] == ["monotonic"])
        host_offset = int(seconds) * 10**9 + int(nanos)
    except (OSError, ValueError, StopIteration) as error:
        logging.warning("GOOSE receive journal setup unavailable: %s", error)
        return {}
    return {target: JournalReader(target, script, boot, host_offset) for target in targets}


def application_summary(state, stream, matches, window, clock_offsets, wait_ms):
    if state is None:
        return {"status": "journal_unavailable"}
    since, checked, shift, supported, events = state
    if time.monotonic_ns() - checked > 4_000 * MS:
        return {"status": "journal_unavailable"}
    low, high = clock_offsets
    start, end = window["start_ns"], window["end_ns"]
    wait_ns = wait_ms * MS
    if high - low > MS:
        return {"status": "clock_uncertain"}
    if checked < end - low + wait_ns + 150 * MS or since > start - high:
        return {"status": "journal_warming"}
    low -= shift
    high -= shift
    relevant = [row for row in events if row["stream"] == stream]
    transitions = [row for row in relevant if row["event"] != "RX_FRAME_ACCEPTED"
                   and start <= row["mono_ms"] * MS + low and row["mono_ms"] * MS + high < end]
    if stream not in supported:
        return {"status": "no_acceptance_evidence", "transitions": transitions}
    accepted = [event for event in relevant if event["event"] == "RX_FRAME_ACCEPTED"]
    return {"status": "available", **join_events(matches, accepted, (low, high), wait_ns),
            "transitions": transitions}
