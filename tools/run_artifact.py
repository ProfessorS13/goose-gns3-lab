"""Generate and validate one versioned, evidence-backed GOOSE measurement result."""
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import struct

from jsonschema import Draft202012Validator, FormatChecker

import live_contract as live

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schemas/run.schema.json"
SCHEMA_VERSION = "1.0.0"
GENERAL_SCHEMA_VERSION = "1.1.0"


def evidence(path, root=None):
    """Fingerprint the exact bytes archived with a window (including large PCAPs)."""
    path = Path(path)
    name = path.relative_to(root).as_posix() if root is not None else path.name
    with path.open("rb") as file:
        sha = hashlib.file_digest(file, "sha256").hexdigest()
    return {"path": name, "sha256": sha}


@lru_cache(maxsize=1)
def _validator():
    schema = json.loads(SCHEMA_PATH.read_bytes())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _evidence_refs(value):
    if isinstance(value, dict):
        if set(value) == {"path", "sha256"}:
            yield value
        else:
            for v in value.values():
                yield from _evidence_refs(v)
    elif isinstance(value, list):
        for v in value:
            yield from _evidence_refs(v)


def _require(condition, error):
    if not condition:
        raise ValueError(error)


def canary_observation(path, start_ns, end_ns, *, stderr_path=None, capture_drops=None):
    """Count complete GOOSE Ethernet frames and distinct source addresses in [start_ns, end_ns)."""
    from run_transport import PCAP_FORMATS
    sources = set()
    frames = records = 0
    with Path(path).open("rb") as file:
        header = file.read(24)
        _require(len(header) == 24 and header[:4] in PCAP_FORMATS, "canary: invalid PCAP header")
        endian, scale = PCAP_FORMATS[header[:4]]
        major, minor, _, _, snap, link = struct.unpack(endian + "HHiiII", header[4:])
        _require((major, minor, link) == (2, 4, 1) and snap > 0, "canary: expected Ethernet PCAP v2.4")
        while raw := file.read(16):
            _require(len(raw) == 16, "canary: truncated PCAP record header")
            sec, part, cap, wire = struct.unpack(endian + "IIII", raw)
            _require(14 <= cap == wire <= min(snap, 65535) and part * scale < 10**9,
                     "canary: truncated or invalid Ethernet record")
            frame = file.read(cap)
            _require(len(frame) == cap, "canary: truncated PCAP frame")
            records += 1
            kind = 12
            while frame[kind:kind+2] in (b"\x81\x00", b"\x88\xa8"):
                kind += 4
            _require(frame[kind:kind+2] == b"\x88\xb8", "canary: non-GOOSE Ethernet record")
            if start_ns <= sec * 10**9 + part * scale < end_ns:
                frames += 1
                sources.add(frame[6:12].hex(":"))
    if stderr_path is not None:
        transcript = Path(stderr_path).read_text(encoding="utf-8")
        for label, expected in (("captured", records), ("dropped by kernel", capture_drops)):
            found = re.findall(rf"^(\d+) packets? {label}\s*$", transcript, re.M)
            _require(len(found) == 1 and int(found[0]) == expected, f"canary: inconsistent tcpdump {label} count")
    return dict(canary_frames=frames, canary_source_macs=sorted(sources))


def _observation_complete(obs, window):
    start = int(window["measure_start_mono_ns"])
    duration = window["measure_s"]
    rows = obs["timeline"]
    bins = [(int(r["mono_ns"]) - start) // 10**9 for r in rows]
    return (bins == list(range(duration)) and obs["all_active"] is True
            and all(r["status"] == "active" and r["age_ms"] is not None and r["tal_ms"] is not None
                    and r["age_ms"] < r["tal_ms"] and r["stNum"] is not None and r["sqNum"] is not None for r in rows))


def _outcomes(metadata, background, queues, fdb, goose_transport, telemetry, final_ac5_readback):
    rules = []
    def rule(name, scope, value, operator, threshold, unit, proof, severity="fail"):
        if value is None:
            ok = False
        elif operator == "==":
            ok = value == threshold
        elif operator == "<=":
            ok = value <= threshold
        else:
            ok = value >= threshold
        rules.append({"id": name, "scope": scope, "status": "pass" if ok else severity, "value": value,
                      "operator": operator, "threshold": threshold, "unit": unit, "evidence": proof,
                      "reason": f"{name}: {value} {operator} {threshold} {unit}"})

    if metadata["schema_version"] == GENERAL_SCHEMA_VERSION:
        manual = metadata["scenario"] == "manual_recording"
        if manual:
            actions = metadata["actions"]
            rule("manual_actions_logged", "validity", actions["count"], ">=", 1, "actions", actions["journal"], "warn")
            rule("recording_completed", "validity", int(metadata["status"] == "completed"), "==", 1,
                 "boolean", actions["journal"])
            if actions.get("applied_count") or metadata["replay_scenario"] is not None:
                rule("replay_scenario", "validity", int(metadata["replay_scenario"] is not None), "==", 1,
                     "boolean", actions["journal"])
        elif background is not None:
            for side in ("offered", "delivered"):
                total = background[side]
                rule(side + "_observed", "validity", total["frames"] if total else None, ">=", 0, "frames",
                     next(iter(background["evidence"]), None))
        if not manual and "status" in metadata:
            rule("recording_completed", "validity", int(metadata["status"] == "completed"), "==", 1,
                 "boolean", next(iter(goose_transport["evidence"]), None))
        pairs = goose_transport["pairs"]
        proof = next(iter(goose_transport["evidence"]), None)
        measured = {name: p for name, p in pairs.items()
                    if p.get("quality_ok", p.get("coverage") == "complete") is True
                    and p.get("eligible", p.get("tx"))}
        rule("measured_pairs", "validity", len(measured), ">=", max(1, len(pairs)), "pairs", proof, "warn")
        for name, pair in measured.items():
            rule("lost/" + name, "performance", pair["lost"], "==", 0, "frames", proof)
        states = {r["status"] for r in rules}
        return {"overall": "fail" if "fail" in states else "warn" if "warn" in states else "pass", "rules": rules}

    gos = goose_transport
    pair_rows = list(gos["pairs"].values())
    proof = next(iter(gos["evidence"]), None)
    rule("clock", "validity", int(gos["clock"]["suitable_for_latency"]), "==", 1, "boolean", gos["clock"]["evidence"])
    rule("complete_pairs", "validity", sum(p["coverage"] == "complete" and bool(p["tx"]) for p in pair_rows),
         "==", len(pair_rows), "pairs", proof)
    if "canary_capture" in metadata:
        canary = metadata["canary_capture"]
        bounds = canary["bounds"]
        window = metadata["window"]
        covered = (int(bounds["start_mono_ns"]) <= int(window["measure_start_mono_ns"])
                   and int(bounds["end_mono_ns"]) >= int(window["measure_end_mono_ns"]))
        frames = metadata["canary_frames"]
        if all(p["tx"] == 0 for p in pair_rows):
            if not covered or bounds["capture_drops"]:
                diagnosis = "canary coverage incomplete or capture drops observed"
            elif not frames:
                diagnosis = "no GOOSE observed by the canary on the KC TAP"
            else:
                audit = metadata["mac_audit"]["kc-01"]
                selected = audit["live_mac"] or audit["registry_mac"]
                sources = metadata["canary_source_macs"]
                match = "seen" if selected in sources else "not seen"
                diagnosis = f"canary observed GOOSE; MAC filter {selected} {match} among source MACs {sources}"
            rules[-1]["reason"] += "; no measured TX: " + diagnosis
        confirmed = sum(row["mac_filter_source"] == "container_netns" and row["live_mac"] == row["registry_mac"]
                        for row in metadata["mac_audit"].values())
        rule("verified_live_macs", "validity", confirmed, "==", 5, "nodes", metadata["inventory"])
        rule("canary_coverage", "validity", int(covered), "==", 1, "boolean", canary["pcap"])
        rule("canary_capture_drops", "validity", bounds["capture_drops"], "==", 0, "frames", canary["stderr"])
        rule("canary_frames", "validity", frames, ">=", 1, "frames", canary["pcap"])
    capture_drops = [b["capture_drops"] for b in gos["capture_bounds"].values()]
    rule("capture_drops", "validity", None if None in capture_drops else sum(capture_drops), "==", 0, "frames", proof)
    for field in ("ambiguous", "censored", "rx_only", "lost", "duplicates"):
        values = [p[field] for p in pair_rows]
        value = sum(values) if None not in values else None
        rule("goose_" + field, "performance" if field in ("lost", "duplicates") else "validity",
             value, "==", 0, "frames", proof)
    tags = [v for p in pair_rows for v in p["unexpected_tag"].values()]
    rule("goose_unexpected_tag", "performance", None if None in tags else sum(tags), "==", 0, "observations", proof)
    percentiles = [p["latency_ms"]["p99"] for p in pair_rows]
    rule("worst_p99", "performance", max(percentiles) if None not in percentiles else None,
         "<=", 1, "ms", proof, "warn")
    rule("p99_sample_size", "validity", min(p["latency_ms"]["n"] for p in pair_rows),
         ">=", 100, "frames/pair", proof, "warn")
    on_time = [p["delivered_by_ms"]["3"] / p["tx"] for p in pair_rows if p["tx"] and p["delivered_by_ms"]["3"] is not None]
    rule("within_3ms_worst", "performance", min(on_time) if len(on_time) == len(pair_rows) else None,
         "==", 1, "fraction", proof, "warn")

    window = metadata["window"]
    observations = list(telemetry["pairs"].values())
    rule("telemetry_coverage", "validity", sum(_observation_complete(o, window) for o in observations),
         "==", len(pair_rows), "active_pairs", telemetry["evidence"])
    rule("confrev_mismatches", "validity", sum(o["confrev_mismatches"] for o in observations),
         "==", 0, "observations", telemetry["evidence"])
    bproof = next(iter(background["evidence"]), None)
    pacing = background["pacing"]
    rate = metadata["rate_l2_mbps"]
    indices = [v["index"] for v in pacing["seconds"] if v["offered_l2_mbps"] is not None and v["delivered_l2_mbps"] is not None]
    rule("full_pacing_seconds", "validity", int(indices == list(range(window["measure_s"]))),
         "==", 1, "boolean", bproof)
    if rate:
        average = pacing["mean_offered_l2_mbps"]
        delta = abs(average / rate - 1) * 100 if average is not None else None
        rule("mean_offered_error", "validity", delta, "<=", 5, "percent", bproof)
        seconds = [s["offered_l2_mbps"] for s in pacing["seconds"]]
        worst = (max(abs(v / rate - 1) * 100 for v in seconds)
                 if seconds and None not in seconds else None)
        rule("max_offered_error", "validity", worst, "<=", 5, "percent", bproof)
        rule("background_pcp0", "validity", pacing["pcp0_fraction"], "==", 1, "fraction", bproof)
        clean_path = fdb["expected_egress_verified"] is True and fdb["zero_flood"] is True
        rule("expected_unicast_path", "validity", int(clean_path), "==", 1, "boolean", fdb["after"])
    else:
        for side in ("offered","delivered"):
            total = background[side]
            rule("baseline_" + side, "validity", total["frames"] if total else None, "==", 0, "frames", bproof)
    for side, counts in pacing["seq64"].items():
        for key in ("gaps", "duplicates"):
            rule("seq64_" + side + "_" + key, "validity" if side == "offered" else "performance",
                 counts[key], "==", 0, "frames", bproof)

    witnessed = fdb["witnesses"]
    witnesses_ok = ({w["port_role"] for w in witnessed} == {"uso2","uso3"}
                    and all(w["complete"] is True and w["capture_drops"] == 0 for w in witnessed))
    rule("witness_coverage", "validity", int(witnesses_ok), "==", 1, "boolean", fdb["after"])
    flooded = [w["matching_bg_frames"] for w in witnessed]
    rule("unicast_flood", "performance", None if None in flooded else sum(flooded), "==", 0, "frames", fdb["after"])
    ports = queues["ports"]
    bands = [p["bands"] for p in ports.values()]
    if metadata["qos_profile"]["qos_enabled"]:
        for name in ("Q0", "Q1", "Q2", "Q3"):
            drops = [b[name]["drops"] for b in bands if b.get(name) is not None]
            value = sum(drops) if len(drops) == len(ports) else None
            severity = "warn" if rate > 85 and name != "Q0" else "fail"
            rule(name + "_drops", "performance", value, "==", 0, "frames", queues["after"], severity)
    else:
        roots = [p["root"]["drops"] for p in ports.values() if p["root"] is not None]
        rule("root_drops", "performance", sum(roots) if len(roots) == len(ports) else None, "==", 0, "frames", queues["after"])
    rule("AC5", "restoration", int(final_ac5_readback["status"] == "pass" and final_ac5_readback["summary"] is not None),
         "==", 1, "boolean", final_ac5_readback["summary"])
    states = {r["status"] for r in rules}
    return {"overall": "fail" if "fail" in states else "warn" if "warn" in states else "pass", "rules": rules}


def _validate_references(document, directory):
    refs = {}
    for ref in _evidence_refs(document):
        digest = refs.setdefault(ref["path"],ref["sha256"])
        _require(digest == ref["sha256"], "Conflicting SHA-256 for evidence: " + ref["path"])
    for ref, sha in refs.items():
        relative = Path(ref)
        _require(not relative.is_absolute() and ".." not in relative.parts and "\\" not in ref and ":" not in ref,
                 "Evidence path must be relative to the run")
        if directory is not None:
            base = Path(directory).resolve()
            path = (base / relative).resolve()
            _require(path.is_relative_to(base) and path.is_file() and evidence(path,base)["sha256"] == sha,
                     "Missing or changed evidence: " + ref)


def _validate_general(document, directory):
    m = document["metadata"]
    w = m["window"]
    lo, hi = int(w["measure_start_mono_ns"]), int(w["measure_end_mono_ns"])
    _require(hi >= lo and round(w["measure_s"] * 10**9) == hi - lo, "Monotonic measurement bounds disagree with duration")
    bg = document.get("background")
    if bg:
        for side in ("offered", "delivered"):
            total = bg[side]
            if total:
                _require(total["l1_bytes"] == total["l2_bytes"] + live.L1_OVERHEAD_BYTES * total["frames"],
                         side + ": inconsistent L1 bytes")
    _validate_references(document, directory)
    if m["scenario"] == "manual_recording":
        a = m["actions"]
        applied = a.get("applied_count")
        if a["count"]:
            _require(a["first_action_ns"] is not None and a["last_action_ns"] is not None
                     and lo <= int(a["first_action_ns"]) <= int(a["last_action_ns"]) <= hi,
                     "Manual actions outside the monotonic recording window")
        else:
            _require(a["first_action_ns"] is None and a["last_action_ns"] is None, "Empty action journal has timestamps")
        replay = m["replay_scenario"]
        if replay is not None:
            _require(replay["path"].endswith(".goose"), "Replay reference must point to a .goose scenario")
        if directory is not None:
            from manual_run_artifact import summarize_actions
            expected = summarize_actions(Path(directory) / a["journal"]["path"], a["journal"])
            _require(all(expected[key] == value for key, value in a.items()),
                     "Manual action metadata disagrees with journal")
            applied = expected["applied_count"]
            if replay is not None:
                from run_scenario import read_scenario, scenario_window, script_document
                source, name, _ = read_scenario(Path(directory) / replay["path"], allow_names=True)
                phases = scenario_window(script_document(name, source.decode("utf-8-sig")))
                _require(all(w[k] == value for k, value in phases.items()), "Replay phase durations differ from recording")
        if applied is not None:
            _require(applied <= a["count"], "Applied count exceeds journal count")
            if applied == 0:
                _require(replay is None, "No applied actions for replay")
            elif m["status"] == "completed":
                _require(replay is not None, "Completed manual recording missing replay")
    for name,p in document["goose_transport"]["pairs"].items():
        limits = [p["delivered_by_ms"][str(i)] for i in (3,10,20,100)]
        measured = [v for v in limits if v is not None]
        _require(measured == sorted(measured), name + ": nonmonotone delivery counts")
        if p["matched"] is not None:
            _require(all(v <= p["matched"] for v in measured), name + ": delivery exceeds matched count")
        if p.get("quality_ok") is True:
            _require(None not in (p["eligible"], p["matched"], p["lost"]) and p["eligible"] == p["matched"] + p["lost"],
                     name + ": inconsistent observed cohort")
            _require(bool(document["goose_transport"]["evidence"]), name + ": measured pair missing evidence")
            observed_latencies = [p["latency_us"][k] for k in ("p50", "p95", "p99", "max")
                                  if p["latency_us"][k] is not None]
            _require(observed_latencies == sorted(observed_latencies), name + ": nonmonotone latency quantiles")
        if p.get("coverage") == "complete":
            _require(p["tx"] == p["matched"] + p["lost"] + p["ambiguous"] + p["censored"]
                     and not any(p["kernel_capture_drops"].values()), name + ": inconsistent complete cohort")
    fields = {k:v for k,v in document.items() if k != "outcomes"}
    for key in ("background","fdb","final_ac5_readback"):
        fields.setdefault(key, None)
    _require(document["outcomes"] == _outcomes(**fields), "Recorded outcomes differ from measured fields")
    return document


def validate_run(document, directory=None):
    """Reject schema, scientific-accounting or optional evidence-integrity errors."""
    json.dumps(document, allow_nan=False)
    error = next(_validator().iter_errors(document), None)
    if error is not None:
        raise ValueError(f"{error.json_path}: {error.message}")
    m = document["metadata"]
    if m["schema_version"] == GENERAL_SCHEMA_VERSION:
        return _validate_general(document, directory)
    w = m["window"]
    if "mac_audit" in m:
        for node, row in m["mac_audit"].items():
            netns = row["mac_filter_source"] == "container_netns"
            _require(row["live_mac"] == (row["registry_mac"] if netns else None),
                     f"{node}: inconsistent live/registry MAC audit")
        sources = m["canary_source_macs"]
        _require(bool(sources) == bool(m["canary_frames"]) and len(sources) <= m["canary_frames"],
                 "canary MAC count disagrees with frame count")
    _require(int(w["measure_end_mono_ns"]) - int(w["measure_start_mono_ns"]) == w["measure_s"] * 10**9,
             "Monotonic measurement bounds disagree with duration")
    kbps = live.matrix_rate_kbps(m["port_percent"])
    live.validate_live(kbps, m["frame_bytes"], live.PCP, w["measure_s"])
    _require(math.isclose(m["rate_l1_mbps"] * 1000, live.rate_l1_kbps(kbps, m["frame_bytes"]))
             and m["rate_l2_mbps"] * 1000 == kbps, "Live contract rates disagree with metadata")
    bg = document["background"]
    for side in ("offered","delivered"):
        total = bg[side]
        if total is not None:
            _require(total["l1_bytes"] == total["l2_bytes"] + live.L1_OVERHEAD_BYTES * total["frames"],
                     f"{side}: L1 byte count disagrees with L2 byte count")
    gos = document["goose_transport"]
    _require(gos["clock_source"] == gos["clock"]["source"], "GOOSE clock evidence disagrees")
    _require(gos["rx_followup_ms"] == w["rx_tail_s"] * 1000, "GOOSE RX follow-up differs from window")
    for name,p in gos["pairs"].items():
        if p["coverage"] == "complete":
            _require(p["tx"] == p["matched"] + p["lost"] + p["ambiguous"] + p["censored"], name + ": inconsistent TX cohort")
            _require(not any(p["kernel_capture_drops"].values()), name + ": claimed complete coverage with capture drops")
    _validate_references(document, directory)
    if directory is not None and "canary_capture" in m:
        canary = m["canary_capture"]
        brackets = gos["clock"]["offset_brackets"]
        m0, u0 = (int(brackets[0][key]) for key in ("mono_ns", "realtime_ns"))
        m1, u1 = (int(brackets[-1][key]) for key in ("mono_ns", "realtime_ns"))
        _require(m1 > m0 and u1 > u0, "canary: non-increasing clock bracket")
        def epoch(key):
            return u0 + (int(w[key]) - m0) * (u1 - u0) // (m1 - m0)
        observed = canary_observation(Path(directory) / canary["pcap"]["path"],
                                      epoch("measure_start_mono_ns"), epoch("measure_end_mono_ns"),
                                      stderr_path=Path(directory) / canary["stderr"]["path"],
                                      capture_drops=canary["bounds"]["capture_drops"])
        _require(all(m[key] == value for key, value in observed.items()), "canary: metadata differs from PCAP")
    fields = {k:v for k,v in document.items() if k != "outcomes"}
    _require(document["outcomes"] == _outcomes(**fields), "Recorded outcomes differ from measured fields")
    return document


def render_run(*, metadata, background, queues, fdb, goose_transport, telemetry, final_ac5_readback):
    blocks = dict(metadata=metadata, background=background, queues=queues, fdb=fdb,
                  goose_transport=goose_transport, telemetry=telemetry, final_ac5_readback=final_ac5_readback)
    return validate_run(dict(**blocks, outcomes=_outcomes(**blocks)))
