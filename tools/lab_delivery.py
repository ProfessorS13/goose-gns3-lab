"""Project-scoped, bounded GOOSE measurements from finalized capture windows."""
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
import json
import logging
import subprocess
import tempfile
from threading import Lock, Thread
import time

from analyze_goose_capture import frame_groups, measure_stream, observation_window
from capture_goose_taps import CAPTURE_DROP_KEYS, MAX_BATCH, TICK_S
from lab_journal import application_summary, open_journals


@dataclass(frozen=True)
class Attachment:
    node: str
    name: str
    link: str
    tap: str
    ifindex: int
    mac: str
    container: str
    experiment: str


@dataclass(frozen=True)
class Pair:
    source: Attachment
    target: Attachment
    stream_id: str
    frame_stream: tuple

    def label(self):
        return {"id": f"{self.source.node}/{self.target.node}/{self.stream_id}",
                "publisher": self.source.name, "subscriber": self.target.name, "stream": self.stream_id,
                "source_tap": self.source.tap, "target_tap": self.target.tap}


def stream_signature(stream):
    goose = stream["goose"]
    return (goose["destination_mac"].lower(), f"0x{goose['appid']:04x}",
            goose["gocb_ref"], goose["dataset_ref"], str(goose["conf_rev"]))


def expected_pairs(attached, configs):
    publications = {(name, stream["stream_id"]): stream_signature(stream)
                    for name, config in configs.items() for stream in config["publications"]}
    pairs = []
    for subscriber, config in configs.items():
        for stream in config["subscriptions"]:
            publisher, stream_id = stream["publisher"], stream["stream_id"]
            if publisher == subscriber or publisher not in attached:
                continue
            signature = stream_signature(stream)
            if publications.get((publisher, stream_id)) == signature:
                src, dst = attached[publisher], attached[subscriber]
                if src.tap != dst.tap:
                    pairs.append(Pair(src, dst, stream_id, (src.mac, *signature)))
    return tuple(sorted(pairs, key=lambda pair: (pair.source.node, pair.target.node, pair.stream_id)))


class CaptureWindow:
    """Combine decoded batches around one time cutoff without losing capture-quality data."""

    window_ns = 10_000_000_000
    read_guard_ns = TICK_S * 1_000_000_000

    def __init__(self, taps, lookback_ns=0):
        self.taps = taps
        self.lookback_ns = lookback_ns
        self.batches = deque()

    def add(self, header, frames, rejected):
        start, end = header["start_ns"], header["end_ns"]
        if header["clock_step"] or header.get("capture_gap"):
            self.batches.clear()
            return None
        if self.batches and start != self.batches[-1][0]["end_ns"]:
            self.batches.clear()
        self.batches.append((header, frames, rejected))
        cutoff = end - self.read_guard_ns
        start = cutoff - self.window_ns
        while self.batches and self.batches[0][0]["end_ns"] <= start - self.lookback_ns:
            self.batches.popleft()
        if not self.batches or self.batches[0][0]["start_ns"] > start:
            return None
        observed_start = self.batches[0][0]["start_ns"]
        metadata = {tap: {"start_ns": start, "end_ns": cutoff, "observed_start_ns": observed_start,
                          "dropped": 0, "drop_details": dict.fromkeys(CAPTURE_DROP_KEYS, 0), "undecoded_goose": 0}
                    for tap in self.taps}
        groups = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
        for batch, rows, invalid in self.batches:
            for index, tap in enumerate(self.taps):
                metadata[tap]["dropped"] += batch["drops"][index]
                counters = metadata[tap]["drop_details"]
                if "drop_details" not in batch:
                    metadata[tap]["drop_details"] = None
                elif counters is not None:
                    for key in CAPTURE_DROP_KEYS:
                        counters[key] += batch["drop_details"][index][key]
                metadata[tap]["undecoded_goose"] += invalid[index]
            for stream, per_tap in rows.items():
                for tap, keys in per_tap.items():
                    for key, times in keys.items():
                        groups[stream][tap][key].extend(times)
        offsets = (min(batch["end_ns"] - batch["end_mono_ns"] for batch, _, _ in self.batches),
                   max(batch["end_ns"] - batch.get("before_wall_ns", batch["end_mono_ns"])
                       for batch, _, _ in self.batches))
        return metadata, groups, offsets


class DeliveryWindows:
    history_s = 120
    poll_idle_s = 15
    wait_ms = 100

    def __init__(self, bridge, capture_tool):
        self.bridge = bridge
        self.capture_tool = capture_tool
        self.lock = Lock()
        self.worker = None
        self.pairs = ()
        self.generation = 0
        self.history = deque(maxlen=self.history_s // TICK_S + 2)
        self.last_poll = None
        self.next_start = 0

    def refresh(self, pairs, now):
        with self.lock:
            if pairs != self.pairs or self.last_poll is None or now - self.last_poll > self.poll_idle_s:
                self.pairs = pairs
                self.generation += 1
                self.history.clear()
                self.next_start = now
            self.last_poll = now
            if pairs and now >= self.next_start and not (self.worker and self.worker.is_alive()):
                self.worker = Thread(target=self.capture, args=(self.generation, pairs), daemon=True)
                self.worker.start()

    def active(self, generation):
        with self.lock:
            return generation == self.generation and time.monotonic() - self.last_poll <= self.poll_idle_s

    def publish(self, generation, results):
        with self.lock:
            if generation == self.generation:
                self.history.append((time.monotonic(), results))

    def capture(self, generation, pairs):
        taps = sorted({point.tap for pair in pairs for point in (pair.source, pair.target)})
        interfaces = [{"name": name} for name in taps]
        indexes = set(range(len(taps)))
        macs = {pair.source.mac for pair in pairs}
        rolling = CaptureWindow(taps, lookback_ns=self.wait_ms * 1_000_000)
        command = ["sudo", "-n", "/usr/bin/python3", "-I", "-B", str(self.capture_tool), self.bridge, *taps]
        journals = open_journals({pair.target for pair in pairs},
                                 self.capture_tool.with_name("read_goose_journal.py"))
        child = None
        try:
            child = subprocess.Popen(command, stdout=subprocess.PIPE)
            while self.active(generation):
                line = child.stdout.readline(16384)
                if not line:
                    raise OSError("libpcap capture ended")
                batch = json.loads(line)
                length = batch["length"]
                if not 0 < length <= MAX_BATCH:
                    raise ValueError("invalid libpcap batch length")
                payload = child.stdout.read(length)
                if len(payload) != length:
                    raise OSError("incomplete libpcap batch")
                if not self.active(generation):
                    break
                with tempfile.TemporaryFile() as source:
                    source.write(payload)
                    source.flush()
                    source.seek(0)
                    groups, rejected = frame_groups(source, interfaces, indexes, macs, timeout=10)
                completed = rolling.add(batch, groups, rejected)
                finished = time.monotonic()
                if completed is None:
                    status = ("clock_step" if batch["clock_step"] else
                              "capture_gap" if batch.get("capture_gap") else "warming_up")
                    self.publish(generation, {pair: {"at": finished, "status": status} for pair in pairs})
                    continue
                metadata, observations, offsets = completed
                journal_state = {point: reader.snapshot() for point, reader in journals.items()}
                observed_at = (batch["end_mono_ns"] - CaptureWindow.read_guard_ns) / 1_000_000_000
                self.publish(generation, {pair: self.summary(pair, metadata, observations, observed_at,
                                                               journal_state.get(pair.target), offsets)
                                          for pair in pairs})
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            if self.active(generation):
                logging.warning("GOOSE continuous capture unavailable: %s", error)
                finished = time.monotonic()
                self.publish(generation, {pair: {"at": finished, "status": "capture_error"} for pair in pairs})
                with self.lock:
                    self.next_start = finished + TICK_S
        finally:
            for reader in journals.values():
                reader.close()
            if child is not None:
                child.stdout.close()
                try:
                    child.wait(timeout=TICK_S + 1)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()

    def summary(self, pair, metadata, groups, at, journal_state, offsets):
        source, target = pair.source.tap, pair.target.tap
        window = observation_window(metadata[source], metadata[target], self.wait_ms)
        matches = []
        measured = measure_stream(groups.get(pair.frame_stream, {}), source, target, window, self.wait_ms,
                                  matches=matches)
        if measured is None:
            return {"at": at, "status": "no_window"}
        status = ("invalid" if not measured["quality_ok"] else
                  "no_frames" if not measured["eligible"] else "ok")
        ratio = measured["delivery_ratio"]
        observed_ratio = measured["delivery_observed_ratio"]
        application = (application_summary(journal_state, pair.stream_id, matches, window, offsets, self.wait_ms)
                       if measured["quality_ok"] else {"status": "invalid_capture"})
        return {"at": at, "application": application, "status": status, "sent": measured["eligible"], "observed": measured["observed"],
                "window_s": (window["end_ns"] - window["start_ns"]) / 1_000_000_000,
                "window_start_ns": str(window["start_ns"]), "window_end_ns": str(window["end_ns"]),
                "delay": measured["delay"], "jitter": measured["jitter_abs"],
                "delivery_pct": ratio * 100 if ratio is not None else None,
                "delivery_observed_pct": observed_ratio * 100 if observed_ratio is not None else None,
                "capture_drops": [metadata[source]["dropped"], metadata[target]["dropped"]],
                "capture_drop_details": [metadata[source].get("drop_details"), metadata[target].get("drop_details")],
                "undecoded_goose": [metadata[source]["undecoded_goose"], metadata[target]["undecoded_goose"]],
                "duplicates": measured["receiver_duplicates"], "reordered": measured["receiver_reordered"],
                "ambiguous": measured["ambiguous_source_frames"], "negative": measured["negative_timestamp_matches"],
                **{key: measured[key] for key in ("source_frames", "receiver_frames", "receiver_without_source", "receiver_ambiguous",
                                                  "receiver_incomplete_source_coverage", "receiver_for_excluded_source", "receiver_after_deadline",
                                                  "excluded_at_edges", "not_observed", "receiver_unseen", "quality_reasons")}}

    def for_links(self, now, history_link=None):
        with self.lock:
            while self.history and self.history[0][0] < now - self.history_s:
                self.history.popleft()
            latest = self.history[-1][1] if self.history else {}
            by_link = defaultdict(list)
            for pair in self.pairs:
                if history_link is not None and history_link not in (pair.source.link, pair.target.link):
                    continue
                item = {**pair.label(), "latest": latest.get(pair)}
                if history_link is not None:
                    item["samples"] = [results[pair] for _, results in self.history if pair in results]
                by_link[pair.source.link].append(item)
                by_link[pair.target.link].append(item)
            return by_link if history_link is None else by_link.get(history_link, [])
