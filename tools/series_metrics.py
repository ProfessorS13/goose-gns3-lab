"""Measure a series point with the offline GOOSE analysis engine."""

from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
import json
import subprocess

from analyze_goose_capture import percentiles
from dataset_summary import dataset_summary, summarize_groups
from offline_review import milliseconds
from reconcile_goose_capture import alignment, parse_log
from scenario_delivery import active_tx_end, config_epochs, delivery, offset, read_json

NS = 1_000_000_000
PEAK_NS = 100_000_000
METHOD = "goose-series/v4"
MAX_TIMELINE_BINS = 120
LOAD_TOLERANCE_PCT = 5


def pair_key(pair):
    return [pair[key] for key in ("publisher", "subscriber", "stream")]


def signature(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def observation_mode(horizon_ms):
    return "capture_end" if horizon_ms is None else "fixed_horizon"


def interval(review, mode, t1, t2):
    if mode == "capture":
        return review.start, active_tx_end(review.folder, review.start, review.end)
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
    offsets = [row["wall_ns"] - (row["mono_before_ns"] + row["mono_after_ns"]) // 2 for row in clocks]
    delta = sum(offsets) // len(offsets)
    start = plan["groups"][0]["host_deadline_ns"] + delta - 150_000_000
    end = plan["groups"][-1]["host_deadline_ns"] + delta + 500_000_000
    if not review.start <= start < end <= review.end:
        raise ValueError("Часть сценарного окна выходит за пределы захвата. Укажите свой интервал.")
    return start, end


def traffic_index(capture):
    """Index frame sizes once for all publications, TAPs and epochs of a run."""
    fields = ("frame.number", "frame.interface_name", "frame.time_epoch", "frame.len", "eth.src", "eth.dst",
              "goose.appid", "goose.gocbRef", "goose.datSet", "goose.confRev")
    command = ["tshark", "-n", "-r", str(capture), "-Y", "goose", "-T", "fields", "-E", "occurrence=f"]
    command.extend(arg for field in fields for arg in ("-e", field))
    decoded = subprocess.run(command, capture_output=True, check=True, encoding="utf-8", timeout=90)
    index = defaultdict(list)
    for line in decoded.stdout.splitlines():
        number, tap, raw_time, length, mac, dest, appid, ref, dataset, revision = line.split("\t")
        if appid:
            identity = mac.lower(), dest.lower(), int(appid, 0), ref, dataset, revision
            index[identity, tap].append((int(number), int(Decimal(raw_time) * NS), int(length)))
    return index


def throughput(index, pair, publication, start, end):
    goose = publication["goose"]
    identity = (pair["source_mac"], goose["destination_mac"].lower(), goose["appid"],
                goose["gocb_ref"], goose["dataset_ref"], str(goose["conf_rev"]))
    lengths, totals = [0, 0], [0, 0]
    cohort_numbers = [set(), set()]
    for frame in pair.get("frames", ()):
        for numbers, field in zip(cohort_numbers, ("tx_numbers", "rx_numbers")):
            if len(frame[field]) == 1:
                numbers.add(frame[field][0])
    cohort_lengths = [0, 0]
    cohort_totals = [0, 0]
    bins = Counter()
    for side, tap in enumerate((pair["source_tap"], pair["target_tap"])):
        for number, timestamp, size in index.get((identity, tap), ()):
            if number in cohort_numbers[side]:
                cohort_lengths[side] += size
                cohort_totals[side] += 1
            if start <= timestamp < end:
                totals[side] += 1
                lengths[side] += size
                bucket = (timestamp - start) // PEAK_NS
                if side == 0 and start + (bucket + 1) * PEAK_NS <= end:
                    bins[bucket] += size
    duration = end - start
    rates_valid = duration > 0 and pair["window"]["capture_counters_clean"]
    return {"fps": totals[0] * NS / duration if rates_valid else None,
            "offered_kbps": lengths[0] * 8 * 10**6 / duration if rates_valid else None,
            "egress_kbps": lengths[1] * 8 * 10**6 / duration if rates_valid else None,
            "peak_kbps": (max(bins.values(), default=0) * 8 * 10**6 / PEAK_NS
                          if rates_valid and duration >= PEAK_NS else None),
            "rate_window_tx_frames": totals[0], "rate_window_rx_frames": totals[1],
            "rate_window_tx_l2_bytes": lengths[0], "rate_window_rx_l2_bytes": lengths[1],
            "cohort_tx_l2_bytes": cohort_lengths[0] if cohort_totals[0] == len(pair.get("frames", ())) else None,
            "cohort_rx_l2_bytes": (cohort_lengths[1] if cohort_totals[1] ==
                                   sum(frame["rx_ns"] is not None for frame in pair.get("frames", ())) else None)}


def coverage(review, pair, start, end, wait_ms):
    window = pair["window"]
    observed_start, observed_end = window["start_ns"], window["end_ns"]
    rate_start = max(start, observed_start) if observed_start is not None else None
    rate_end = min(end, observed_end) if observed_end is not None else None
    if rate_start is None or rate_end is None or rate_end <= rate_start:
        rate_start = rate_end = None
    effective_start = window.get("effective_tx_start_ns", rate_start)
    effective_end = window.get("effective_tx_end_ns")
    if "effective_tx_end_ns" not in window and rate_start is not None:
        # Legacy delivery used an inclusive latest TX with enough RX follow-up.
        effective_end = min(end, observed_end - wait_ms * 1_000_000 + 1)
    if effective_start is None or effective_end is None or effective_end <= effective_start:
        effective_start = effective_end = None

    def relative(timestamp):
        return milliseconds(timestamp - review.start) if timestamp is not None else None

    return {"t1": relative(start), "t2": relative(end),
            "effective_tx_t1_ms": relative(effective_start), "effective_tx_t2_ms": relative(effective_end),
            "rate_t1_ms": relative(rate_start), "rate_t2_ms": relative(rate_end),
            "rx_observation_end_ms": relative(window.get("rx_observation_end_ns", observed_end)),
            "partial_coverage": (start, end) != (effective_start, effective_end)}, rate_start, rate_end


def tap_metrics(pair):
    frames = pair.get("tap_delivery") or {}
    delay, jitter = frames.get("delay") or {}, frames.get("jitter_abs") or {}
    count, delivered = frames.get("eligible"), frames.get("observed")
    quality_ok = frames.get("quality_ok", False)
    return {"tap_quality_ok": quality_ok, "tap_quality_reasons": " | ".join(frames.get("quality_reasons", ())),
            "tap_quality_notes": " | ".join(frames.get("quality_notes", ())),
            "tap_note": pair.get("reason"), "source_frames": frames.get("source_frames"),
            "frames_tx": count, "frames_100ms": delivered, "delivery_ratio": frames.get("delivery_ratio"),
            "delivery_observed_ratio": frames.get("delivery_observed_ratio"),
            "frames_late": frames.get("receiver_after_deadline"), "frames_unseen": frames.get("receiver_unseen"),
            "frames_excluded_at_edges": frames.get("excluded_at_edges"),
            "frames_ambiguous_source": frames.get("ambiguous_source_frames"),
            "receiver_ambiguous": frames.get("receiver_ambiguous"),
            "negative_timestamp_matches": frames.get("negative_timestamp_matches"),
            "receiver_without_source": frames.get("receiver_without_source"),
            "receiver_incomplete_source_coverage": frames.get("receiver_incomplete_source_coverage"),
            "receiver_possible_pre_capture": frames.get("receiver_possible_pre_capture"),
            "receiver_before_selection": frames.get("receiver_before_selection"),
            "receiver_after_selection": frames.get("receiver_after_selection"),
            "receiver_observed_after_t2": frames.get("receiver_observed_after_t2"),
            "receiver_duplicates": frames.get("receiver_duplicates"),
            "receiver_reordered": frames.get("receiver_reordered"),
            "delay_samples": delay.get("samples"), "p50_us": delay.get("p50_us"), "p95_us": delay.get("p95_us"),
            "p99_us": delay.get("p99_us"), "p99_9_us": delay.get("p99.9_us"), "delay_max_us": delay.get("max_us"),
            "jitter_samples": jitter.get("samples"), "jitter_p50_us": jitter.get("p50_us"),
            "jitter_p95_us": jitter.get("p95_us"), "jitter_p99_us": jitter.get("p99_us"),
            "jitter_p99_9_us": jitter.get("p99.9_us"), "jitter_max_us": jitter.get("max_us")}


def update_intervals(point, resolution_us, groups=(), *, partial=False, note):
    gaps = []
    updates = 0
    for stamps in groups:
        ordered = sorted(stamps)
        updates += len(ordered)
        gaps.extend(second - first for first, second in zip(ordered, ordered[1:]))
    status = "partial" if gaps and partial else "available" if gaps else "insufficient_updates"
    return {"status": status, "measurement_point": point, "timing_resolution_us": resolution_us,
            "partial_coverage": partial, "updates": updates, "samples": len(gaps), "note": note,
            **percentiles(gaps, (50,)), "max_us": max(gaps) / 1000 if gaps else None}


def unavailable_intervals(point, resolution_us, note):
    return {**update_intervals(point, resolution_us, partial=True, note=note),
            "status": "unverified", "updates": None, "samples": None}


def pair_update_intervals(folder, pair, config, device, clocks, logs, start, end, horizon_ms):
    window = pair["window"]
    metric = pair.get("tap_delivery") or {}
    tap_note = ("Сопоставленные RX кадров выбранной когорты TX внутри окна, включая ретрансляции. "
                "Интервал измеряется между двумя соседними отметками RX.")
    tap = unavailable_intervals("subscriber_tap", None, pair.get("reason") or "Покрытие TAP не подтверждено.")
    if horizon_ms is not None:
        tap = unavailable_intervals("subscriber_tap", None, "Интервалы TAP доступны при наблюдении до конца записи.")
    elif metric.get("quality_ok") is True:
        arrivals = [frame["rx_ns"] for frame in pair.get("frames", ())
                    if frame["rx_ns"] is not None and start <= frame["rx_ns"] < end]
        tap = update_intervals("subscriber_tap", None, [arrivals], note=tap_note,
                               partial=bool(window.get("partial_coverage") or metric.get("excluded_at_edges")
                                            or metric.get("quality_notes") or window["start_ns"] > start
                                            or window["end_ns"] < end))

    try:
        low, high = alignment(*clocks, pair["target_tap"], start, end)
        node = pair["id"].split("/", 2)[1]
        path = folder / device.get("archive_log", f"{node}.log")
        if path not in logs:
            logs[path] = parse_log(path, config)
        provenance, events = logs[path]
        if provenance["run"] != device["run"]:
            raise ValueError("Журнал относится к другому запуску устройства.")
        groups = defaultdict(list)
        partial = False
        for event in events:
            if event["event"] != "RX_FRAME_ACCEPTED" or event["stream"] != pair["stream"]:
                continue
            stamp = event["mono_ms"] * 1_000_000
            first, last = stamp + low, stamp + 1_000_000 + high
            if start <= first and last <= end:
                groups[event["epoch"]].append(stamp)
            elif first < end and start < last:
                partial = True
        note = ("Записанные приёмы кадров, включая принятые ретрансляции, в пределах окна. "
                "Разрешение метки журнала 1 мс. Интервалы считаются внутри эпохи подписки.")
        app = update_intervals("subscriber_application", 1000, groups.values(), partial=partial, note=note)
        app["journal_coverage"] = "logged_events_only"
        app["subscription_epochs"] = len(groups)
    except (KeyError, OSError, ValueError) as error:
        app = unavailable_intervals("subscriber_application", 1000, str(error))
    return {"tap": tap, "application": app}


def matched_samples(frames):
    """Use each confirmed delay and the same adjacent-TX jitter rule as the TAP report."""
    delays, jitter = [], []
    previous = None
    tx_times = Counter(frame["tx_ns"] for frame in frames)
    for frame in sorted(frames, key=lambda row: row["tx_ns"]):
        tx, rx = frame["tx_ns"], frame["rx_ns"]
        if rx is None:
            previous = None
            continue
        delay = rx - tx
        delays.append(delay)
        ordered = tx_times[tx] == 1
        if ordered and previous is not None:
            jitter.append(abs(delay - previous))
        previous = delay if ordered else None
    return delays, jitter


def normalized_layout(folder):
    """Use archived link endpoints as port identities across recreated interfaces."""
    try:
        topology = read_json(folder / "topology.json")
        ovs = read_json(folder / "ovs.json")
        nodes = sorted((node["node_id"], node["name"], node["node_type"]) for node in topology["nodes"])
        links = []
        roles = {}
        for link in topology["links"]:
            endpoints = tuple(sorted((end["node_id"], end["adapter_number"], end["port_number"])
                                     for end in link["nodes"]))
            links.append(endpoints)
            if tap := link.get("tap"):
                if tap in roles:
                    raise ValueError("Один интерфейс связан с несколькими линиями.")
                roles[tap] = signature(endpoints)
        if not nodes or not links:
            return None, {}
        switches = []
        snapshots = (ovs.get("bridges") or {"single": ovs}).values()
        for snapshot in snapshots:
            config = snapshot["config"]
            if not config["ports"]:
                return None, {}
            ports = {roles.get(name, name): values for name, values in config["ports"].items()}
            mirror = config.get("mirror")
            if isinstance(mirror, dict) and isinstance(mirror.get("output"), str):
                mirror = dict(mirror, output=roles.get(mirror["output"], mirror["output"]))
                for direction in ("ingress", "egress", "sources"):
                    if direction in mirror:
                        mirror[direction] = sorted(roles.get(name, name) for name in mirror[direction])
            switches.append({"ports": ports, "mirror": mirror})
        return {"nodes": nodes, "links": sorted(links), "switches": sorted(switches, key=signature),
                "transport": topology.get("transport")}, roles
    except (OSError, KeyError, TypeError, ValueError):
        return None, {}


def normalized_qos(snapshot, roles):
    policies = {}
    for tap, policy in snapshot.get("port_configs", {}).items():
        role = roles.get(tap)
        effective = (snapshot.get("port_status") or {}).get(tap, {})
        config = {key: value for key, value in policy.items() if not (role and key == "port" and value == tap)}
        policies[role or tap] = {"config": config, "verified": effective.get("verified"), "backend": effective.get("backend"),
                                 "effective": effective.get("effective")}
    return policies


def load_control(folder, background, report):
    """Keep the nominal generator setting separate from measured generator and port rates."""
    utilization = report.get("link_utilization") or {}
    paths = defaultdict(set)
    for pair in report["pairs"]:
        if pair.get("subscriber") and pair.get("target_tap"):
            paths[pair["subscriber"]].add(pair["target_tap"])
    topology_path = folder / "topology.json"
    topology = read_json(topology_path) if topology_path.is_file() else {}
    nodes = {node["node_id"]: node for node in topology.get("nodes", [])}
    points = {p["tap"]: p for p in topology.get("capture_points", []) if p.get("tap")}
    bridges = {p["bridge"] for p in points.values() if p.get("bridge")}
    transit = []
    for link in topology.get("links", []):
        ends = [nodes.get(end.get("node_id"), {}) for end in link.get("nodes", [])]
        tap = link.get("tap")
        if not tap or len(ends) != 2:
            continue
        devices = [end for end in ends if end.get("node_type") == "docker"]
        if len(devices) == 1:
            paths[devices[0]["name"]].add(tap)
        if len(bridges) > 1 and all(end.get("node_type") in {"cloud", "ethernet_hub", "ethernet_switch"}
                                    for end in ends):
            metric = utilization.get(tap, {})
            transit.append({"tap": tap, "bridge": points.get(tap, {}).get("bridge"),
                            "line": " ↔ ".join(end["name"] for end in ends),
                            "tx_bps": metric.get("tx_bps"), "limit_bps": metric.get("limit_bps"),
                            "utilization_pct": metric.get("utilization_pct") if metric.get("status") == "available" else None,
                            "status": metric.get("status", "counters_unavailable")})
    nominal = background.get("target_kbps")
    target = background.get("target")
    candidates = paths.get(target, ()) if target else {tap for taps in paths.values() for tap in taps}
    limits = {utilization[tap]["limit_bps"] for tap in candidates if utilization.get(tap, {}).get("status") == "available"
              and (utilization[tap].get("limit_bps") or 0) > 0}
    # A positive setting needs an unambiguous destination. With the generator off, zero is common
    # to every verified positive port capacity; avoid inventing a reference when capacities differ.
    target_ok = background.get("status") == "off" if nominal == 0 else bool(target and len(candidates) == 1)
    limit = next(iter(limits)) if len(limits) == 1 else None
    established = target_ok and type(nominal) in (float, int) and nominal >= 0 and bool(limits)
    pct = 0 if established and nominal == 0 else (100_000 * nominal / limit if established and limit else None)
    measured = background.get("measured_kbps") if background.get("status") == "measured" else None
    status = "off" if background.get("status") == "off" and nominal == 0 else "unknown"
    deviation = None
    if measured is not None and type(nominal) in (float, int) and nominal > 0:
        deviation = 100 * (measured - nominal) / nominal
        if abs(deviation) <= LOAD_TOLERANCE_PCT:
            status = "within_tolerance"
        else:
            status = "below_target" if deviation < 0 else "above_target"
    measured_pct = 100_000 * measured / limit if measured is not None and limit else None
    return {"offered_background_pct": pct, "background_nominal_kbps": nominal,
            "background_reference_limit_bps": limit, "background_reference_device": target,
            "generator_measured_kbps": measured, "generator_measured_pct": measured_pct,
            "load_level_status": status, "generator_deviation_pct": deviation,
            "load_tolerance_pct": LOAD_TOLERANCE_PCT, "transit_ports": transit,
            "ovs_bridge_count": len(bridges) or None}


def dataset_load_metrics(dataset, groups, pair_series, horizon_ms):
    streams = {item["stream"] for item in dataset["publications"]}
    statuses = {(group["publisher"], sub["subscriber"], group["stream"]): sub["status"]
                for group in groups if group["publisher"] == dataset["publisher"] and group["stream"] in streams
                for sub in group["subscribers"]}
    included = {key for key, status in statuses.items() if status in {"available", "partial", "no_tx"}}
    rates = defaultdict(set)
    components = defaultdict(list)
    delays, jitter, conditions, background_signatures, backgrounds = [], [], [], [], set()
    for pair, row in pair_series:
        key = tuple(pair_key(pair))
        if key not in included:
            continue
        conditions.append((key, row["conditions"]))
        background_signatures.append((key, row["background_conditions"]))
        backgrounds.add((row["background_offered_kbps"], row["background_route"]))
        for field, value in row["condition_components"].items():
            components[field].append((key, value))
        rates[pair["stream"]].add(tuple(row.get(field) for field in ("fps", "offered_kbps", "rate_t1_ms", "rate_t2_ms")))
        if horizon_ms is None:
            samples, variation = matched_samples(pair.get("frames", ()))
            delays.extend(samples)
            jitter.extend(variation)
    # A publisher's stream is emitted once even if multiple subscribers receive it.
    offers = [next(iter(options)) for options in rates.values() if len(options) == 1]
    rate_ok = (len(offers) == len(streams) and bool(offers) and all(None not in row for row in offers)
               and len({row[2:] for row in offers}) == 1)
    coverage = dataset["status"] in {"partial", "unverified"} or bool(included - {key for key, _ in conditions})
    common = {"expected_pairs": sorted(statuses), "horizon_ms": horizon_ms}
    background_rate, route = next(iter(backgrounds)) if len(backgrounds) == 1 else (None, None)
    comparable_background = (len(backgrounds) == 1 and background_signatures
                             and all(value is not None for _, value in background_signatures))
    return {"conditions": signature(dict(common, conditions=sorted(conditions))),
            "condition_components": {field: signature(sorted(values)) for field, values in components.items()},
            "background_conditions": (signature(dict(common, conditions=sorted(background_signatures)))
                                      if comparable_background else None),
            "background_offered_kbps": background_rate, "background_route": route,
            "fps": sum(row[0] for row in offers) if rate_ok else None,
            "offered_kbps": sum(row[1] for row in offers) if rate_ok else None,
            "partial_coverage": coverage, "delay_samples": len(delays) if horizon_ms is None else None,
            **percentiles(delays, (50, 95, 99, 99.9)), "delay_max_us": max(delays) / 1000 if delays else None,
            "jitter_samples": len(jitter) if horizon_ms is None else None,
            **{f"jitter_{key}": value for key, value in percentiles(jitter, (50, 95, 99, 99.9)).items()},
            "jitter_max_us": max(jitter) / 1000 if jitter else None}


def timeline_grid(start, end):
    """Align all pairs and DataSets of one run on the same TX intervals."""
    seconds = max(1, (end - start + MAX_TIMELINE_BINS * NS - 1) // (MAX_TIMELINE_BINS * NS))
    width = seconds * NS
    return width, [(left, min(end, left + width)) for left in range(start, end, width)]


def pair_timeline(pair, grid, width, expected_start, expected_end, wait_ns):
    metric = pair.get("tap_delivery") or {}
    window = pair["window"]
    good = metric.get("quality_ok") is True
    first = window.get("effective_tx_start_ns")
    last = window.get("effective_tx_end_ns")
    bins = []
    for start, end in grid:
        start, end = max(start, expected_start), min(end, expected_end)
        if start >= end:
            bins.append(None)
            continue
        covered = good and first is not None and last is not None and first < end and start < last
        partial = (not covered or first > start or last < end
                   or bool(metric.get("ambiguous_source_frames") or metric.get("quality_notes")))
        bins.append({"eligible": 0, "on_time": 0, "late": 0, "unseen": 0, "delays": [], "partial": partial} if covered else
                    {"partial": True})
    if not good:
        return bins
    for frame in pair.get("frames", ()):
        tx, rx = frame["tx_ns"], frame["rx_ns"]
        bucket = (tx - grid[0][0]) // width
        if not 0 <= bucket < len(bins) or not expected_start <= tx < expected_end:
            continue
        point = bins[bucket]
        if point is None or "eligible" not in point:
            continue
        point["eligible"] += 1
        if rx is None:
            point["unseen"] += 1
        else:
            delay = rx - tx
            point["delays"].append(delay)
            point["on_time" if delay <= wait_ns else "late"] += 1
    return bins


def dataset_timeline(data, pair_bins, grid, expected_start, expected_end):
    streams = {item["stream"] for item in data["publications"]}
    matching = [bins for pair, bins in pair_bins
                if pair["publisher"] == data["publisher"] and pair["stream"] in streams]
    incomplete = (not data["inventory_complete"] or data["unverified_pairs"]
                  or len(matching) != data["expected_pairs"])
    bins = []
    for index, (start, end) in enumerate(grid):
        if not data["expected_pairs"] or max(start, expected_start) >= min(end, expected_end):
            bins.append(None)
            continue
        parts = [part[index] for part in matching if part[index] is not None]
        covered = [part for part in parts if "eligible" in part]
        if not covered:
            bins.append({"partial": True})
            continue
        bins.append({**{key: sum(part[key] for part in covered) for key in ("eligible", "on_time", "late", "unseen")},
                     "delays": [delay for part in covered for delay in part["delays"]],
                     "partial": bool(incomplete or any(part["partial"] for part in parts))})
    return bins


def timeline_points(bins):
    points = []
    for point in bins:
        if point is None or "eligible" not in point:
            points.append(None if point is None else {"partial": True})
        else:
            data = {key: value for key, value in point.items() if key != "delays"}
            delays = point["delays"]
            points.append({**data, "delay_samples": len(delays), **percentiles(delays, (50, 95, 99))})
    return points


def metrics_row(review, report, pair, pub, devices, qos, after, timing, index, start, end, experiment):
    windows, rate_start, rate_end = coverage(review, pair, start, end, report["network_wait_ms"])
    node, receiver, _ = pair["id"].split("/", 2)
    counts = (throughput(index, pair, pub, rate_start, rate_end)
              if rate_start is not None and pair.get("source_mac") else {})
    tap = pair["target_tap"]
    policy = qos.get("port_configs", {}).get(tap, {})
    egress = pair.get("egress") or {}
    counter_window = egress.get("window") or {}
    fixed = pair.get("tap_fixed_horizon") or {}
    horizon_ms = report.get("network_horizon_ms")
    observation = pair.get("tap_delivery") if horizon_ms is None else pair.get("tap_fixed_horizon")
    if observation is not None:
        observation = {**observation, "partial_coverage": bool(observation.get("partial_coverage")
                       or observation.get("excluded_at_edges") or pair["window"].get("partial_coverage"))}

    def horizon_offset(key):
        value = fixed.get(key)
        return milliseconds(value - review.start) if value is not None else None

    fixed_bounds = tuple(horizon_offset(key) for key in ("effective_tx_start_ns", "effective_tx_end_ns",
                                                          "rx_observation_end_ns"))
    tx_start, tx_end, rx_end = ((windows["effective_tx_t1_ms"], windows["effective_tx_t2_ms"],
                                 windows["rx_observation_end_ms"]) if horizon_ms is None else fixed_bounds)
    ttl = pub["goose"]["timing"]
    link_counters = report.get("tap_counters", {}).get(tap, {})
    tt6 = pair.get("tt6") or {}
    checks = report["mandatory_checks"]
    pair_checks = {key: next((row["status"] for row in checks[key]["pairs"] if row["id"] == pair["id"]),
                             "not_applicable" if key == "tt6" else "unverified") for key in ("tap", "tt6")}
    deadlines = review.manifest.get("deadlines") or {}
    port_before = qos.get("port_status", {}).get(tap, {})
    port_after = after.get("port_status", {}).get(tap, {})
    stable_policy = policy == after.get("port_configs", {}).get(tap, {})
    stable_readback = (port_before.get("verified") and port_after.get("verified")
                       and port_before.get("effective") == port_after.get("effective"))
    limit = (policy.get("limit_kbps") or None) if stable_policy and stable_readback else None
    runtime = [{field: devices[device].get(field) for field in ("image_id", "binary_sha256")}
               for device in (node, receiver)]
    vm = review.vm_resources or {}
    research = review.manifest.get("research_series")
    research = {key: research.get(key) for key in ("transport", "topology", "template")} if isinstance(research, dict) else None
    stable = {"publication": {key: value for key, value in pub["goose"].items() if key != "timing"},
              "dataset": pub["dataset"], "layout": experiment["layout"],
              "research_series": research,
              "qos": experiment["qos"], "qos_after": experiment["qos_after"],
              "runtime": runtime, "vm": {field: vm.get(field) for field in ("kernel", "vcpus", "memory_total_mib")},
              "mode": review.manifest.get("mode"), "pair": (node, receiver, pair.get("epoch")),
              "observation": {"horizon_ms": horizon_ms, "tx_selection_mode": report.get("tx_selection_mode")},
              "scenario": timing.get("scenario_sha256"), "project": review.manifest["project"]}
    background = experiment["background"]
    background_rate = background.get("measured_kbps") if background.get("status") == "measured" else None
    traffic = review.manifest.get("traffic") or {}
    route = (signature([background["source"], background["target"], background.get("frame_bytes"),
                        traffic.get("pcp"), traffic.get("mode", "CBR")])
             if background.get("source") and background.get("target") else None)
    background_conditions = (signature(dict(stable, timing=ttl))
                             if experiment["layout"] and stable["scenario"] and background.get("status") in {"measured", "off"}
                             and experiment["qos_verified"] and report.get("tx_selection_mode") != "explicit"
                             and (background.get("status") == "off" or route) else None)
    timing_without_rate = {key: value for key, value in ttl.items() if key != "steady_interval_ms"}
    components = {
        "topology": [stable["project"], stable["layout"], stable["pair"], (research or {}).get("topology")],
        "transport": [(research or {}).get("transport"), (research or {}).get("template")],
        "ovs": [stable["qos"], stable["qos_after"]], "scenario": [stable["scenario"], stable["mode"]],
        "runtime": [runtime, stable["vm"]], "publication": [stable["publication"], stable["dataset"], timing_without_rate],
        "observation": stable["observation"], "publication_rate": ttl.get("steady_interval_ms"),
        "traffic": review.manifest.get("traffic"),
    }
    return {**windows, **counts, **tap_metrics(pair), "series_method": METHOD,
            **experiment["load_control"],
            "publisher": pair["publisher"], "subscriber": pair["subscriber"], "stream": pair["stream"],
            "dataset_ref": pub["goose"]["dataset_ref"], "gocb_ref": pub["goose"]["gocb_ref"],
            "conf_rev": pub["goose"]["conf_rev"], "epoch": pair.get("epoch"),
            "horizon_ms": horizon_ms, "tap_fixed_horizon": pair.get("tap_fixed_horizon"),
            "rx_observation_mode": observation_mode(horizon_ms),
            "tx_selection_mode": report.get("tx_selection_mode"),
            "capture_tail_requested_ms": (report.get("traffic_phases") or {}).get("capture_tail_requested_ms"),
            "capture_tail_confirmed_ms": report.get("capture_tail_confirmed_ms"),
            "tap_observation": observation,
            "observation_tx_t1_ms": tx_start, "observation_tx_t2_ms": tx_end, "observation_rx_end_ms": rx_end,
            "horizon_effective_tx_t1_ms": fixed_bounds[0], "horizon_effective_tx_t2_ms": fixed_bounds[1],
            "horizon_rx_end_ms": fixed_bounds[2],
            "schedule_1ms_status": checks["schedule"]["status"], "schedule_1ms_worst_ns": checks["schedule"]["worst_lateness_ns"],
            "tap_100ms_status": pair_checks["tap"], "tt6_3ms_status": pair_checks["tt6"],
            "delivery_method": report.get("tap_method", report["format"]),
            "network_wait_ms": report["network_wait_ms"], "tt6_method": report.get("tt6_method"),
            "tt6_limit_ns": tt6.get("limit_ns"),
            "flow_id": pair["id"], "source_tap": pair["source_tap"], "target_tap": tap,
            "egress": egress,
            "egress_utilization_pct": egress.get("utilization_pct"),
            "egress_utilization_limit_bps": egress.get("limit_bps"),
            "egress_utilization_status": egress.get("status"),
            "egress_total_bps": egress.get("tx_bps"),
            "ingress_total_bps": egress.get("rx_bps"),
            "tap_counter_scope": egress.get("counter_scope"),
            "egress_utilization_t1_ms": ((int(counter_window["start_ns"]) - review.start) / 10**6
                                         if counter_window else None),
            "egress_utilization_t2_ms": ((int(counter_window["end_ns"]) - review.start) / 10**6
                                         if counter_window else None),
            "target_rx_dropped_status": link_counters.get("status"),
            "target_rx_dropped_delta": link_counters.get("rx_dropped_delta"),
            "pcapng_sha256": report.get("pcapng_sha256"),
            "period_ms": ttl["steady_interval_ms"], "fields": len(pub["dataset"]),
            "limit_kbps": limit, "qos_backend": port_before.get("backend") or policy.get("backend"),
            "qos_readback_verified": bool(stable_policy and stable_readback),
            "qos_policy_stable": stable_policy, "rate_traffic": "selected_goose", "peak_window_ms": PEAK_NS // 1_000_000,
            "vm_kernel": vm.get("kernel"), "vm_vcpus": vm.get("vcpus"),
            "vm_cpu_busy_pct": vm.get("cpu_busy_pct"), "vm_cpu_steal_pct": vm.get("cpu_steal_pct"),
            "changes": tt6.get("changes"), "changes_3ms": tt6.get("on_time"),
            "changes_late": tt6.get("late"), "changes_unseen": tt6.get("not_observed"),
            "changes_unverified": tt6.get("unverified"), "tt6_note": tt6.get("reason"),
            "scenario_timing": timing.get("deadline_result", {}).get("status"),
            "scenario_late_limit_us": deadlines.get("max_late_us"),
            "scenario_skew_limit_us": deadlines.get("max_skew_us"),
            "scenario_late_ns": timing.get("deadline_result", {}).get("worst_lateness_ns"),
            "conditions": signature(dict(stable, traffic=review.manifest.get("traffic"),
                                         timing=timing_without_rate)),
            "condition_components": {field: signature(value) for field, value in components.items()},
            "background_offered_kbps": background_rate, "background_route": route,
            "background_conditions": background_conditions}


def measure_run(review, key, mode, t1, t2, horizon_ms=None):
    if not review.verified_window:
        raise ValueError("В архиве нет подтверждённых границ захвата.")
    start, end = interval(review, mode, t1, t2)
    width, grid = timeline_grid(start, end)
    selection = None if mode == "capture" else (start, end)
    report = delivery(review.folder, review.manifest["id"], input_hashes=review.hashes,
                      selection_ns=selection, include_frames=True, horizon_ms=horizon_ms)
    pairs = report["pairs"]
    if key is not None:
        if report.get("reason"):
            raise ValueError(report["reason"])
        pairs = [pair for pair in pairs if pair_key(pair) == key]
        if len(pairs) != 1 or pairs[0].get("epoch") is not None:
            raise ValueError("Для этого периода нужна одна непрерывная конфигурация выбранной пары.")
    devices = read_json(review.folder / "devices.json")
    configs = {node: read_json(review.folder / f"{node}.config.json") for node in devices}
    epochs, gaps = config_epochs(review.folder, review.start, review.end, configs, devices)
    snapshots = []
    for name in ("qos-before.json", "qos-after.json", "timing.json"):
        path = review.folder / name
        snapshots.append(read_json(path) if path.is_file() else {})
    layout, roles = normalized_layout(review.folder)
    qos_before, qos_after = (normalized_qos(item, roles) for item in snapshots[:2])
    experiment = {"layout": layout, "qos": qos_before, "qos_after": qos_after,
                  "qos_verified": (qos_before == qos_after and all("port_configs" in item for item in snapshots[:2])
                                   and all(item["verified"] is True for item in qos_before.values())),
                  "background": review.background() if hasattr(review, "background") else {}}
    experiment["load_control"] = load_control(review.folder, experiment["background"], report)
    metadata = review.manifest.get("research_series") or {}
    if isinstance(metadata, dict) and isinstance(metadata.get("topology"), str):
        experiment["load_control"]["topology_label"] = metadata["topology"]
    index = traffic_index(review.folder / "capture.pcapng") if any(pair.get("source_mac") for pair in pairs) else {}
    rows, publications, datasets = [], [], []
    clocks = tuple(read_json(review.folder / f"clock-{edge}.json") for edge in ("before", "after")) if pairs else ()
    logs = {}
    unmapped = report.get("unmapped_devices", [])
    overlaps_gap = any(gap["start_ns"] < end and gap["end_ns"] > start for gap in gaps)
    complete = not overlaps_gap and not report.get("reason")
    for epoch, configurations, active in epochs:
        if epoch and (epoch["start_ns"] >= end or epoch["end_ns"] <= start):
            continue
        version = epoch["version"] if epoch else None
        expected_start = max(start, epoch["start_ns"]) if epoch else start
        expected_end = min(end, epoch["end_ns"]) if epoch else end
        matching = [pair for pair in pairs if pair.get("epoch") == version]
        pair_bins, pair_series = [], []
        for pair in matching:
            node, receiver, _ = pair["id"].split("/", 2)
            pub = next(item for item in configurations[node]["publications"] if item["stream_id"] == pair["stream"])
            row = metrics_row(review, report, pair, pub, active, *snapshots, index, start, end, experiment)
            row["rx_update_intervals"] = pair_update_intervals(review.folder, pair, configurations[receiver],
                                                               active[receiver], clocks, logs, expected_start,
                                                               expected_end, horizon_ms)
            pair_series.append((pair, row))
            if key is None and horizon_ms is None:
                bins = pair_timeline(pair, grid, width, expected_start, expected_end, report["network_wait_ms"] * 1_000_000)
                pair_bins.append((pair, bins))
                row["timeline"] = timeline_points(bins)
            rows.append(row)
        if key is not None:
            continue
        summary = dataset_summary(configurations, matching, horizon_ms=horizon_ms, unmapped_devices=unmapped)
        complete = complete and summary["totals"]["inventory_complete"]
        publications.extend(dict(group, epoch=version) for group in summary["groups"])
        for dataset in summary["datasets"]:
            dataset["load_metrics"] = dataset_load_metrics(dataset, summary["groups"], pair_series, horizon_ms)
            if horizon_ms is None:
                dataset["timeline"] = timeline_points(dataset_timeline(dataset, pair_bins, grid, expected_start, expected_end))
            datasets.append(dict(dataset, epoch=version))
    if key is not None:
        return rows[0]
    return {"rows": rows, "publications": publications, "datasets": datasets, "horizon_ms": horizon_ms,
            "load_control": experiment["load_control"],
            "asdr": report.get("asdr"),
            "timeline_bins_ms": [[(left - review.start) / 1_000_000, (right - review.start) / 1_000_000]
                                 for left, right in grid] if horizon_ms is None else [],
            "rx_observation_mode": observation_mode(horizon_ms), "capture_tail": review.manifest.get("capture_tail"),
            "traffic_phases": report.get("traffic_phases"), "active_window_error": report.get("active_window_error"),
            "capture_tail_confirmed_ms": report.get("capture_tail_confirmed_ms"),
            "tx_selection_mode": report.get("tx_selection_mode"),
            "summary": summarize_groups(publications, inventory_complete=complete),
            "unmapped_devices": unmapped, "error": report.get("reason"),
            "mandatory_checks": report["mandatory_checks"], "config_transition_in_window": overlaps_gap,
            "t1": milliseconds(start - review.start), "t2": milliseconds(end - review.start)}


def point(review, key, mode, t1, t2):
    return measure_run(review, key, mode, t1, t2)
