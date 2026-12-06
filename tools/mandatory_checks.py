"""Fixed schedule, TAP delivery and changed-state checks over measured evidence."""

from goose_timing import MS, TT6_LIMIT_NS, TT6_STREAM


FORMAT = "goose-mandatory-checks/v1"
TAP_METHOD = "goose-tap-cohort/v2"
TT6_METHOD = "goose-changed-state-tt6/v2"
TAP_LIMIT_MS = 100
SCHEDULE_LIMIT_US = 1000
DEFAULT_DEADLINES_US = {"max_late_us": SCHEDULE_LIMIT_US, "max_skew_us": SCHEDULE_LIMIT_US}


def validate_deadlines(profile):
    if profile is None:
        return dict(DEFAULT_DEADLINES_US)
    if (not isinstance(profile, dict) or profile.keys() != DEFAULT_DEADLINES_US.keys()
            or any(type(value) is not int or not 1 <= value <= 1_000_000 for value in profile.values())):
        raise ValueError("Задайте пределы опоздания и разброса целыми числами от 1 до 1000000 мкс.")
    return dict(profile)


def deadline_verdict(report, profile):
    failures = []
    if report["status"] != "complete" or not report["groups"]:
        return {"status": "unverified", "violations": failures}
    worst_lateness = 0
    worst_skew = None
    for group in report["groups"]:
        deadline = group["host_deadline_ns"]
        for step in group["steps"]:
            measured = (step["decision_lateness_ns"] if step["status"] == "no_change"
                        else step["apply_lateness_ns"][1])
            worst_lateness = max(worst_lateness, measured)
            if measured > profile["max_late_us"] * 1_000:
                failures.append({"kind": "lateness", "deadline_ns": deadline, "node": step["node"],
                                 "stream": step["stream"], "step": step["step"], "measured_ns": measured,
                                 "limit_us": profile["max_late_us"]})
        span = group["apply_span_ns"]
        if span is not None:
            worst_skew = max(worst_skew or 0, span[1])
            if span[1] > profile["max_skew_us"] * 1_000:
                failures.append({"kind": "skew", "deadline_ns": deadline, "measured_ns": span[1],
                                 "limit_us": profile["max_skew_us"]})
    return {"status": "violated" if failures else "verified", "violations": failures,
            "worst_lateness_ns": worst_lateness, "worst_skew_ns": worst_skew}


def schedule_check(timing):
    result = dict(scope="run", limit_ms=1, status="unverified", complete=False, violations=[],
                  expected_steps=None, measured_steps=0, worst_lateness_ns=None, worst_skew_ns=None)
    if not timing or not timing.get("groups"):
        return dict(result, reason="Нет измеренных шагов расписания.")
    try:
        expected = 0
        measured = 0
        groups = []
        for group in timing["groups"]:
            expected += len(group["steps"])
            known = [step for step in group["steps"] if step["status"] in ("applied", "no_change")]
            if known:
                measured += len(known)
                groups.append(dict(group, steps=known))
        result.update(expected_steps=expected, measured_steps=measured)
        if not measured:
            return dict(result, reason="Применение шагов не подтверждено.")
        verdict = deadline_verdict({"status": "complete", "groups": groups},
                                   {"max_late_us": SCHEDULE_LIMIT_US, "max_skew_us": SCHEDULE_LIMIT_US})
        complete = timing["status"] == "complete" and measured == expected
        result.update(verdict, complete=complete)
        result["status"] = ("failed" if verdict["violations"] else
                            "passed" if complete else "unverified")
        if not complete:
            result["reason"] = "Исполнение расписания подтверждено частично."
        return result
    except (KeyError, IndexError, TypeError, ValueError):
        return dict(result, reason="В отчёте расписания отсутствуют корректные метки исполнения.")


def valid_counts(*values):
    return all(type(value) is int and value >= 0 for value in values)


def tap_pair(pair, delivery):
    net = pair.get("tap_delivery") or {}
    window = pair.get("window") or {}
    row = dict(status="unverified", eligible=net.get("eligible"), on_time=net.get("observed"),
               late=net.get("receiver_after_deadline"), not_observed=net.get("receiver_unseen"),
               excluded_at_edges=net.get("excluded_at_edges"), quality_notes=net.get("quality_notes", []),
               partial_coverage=bool(window.get("partial_coverage")))
    if delivery.get("tap_method") != TAP_METHOD or delivery.get("network_wait_ms") != TAP_LIMIT_MS:
        return dict(row, reason="Требуется пересчёт исходного PCAPNG действующей методикой для 100 мс.")
    if not net or not window.get("window_available") or not net.get("quality_ok"):
        return dict(row, reason=pair.get("reason") or "Качество захвата не подтверждено.",
                    quality_reasons=net.get("quality_reasons", []))
    total, on_time, late, unseen = (row[key] for key in ("eligible", "on_time", "late", "not_observed"))
    if not valid_counts(total, on_time, late, unseen) or total != on_time + late + unseen or not total:
        return dict(row, reason="Нет пригодной когорты TX с согласованными счётчиками.")
    if late or unseen:
        row["status"] = "failed"
    elif row["partial_coverage"] or net.get("ambiguous_source_frames"):
        row["reason"] = "Выбранные передачи покрыты частично или сопоставлены неоднозначно."
    else:
        row["status"] = "passed"
    return row


def tt6_pair(pair, delivery):
    tt6 = pair.get("tt6") or {}
    counters = ("changes", "on_time", "late", "not_observed", "unverified")
    row = dict.fromkeys(counters)
    row.update(status="unverified")
    if not tt6:
        return dict(row, reason="Нет измерения TT6 для этой пары и эпохи конфигурации.")
    if delivery.get("tt6_method") != TT6_METHOD or tt6.get("limit_ns") != TT6_LIMIT_NS:
        return dict(row, reason="Требуется пересчёт TT6 по журналам и подтверждённым часам.")
    row.update({key: tt6.get(key) for key in counters})
    if not valid_counts(*(row[key] for key in counters)) or row["changes"] != sum(row[key] for key in counters[1:]):
        return dict(row, reason=tt6.get("reason") or "Не подтверждено число изменений и событий приёма.")
    if row["late"] or row["not_observed"]:
        row["status"] = "failed"
    elif row["changes"] and not row["unverified"]:
        row["status"] = "passed"
    else:
        row["reason"] = tt6.get("reason") or "Нет полного наблюдения назначенных изменений."
    return row


def combined_status(rows, incomplete=False):
    statuses = {row["status"] for row in rows} - {"not_applicable"}
    if "failed" in statuses:
        return "failed"
    return "passed" if statuses == {"passed"} and not incomplete else "unverified"


def delivery_check(delivery, limit_ms, evaluate, pairs):
    rows = []
    for pair in pairs:
        label = {key: pair[key] for key in ("id", "publisher", "subscriber", "stream", "epoch") if key in pair}
        rows.append(dict(label, **evaluate(pair, delivery)))
    unmapped = delivery.get("unmapped_devices", [])
    blocked = delivery.get("status") == "unavailable"
    selected = delivery.get("selection_ns")
    gaps = [gap for gap in delivery.get("config_transitions", ())
            if selected is None or (gap["start_ns"] < selected[1] and selected[0] < gap["end_ns"])]
    result = dict(limit_ms=limit_ms, scope="selection" if delivery.get("selection_ns") else "capture",
                  status=combined_status(rows, bool(unmapped or gaps) or blocked), pairs=rows)
    if not rows or blocked:
        result["reason"] = delivery.get("reason") or "Нет подтверждённых измерений для подходящих пар."
    if unmapped:
        result["unmapped_devices"] = unmapped
    if gaps:
        result["config_gaps"] = gaps
    return result


def mandatory_checks(timing, delivery):
    """Keep the schedule run-wide; evaluate TAP and TT6 for the delivery report's TX selection."""
    delivery = delivery or {}
    pairs = delivery.get("pairs", [])
    schedule = schedule_check(timing)
    tap = delivery_check(delivery, TAP_LIMIT_MS, tap_pair, pairs)
    tt6 = delivery_check(delivery, TT6_LIMIT_NS // MS, tt6_pair,
                         [pair for pair in pairs if pair.get("stream") == TT6_STREAM])
    if not schedule["complete"]:
        reason = "Нет подтверждения полного исполнения плана для проверки изменений TT6."
        tt6.update(status="unverified", reason=reason)
        for pair in tt6["pairs"]:
            pair.update(status="unverified", reason=reason, changes=None, on_time=None, late=None,
                        not_observed=None, unverified=None)
    else:
        steps = [step for group in timing["groups"] for step in group["steps"]]
        if (all(step.get("stream") for step in steps) and
                not any(step["status"] == "applied" and step["stream"] == TT6_STREAM for step in steps)):
            tt6 = dict(limit_ms=TT6_LIMIT_NS // MS, scope="run", status="not_applicable", pairs=[],
                       reason=f"В полностью исполненном плане нет изменений {TT6_STREAM}.")
    counters = delivery.get("tap_counters", {})
    receiver_drops = {}
    for name in sorted({pair["target_tap"] for pair in pairs if pair.get("target_tap")}):
        counter = counters.get(name, {})
        delta = counter.get("rx_dropped_delta")
        status = "unverified"
        if counter.get("status") == "available" and valid_counts(delta):
            status = "failed" if delta else "passed"
        receiver_drops[name] = dict(status=status, counter_status=counter.get("status", "unavailable"),
                                    rx_dropped_delta=delta)
    evidence = dict(timing=(timing or {}).get("status", "unavailable"),
                    delivery=delivery.get("status", "unavailable"), receiver_drops=receiver_drops,
                    receiver_drops_status=combined_status(receiver_drops.values(), bool(delivery.get("unmapped_devices"))))
    return dict(format=FORMAT, status=combined_status((schedule, tap, tt6)), evidence=evidence,
                schedule=schedule, tap=tap, tt6=tt6)
