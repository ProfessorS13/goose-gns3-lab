"""Build a versioned manual run from the evidence collected in its archive directory."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from uuid import UUID

from run_artifact import evidence, GENERAL_SCHEMA_VERSION, render_run, validate_run
from run_scenario import scenario_script
from lab_devices import write_json

LIMITS_MS = (3, 10, 20, 100)


def publish_replay(panel, folder, item, window):
    """Make the library index visible only after both replay formats have been validated."""
    ident = str(UUID(item["id"]))
    actions = []
    with (folder / "manual-actions.jsonl").open(encoding="utf-8") as journal:
        for line in journal:
            row = json.loads(line)
            if row["status"] == "applied":
                if row["kind"] != "dataset":
                    raise ValueError("Невозможно воспроизвести это изменение как действие DataSet.")
                actions.append({"at_ms": row["t_ms"], "node": row.get("node_id", row["node"]), "stream": row["stream"],
                                "values": {change["field"]: change["after"] for change in row["changes"]}})
    if not actions:
        return None
    document = {"version": 1, "name": "Ручная запись " + ident, "window": window, "actions": actions}
    script = scenario_script(document)
    checked = panel.save_scenario({"name": document["name"], "script": script, "revision": 0}, check=True)
    # Store normalized device names and the original millisecond timing as in the scenario editor.
    write_json(folder / "replay.json", checked["scenario"])
    (folder / "replay.goose").write_bytes(script.encode("utf-8"))
    record = dict(checked, id=ident, revision=1)
    with panel.scenario_lock:
        target = panel.scenario_dir / (ident + ".json")
        # The top-level *.json files are existing editor index records; raw interoperable
        # .goose and JSON go in their own directory so the index never parses them as records.
        sources = panel.scenario_dir / ident
        filenames = ("replay.goose", "replay.json")
        if target.exists() and json.loads(target.read_bytes()) != record:
            raise ValueError("UUID воспроизведения занят другим сценарием.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if sources.exists():
            if any((sources / f).read_bytes() != (folder / f).read_bytes() for f in filenames):
                raise ValueError("Исходный сценарий библиотеки отличается от записи.")
        else:
            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".replay-") as tmp:
                complete = Path(tmp) / ident
                complete.mkdir()
                for name in filenames:
                    (complete / name).write_bytes((folder / name).read_bytes())
                complete.rename(sources)
        if not target.exists():
            write_json(target, record)
    return ident


def summarize_actions(path, proof):
    count = applied = 0
    first = last = None
    with path.open(encoding="utf-8") as source:
        for line in source:
            if not line.endswith("\n"):
                raise ValueError("Incomplete final record in manual action journal")
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("Expected an object in manual action journal")
            at = row.get("reported_monotonic_ns")
            if type(at) is not int or at < 0 or (last is not None and at < last):
                raise ValueError("Invalid monotonic timestamp in manual action journal")
            if row.get("status") not in ("applied", "rejected", "no_change", "uncertain"):
                raise ValueError("Unknown manual action status")
            if first is None:
                first = at
            last = at
            count += 1
            applied += row["status"] == "applied"
    return dict(count=count, applied_count=applied, first_action_ns=str(first) if count else None,
                last_action_ns=str(last) if count else None, journal=proof)


def _read_pairs(folder, ident):
    path = folder / "delivery.json"
    transport = {"pairs": {}, "evidence": []}
    telemetry = {"pairs": {}, "period_ms": None, "evidence": None, "sources": []}
    for name in ("tap-counters.json", "vm-resources.json"):
        if (folder / name).is_file():
            telemetry["sources"].append(evidence(folder / name, folder))
    for name in ("capture.pcapng", "capture-clock.jsonl"):
        if (folder / name).is_file():
            transport["evidence"].append(evidence(folder / name, folder))
    if not path.is_file():
        return transport, telemetry
    delivery = json.loads(path.read_bytes())
    if str(UUID(delivery["run"])) != ident:
        raise ValueError("Delivery report belongs to a different run")
    proof = evidence(path, folder)
    transport["evidence"].insert(0, proof)
    telemetry["evidence"] = proof
    for row in delivery["pairs"]:
        key = row["id"]
        # scenario_delivery qualifies the id with @version for every configuration epoch.
        if key in transport["pairs"]:
            raise ValueError("Duplicate delivery pair and epoch: " + key)
        net = row.get("tap_delivery") or {}
        valid = net.get("quality_ok")
        observed = net.get("observed")
        late = net.get("receiver_after_deadline")
        latency = net.get("delay") or {}
        counts = net.get("delivered_by_ms") or {}
        transport["pairs"][key] = dict(
            publisher=row["publisher"], subscriber=row["subscriber"], stream=row["stream"], quality_ok=valid,
            eligible=net.get("eligible"), matched=observed+late if observed is not None and late is not None else None,
            lost=net.get("receiver_unseen"), latency_us={q:latency.get(q+"_us") for q in ("p50","p95","p99","max")},
            delivered_by_ms={str(i):counts.get(str(i)) for i in LIMITS_MS})
        app = row.get("application") or {}
        telemetry["pairs"][key] = dict(status=app.get("status", "unavailable"),
                                       **{k:app.get(k) for k in ("confirmed","unconfirmed","ambiguous")})
    return transport, telemetry


def _read_queues(folder):
    result = {"before": None, "after": None, "ports": {}}
    for side in ("before","after"):
        path = folder / ("qos-" + side + ".json")
        if not path.is_file():
            continue
        result[side] = evidence(path, folder)
        snapshot = json.loads(path.read_bytes())
        for name, status in snapshot.get("port_status", {}).items():
            row = result["ports"].setdefault(name, {"before_drops": {}, "after_drops": {}})
            row[side+"_drops"] = {str(q["id"]):q.get("drops") for q in status.get("queues", [])}
    return result


def write_manual_run(folder, item, *, measure_start_mono_ns, measure_end_mono_ns, settle_s, rx_tail_s,
                     cooldown_s, topology="generic", replay_file="replay.goose"):
    """Validate the evidence and publish run.json atomically, accepting identical retries."""
    folder = Path(folder)
    ident = str(UUID(item["id"]))
    start, end = measure_start_mono_ns, measure_end_mono_ns
    if type(start) is not int or type(end) is not int or start < 0 or end < start:
        raise ValueError("Invalid monotonic recording bounds")
    window = dict(settle_s=settle_s, measure_s=(end-start)/10**9, rx_tail_s=rx_tail_s, cooldown_s=cooldown_s,
                  measure_start_mono_ns=str(start), measure_end_mono_ns=str(end))
    if item.get("measure_start_realtime_ns") is not None:
        window["started_at_utc"] = datetime.fromtimestamp(item["measure_start_realtime_ns"]/10**9,
                                                          timezone.utc).isoformat().replace("+00:00","Z")
    journal = folder / "manual-actions.jsonl"
    actions = summarize_actions(journal, evidence(journal, folder))
    metadata = dict(schema_version=GENERAL_SCHEMA_VERSION, run_id=ident, project_id=str(UUID(item["project"])),
                    topology=topology, scenario="manual_recording", status=item["status"], window=window,
                    actions=actions, replay_scenario=None)
    if replay_file is not None:
        name = os.fspath(replay_file)
        if Path(name).name != name or "\\" in name or ":" in name or not name.endswith(".goose"):
            raise ValueError("Replay must be a .goose file in the recording directory")
        if actions["applied_count"] and (folder / name).is_file():
            metadata["replay_scenario"] = evidence(folder / name, folder)
    transport, telemetry = _read_pairs(folder, ident)
    document = render_run(metadata=metadata, background=None, fdb=None, final_ac5_readback=None,
                          queues=_read_queues(folder), goose_transport=transport, telemetry=telemetry)
    validate_run(document, folder)
    target = folder / "run.json"
    encoded = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)+"\n").encode()
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".run-", delete=False) as out:
        tmp = Path(out.name)
    try:
        tmp.write_bytes(encoded)
        try:
            # Both operations publish the complete file exclusively. POSIX rename
            # replaces existing files; Windows rename reports FileExistsError.
            if os.name == "nt":
                tmp.rename(target)
            else:
                os.link(tmp, target)
        except FileExistsError:
            if json.loads(target.read_bytes()) != document:
                raise ValueError("A different run.json already exists for this recording")
    finally:
        tmp.unlink(missing_ok=True)
    return document
