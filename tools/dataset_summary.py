"""Aggregate TAP outcomes for declared subscriptions within one run window and configuration epoch."""

from collections import Counter, defaultdict

from lab_delivery import stream_signature


OUTCOMES = ("eligible", "on_time", "late", "unseen")
COVERAGE = ("expected_pairs", "measured_pairs", "no_tx_pairs", "partial_pairs", "unverified_pairs")
ASDR_METHOD = "goose-asdr/v1"


def _aggregate(rows, coverage, inventory_complete):
    expected, measured, empty, partial, unverified = (coverage[key] for key in COVERAGE)
    if not inventory_complete or unverified or partial:
        status = "partial" if measured or empty else "unverified"
    elif measured:
        status = "available"
    elif empty:
        status = "no_tx"
    else:
        status = "unverified" if expected else "no_subscribers"
    counts = {key: sum(row[key] for row in rows if row[key] is not None) if measured or empty else None
              for key in OUTCOMES}
    edges = [row["excluded_at_edges"] for row in rows if row["excluded_at_edges"] is not None]
    n = counts["eligible"]
    return {**coverage, **counts, "status": status, "inventory_complete": inventory_complete,
            "excluded_at_edges": sum(edges) if edges else None,
            "on_time_ratio": counts["on_time"] / n if n else None,
            "observed_ratio": (counts["on_time"] + counts["late"]) / n if n else None,
            "unseen_ratio": counts["unseen"] / n if n else None}


def summarize_groups(groups, *, inventory_complete=True):
    """Sum delivery opportunities across publication rows. Multiple epochs count as pair-epochs."""
    groups = list(groups)
    if len({group["horizon_ms"] for group in groups}) > 1:
        raise ValueError("Нельзя объединять результаты с разными горизонтами доставки.")
    coverage = {key: sum(group[key] for group in groups) for key in COVERAGE}
    complete = inventory_complete and all(group["inventory_complete"] for group in groups)
    return _aggregate(groups, coverage, complete)


def _subscriber(name, pair, reason, horizon_ms):
    row = {"subscriber": name, "status": "unverified", "reason": reason,
           **dict.fromkeys(OUTCOMES), "excluded_at_edges": None}
    if reason:
        return row
    metric = pair.get("tap_fixed_horizon" if horizon_ms is not None else "tap_delivery") or {}
    if not metric or metric.get("horizon_ms") != horizon_ms:
        return {**row, "reason": pair.get("reason") or "Нет измерений для выбранного горизонта."}
    row["excluded_at_edges"] = metric.get("excluded_at_edges")
    if metric.get("quality_ok") is not True:
        return {**row, "reason": ", ".join(metric.get("quality_reasons") or []) or "Качество захвата не подтверждено."}
    counts = (metric.get("eligible"), metric.get("observed"), metric.get("receiver_after_deadline"),
              metric.get("receiver_unseen"))
    if any(type(n) is not int or n < 0 for n in counts) or counts[0] != sum(counts[1:]):
        return {**row, "reason": "Нет согласованных числителей и знаменателя."}
    partial = (metric.get("partial_coverage", pair.get("window", {}).get("partial_coverage", False))
               or metric.get("excluded_at_edges") or metric.get("ambiguous_source_frames") or metric.get("quality_notes"))
    if not counts[0] and (partial or metric.get("source_frames") != 0):
        return {**row, "reason": metric.get("reason") or "Полная когорта отправок не подтверждена."}
    status = ("partial" if partial else "available") if counts[0] else "no_tx"
    return {**row, **dict(zip(OUTCOMES, counts)), "status": status,
            "reason": "Измерена часть окна или отправок." if partial else None}


def publication_inventory(configs, pairs, unmapped_devices):
    publications, subscriptions = {}, defaultdict(lambda: defaultdict(list))
    measured = defaultdict(list)
    for pair in pairs:
        measured[pair["publisher"], pair["stream"], pair["subscriber"]].append(pair)
    for config in configs.values():
        device = config["device"]["device_id"]
        for pub in config["publications"]:
            key = device, pub["stream_id"]
            if key in publications:
                raise ValueError(f"Повторяется публикация {device}/{key[1]} в одной эпохе.")
            publications[key] = pub
        for sub in config["subscriptions"]:
            subscriptions[sub["publisher"], sub["stream_id"]][device].append(sub)

    unmapped = set(unmapped_devices)
    for publisher, stream in sorted(publications.keys() | subscriptions.keys()):
        key = publisher, stream
        pub = publications.get(key)
        members = {}
        for name, declarations in sorted(subscriptions[key].items()):
            matches = measured[publisher, stream, name]
            reason = None
            if pub is None:
                reason = "Отсутствует конфигурация публикации."
            elif len(declarations) != 1 or stream_signature(declarations[0]) != stream_signature(pub):
                reason = "Подписка неоднозначна или её параметры расходятся с публикацией."
            elif name in unmapped or publisher in unmapped:
                reason = "Отсутствует подтверждённая привязка устройства к TAP."
            elif len(matches) != 1:
                reason = "Требуется одна строка измерений пары в этой эпохе."
            members[name] = (matches[0] if len(matches) == 1 else {}, reason)
        yield key, pub, members


def _dataset_identity(group, fields):
    layout = tuple((field.get("name"), field.get("type")) for field in fields)
    ref, revision = group["dataset_ref"], group["conf_rev"]
    schema_known = bool(layout and all(name and kind for name, kind in layout))
    discriminator = None if schema_known and ref and revision is not None else group["stream"]
    return group["publisher"], ref, revision, layout, discriminator


def dataset_summary(configs, pairs, *, horizon_ms=None, unmapped_devices=(), inventory_complete=True):
    """One epoch; configs are device snapshots, pairs are archived scenario-delivery rows for that same epoch."""
    groups, by_dataset = [], defaultdict(list)
    complete = bool(configs) and inventory_complete
    for (publisher, stream), pub, members in publication_inventory(configs, pairs, unmapped_devices):
        goose = pub["goose"] if pub else {}
        rows = [_subscriber(name, pair, reason, horizon_ms) for name, (pair, reason) in members.items()]
        statuses = Counter(row["status"] for row in rows)
        coverage = dict(expected_pairs=len(rows), measured_pairs=statuses["available"] + statuses["partial"],
                        no_tx_pairs=statuses["no_tx"], partial_pairs=statuses["partial"],
                        unverified_pairs=statuses["unverified"])
        group = dict(publisher=publisher, stream=stream, dataset_ref=goose.get("dataset_ref"),
                     conf_rev=goose.get("conf_rev"), gocb_ref=goose.get("gocb_ref"),
                     horizon_ms=horizon_ms, subscribers=rows, **_aggregate(rows, coverage, complete))
        groups.append(group)
        by_dataset[_dataset_identity(group, (pub or {}).get("dataset") or [])].append(group)

    datasets = []
    for (publisher, ref, revision, layout, _), members in by_dataset.items():
        datasets.append(dict(publisher=publisher, dataset_ref=ref, conf_rev=revision,
                             fields=[{"name": name, "type": kind} for name, kind in layout],
                             publications=[{"stream": g["stream"], "gocb_ref": g["gocb_ref"]} for g in members],
                             horizon_ms=horizon_ms, **summarize_groups(members, inventory_complete=complete)))
    return {"groups": groups, "datasets": datasets, "totals": summarize_groups(groups, inventory_complete=complete)}


def _asdr_result(counts, complete, limit_ms, *, empty="no_tx", unavailable="unverified"):
    if counts is None:
        return {"status": unavailable, "limit_ms": limit_ms, "cohort_complete": complete,
                **dict.fromkeys(("eligible", "on_time", "failed", "unknown", "on_time_ratio", "lower_ratio", "upper_ratio"))}
    on_time, failed, unknown = counts
    eligible = sum(counts)
    if not eligible and complete:
        status = empty
    elif not on_time and not failed and (unknown or not complete):
        status = "unverified"
    elif unknown or not complete:
        status = "partial"
    else:
        status = "available"
    lower = on_time / eligible if eligible else None
    upper = (on_time + unknown) / eligible if eligible else None
    return {"status": status, "limit_ms": limit_ms, "cohort_complete": complete, "eligible": eligible,
            "on_time": on_time, "failed": failed, "unknown": unknown, "lower_ratio": lower, "upper_ratio": upper,
            "on_time_ratio": lower if complete and not unknown else None}


def _asdr_cohort(cohort, outcomes, limit_ms, *, inventory_complete, empty):
    if not outcomes:
        return _asdr_result(None, inventory_complete, limit_ms, unavailable="no_subscribers")
    if cohort is None:
        return _asdr_result(None, False, limit_ms)
    members, complete = cohort
    counts = Counter()
    for key, quantity in members.items():
        if quantity != 1:
            counts["unknown"] += quantity
            continue
        verdicts = {by_subscriber.get(key) for by_subscriber in outcomes}
        if False in verdicts:
            counts["failed"] += 1
        elif verdicts == {True} and inventory_complete:
            counts["on_time"] += 1
        else:
            counts["unknown"] += 1
    return _asdr_result(tuple(counts[key] for key in ("on_time", "failed", "unknown")),
                        complete and inventory_complete, limit_ms, empty=empty)


def asdr_publications(configs, pairs, frame_cohorts, state_cohorts, *, frame_limit_ms, state_limit_ms,
                      epoch=None, unmapped_devices=(), inventory_complete=True, state_applicable=True):
    """Classify each original TX frame or state once against the same set of expected subscribers."""
    groups = []
    for (publisher, stream), pub, members in publication_inventory(configs, pairs, unmapped_devices):
        goose = (pub or {}).get("goose", {})
        frame_outcomes, state_outcomes = [], []
        for pair, reason in members.values():
            frame_outcomes.append(pair.get("_asdr_frame", {}) if reason is None else {})
            state_outcomes.append(pair.get("_asdr_state", {}) if reason is None else {})
        frame = _asdr_cohort(frame_cohorts.get((publisher, stream)), frame_outcomes, frame_limit_ms,
                             inventory_complete=inventory_complete, empty="no_tx")
        state = _asdr_cohort(state_cohorts.get((publisher, stream)), state_outcomes, state_limit_ms,
                             inventory_complete=inventory_complete, empty="no_events")
        if members and not state_applicable:
            state = _asdr_result(None, inventory_complete, state_limit_ms, unavailable="not_applicable")
        fields = (pub or {}).get("dataset") or []
        groups.append(dict(publisher=publisher, stream=stream, dataset_ref=goose.get("dataset_ref"),
                           conf_rev=goose.get("conf_rev"), gocb_ref=goose.get("gocb_ref"), epoch=epoch,
                           fields=[{"name": field.get("name"), "type": field.get("type")} for field in fields],
                           expected_subscribers=list(members), frame=frame, state=state))
    return groups


def summarize_asdr(groups, *, frame_limit_ms, state_limit_ms, inventory_complete=True):
    """Pool publication/epoch cohorts without counting one frame once per subscriber."""
    def aggregate(members, kind, limit_ms, empty):
        active = [group[kind] for group in members if group[kind]["status"] not in {"no_subscribers", "not_applicable"}]
        measured = [score for score in active if score["eligible"] is not None]
        if not active:
            status = "no_subscribers"
            if not inventory_complete:
                status = "unverified"
            elif kind == "state" and any(group["expected_subscribers"] for group in members):
                status = "not_applicable"
            return _asdr_result(None, inventory_complete, limit_ms, unavailable=status)
        complete = inventory_complete and all(score["cohort_complete"] for score in active)
        counts = tuple(sum(score[key] for score in measured) for key in ("on_time", "failed", "unknown")) if measured else None
        return _asdr_result(counts, complete, limit_ms, empty=empty)

    def aggregate_both(members):
        return {"frame": aggregate(members, "frame", frame_limit_ms, "no_tx"),
                "state": aggregate(members, "state", state_limit_ms, "no_events")}

    by_dataset = defaultdict(list)
    for group in groups:
        by_dataset[(_dataset_identity(group, group["fields"]), group["epoch"])].append(group)
    datasets = []
    for ((publisher, ref, revision, _, _), epoch), members in by_dataset.items():
        datasets.append(dict(publisher=publisher, dataset_ref=ref, conf_rev=revision, epoch=epoch,
                             fields=members[0]["fields"], publications=[group["stream"] for group in members],
                             **aggregate_both(members)))
    return {"method": ASDR_METHOD, "publications": groups, "datasets": datasets, "totals": aggregate_both(groups)}
