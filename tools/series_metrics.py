"""Measure a series point with the offline GOOSE analysis engine."""

from collections import Counter
from decimal import Decimal
from hashlib import sha256
import json
from statistics import median
import subprocess

from offline_review import milliseconds
from scenario_delivery import delivery, offset, read_json

NS = 1_000_000_000
PEAK_NS = 100_000_000


def pair_key(pair):
    return [pair[key] for key in ("publisher", "subscriber", "stream")]


def interval(review, mode, t1, t2):
    if mode == "capture":
        return review.start, review.end
    if mode == "manual":
        start, end = review.start + offset(t1), review.start + offset(t2)
        if not review.start <= start < end <= review.end:
            raise ValueError("Укажите t1 < t2 в пределах захвата этого прогона.")
        return start, end
    if mode != "scenario":
        raise ValueError("Неизвестный режим выбора интервала.")
    timing = review.folder / "timing.json"
    if not timing.is_file():
        raise ValueError("В архиве нет сценарного расписания. Выберите весь захват или свой интервал.")
    plan = read_json(timing)
    if plan["status"] != "complete" or not plan["groups"]:
        raise ValueError("В этом прогоне расписание выполнено не полностью.")
    clocks = [read_json(review.folder / f"clock-{phase}.json") for phase in ("before", "after")]
    delta = median([row["wall_ns"] - (row["mono_before_ns"] + row["mono_after_ns"]) // 2 for row in clocks])
    start = plan["groups"][0]["host_deadline_ns"] + int(delta) - 150_000_000
    end = plan["groups"][-1]["host_deadline_ns"] + int(delta) + 500_000_000
    if not review.start <= start < end <= review.end:
        raise ValueError("Часть сценарного окна выходит за пределы захвата. Укажите свой интервал.")
    return start, end


def throughput(capture, pair, publication, start, end):
    names = pair["source_tap"], pair["target_tap"]
    names_lookup = {name: index for index, name in enumerate(names)}
    goose = publication["goose"]
    identity = (pair["source_mac"], goose["destination_mac"].lower(), goose["appid"],
                goose["gocb_ref"], goose["dataset_ref"], str(goose["conf_rev"]))
    fields = ("frame.interface_name", "frame.time_epoch", "frame.len", "eth.src", "eth.dst",
              "goose.appid", "goose.gocbRef", "goose.datSet", "goose.confRev")
    command = ["tshark", "-n", "-r", str(capture), "-Y", "goose", "-T", "fields", "-E", "occurrence=f"]
    command.extend(arg for field in fields for arg in ("-e", field))
    decoded = subprocess.run(command, capture_output=True, check=True, encoding="utf-8", timeout=90)
    lengths, totals = [0, 0], [0, 0]
    bins = Counter()
    for line in decoded.stdout.splitlines():
        tap, raw_time, length, mac, dest, appid, ref, dataset, revision = line.split("\t")
        if (tap not in names_lookup or not appid or
                (mac.lower(), dest.lower(), int(appid, 0), ref, dataset, revision) != identity):
            continue
        timestamp = int(Decimal(raw_time) * NS)
        if not start <= timestamp < end:
            continue
        side, size = names_lookup[tap], int(length)
        totals[side] += 1
        lengths[side] += size
        bucket = (timestamp - start) // PEAK_NS
        if side == 0 and start + (bucket + 1) * PEAK_NS <= end:
            bins[bucket] += size
    return {"fps": totals[0] * NS / (end-start),
            "offered_kbps": lengths[0] * 8 * 10**6 / (end-start),
            "egress_kbps": lengths[1] * 8 * 10**6 / (end-start),
            "peak_kbps": max(bins.values(), default=0) * 8 * 10**6 / PEAK_NS if end-start >= PEAK_NS else None}


def point(review, key, mode, t1, t2):
    if not review.verified_window:
        raise ValueError("В архиве нет подтверждённых границ захвата.")
    start, end = interval(review, mode, t1, t2)
    report = delivery(review.folder, review.manifest["id"], input_hashes=review.hashes, selection_ns=(start, end))
    if report.get("reason"):
        raise ValueError(report["reason"])
    pairs = [pair for pair in report["pairs"] if pair_key(pair) == key]
    if len(pairs) != 1 or pairs[0].get("epoch") is not None:
        raise ValueError("Для этого периода нужна одна непрерывная конфигурация выбранной пары.")
    pair = pairs[0]
    frames = pair.get("tap_delivery") or {}
    if not frames.get("quality_ok") or not frames.get("eligible"):
        raise ValueError(pair.get("reason", "Нет пригодных кадров с подтверждённым сопоставлением в этом окне."))
    node = pair["id"].split("/")[0]
    config = read_json(review.folder / f"{node}.config.json")
    pub = next(stream for stream in config["publications"] if stream["stream_id"] == pair["stream"])
    counts = throughput(review.folder / "capture.pcapng", pair, pub, start, end)
    qos_path = review.folder / "qos-before.json"
    after_path = review.folder / "qos-after.json"
    qos = read_json(qos_path) if qos_path.is_file() else {}
    after = read_json(after_path) if after_path.is_file() else {}
    tap = pair["target_tap"]
    policy = qos.get("port_configs", {}).get(tap, {})
    if policy != after.get("port_configs", {}).get(tap, {}):
        raise ValueError("Конфигурация выходного порта изменилась во время прогона.")
    limit = policy.get("limit_kbps") or None
    ttl = pub["goose"]["timing"]
    timing_path = review.folder / "timing.json"
    timing = read_json(timing_path) if timing_path.is_file() else {}
    tt6 = pair.get("tt6") or {}
    # Keep one curve only for equal conditions. An unverified port still has absolute rates.
    stable = {"publication": {key: value for key, value in pub["goose"].items() if key != "timing"},
              "dataset": pub["dataset"], "timing": {key: value for key, value in ttl.items() if key != "steady_interval_ms"},
              "qos": policy, "traffic": review.manifest.get("traffic"), "mode": review.manifest.get("mode"),
              "scenario": timing.get("scenario_sha256"), "project": review.manifest["project"]}
    port_before = qos.get("port_status", {}).get(tap, {})
    port_after = after.get("port_status", {}).get(tap, {})
    if policy.get("backend") == "tc-ets" and not (port_before.get("verified") and port_after.get("verified")):
        limit = None
    return {**counts, "t1": milliseconds(start-review.start), "t2": milliseconds(end-review.start),
            "flow_id": pair["id"], "period_ms": ttl["steady_interval_ms"], "fields": len(pub["dataset"]),
            "limit_kbps": limit, "frames_tx": frames["eligible"], "frames_100ms": frames["observed"],
            "frames_late": frames["receiver_after_deadline"], "frames_unseen": frames["receiver_unseen"],
            "p99_us": frames["delay"]["p99_us"], "jitter_p95_us": frames["jitter_abs"]["p95_us"],
            "changes": tt6.get("changes"), "changes_3ms": tt6.get("on_time"),
            "changes_late": tt6.get("late"), "changes_unseen": tt6.get("not_observed"),
            "changes_unverified": tt6.get("unverified"), "tt6_note": tt6.get("reason"),
            "scenario_timing": timing.get("deadline_result", {}).get("status"),
            "scenario_late_ns": timing.get("deadline_result", {}).get("worst_lateness_ns"),
            "conditions": sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()}
