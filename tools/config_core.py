import copy
import hashlib
import json
import math
from pathlib import Path
from jsonschema import Draft202012Validator
ROOT = Path(__file__).resolve().parents[1]
COMMIT = (ROOT / "deps/libiec61850.commit").read_text(encoding="ascii").strip()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def _constant(value):
    raise ValueError("non-finite JSON number: " + value)


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite number")
    if isinstance(value, dict):
        for item in value.values(): _finite(item)
    if isinstance(value, list):
        for item in value: _finite(item)


def load_json(path):
    data = Path(path).read_bytes()
    if len(data) > 1048576:
        raise ValueError("JSON document exceeds 1 MiB")
    result = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_pairs, parse_constant=_constant)
    _finite(result)
    return result


def canonical_bytes(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def project_hash(project):
    return hashlib.sha256(canonical_bytes(project)).hexdigest()


def encoded(document):
    return (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


VALUE_BYTES = {"BOOLEAN": 1, "INT32": 5, "FLOAT32": 5, "QUALITY": 3, "UTC_TIME": 8}


def tlv_size(content_bytes):
    length_bytes = 1
    if content_bytes >= 128:
        length_bytes += (content_bytes.bit_length() + 7) // 8
    return 1 + length_bytes + content_bytes


def max_frame_bytes(stream):
    """Conservative BER bound for the supported fields, excluding Ethernet FCS."""
    goose = stream["goose"]
    references = sum(tlv_size(len(goose[key].encode("ascii"))) for key in
                     ("gocb_ref", "dataset_ref", "go_id"))
    # TAL, stNum, sqNum, confRev and entry count can require a leading zero.
    fixed_fields = 5 * tlv_size(5) + tlv_size(8) + 2 * tlv_size(1)
    values = sum(tlv_size(VALUE_BYTES[field["type"]]) for field in stream["dataset"])
    ethernet_header = 18 if goose["vlan"]["enabled"] else 14
    return ethernet_header + 8 + tlv_size(references + fixed_fields + tlv_size(values))


def _stream_errors(streams):
    errors = []
    ids, addresses, refs = set(), set(), set()
    for s in streams:
        sid = s["stream_id"]
        g = s["goose"]
        if sid in ids: errors.append("duplicate stream_id: " + sid)
        ids.add(sid)
        address = (g["destination_mac"].lower(), g["appid"])
        if address in addresses: errors.append("duplicate MAC/APPID: " + sid)
        addresses.add(address)
        if g["gocb_ref"] in refs: errors.append("duplicate goCbRef: " + sid)
        refs.add(g["gocb_ref"])
        t = g["timing"]
        if t["tal_ms"] <= max([t["steady_interval_ms"]] + t["retransmission_intervals_ms"]):
            errors.append("TAL must exceed every interval: " + sid)
        if t["profile_kind"] == "nps":
            intervals = [*t["retransmission_intervals_ms"], t["steady_interval_ms"]]
            if any(a > b for a, b in zip(intervals, intervals[1:])):
                errors.append("NPS retransmission intervals must be nondecreasing: " + sid)
        if any(f["type"] == "QUALITY" and type(f["initial"]) is not int for f in s["dataset"]):
            errors.append("QUALITY requires a 13-bit integer: " + sid)
        if max_frame_bytes(s) > 1500 + (18 if g["vlan"]["enabled"] else 14):
            errors.append("Maximum GOOSE Ethernet payload exceeds MTU 1500: " + sid)
        names = [x["name"] for x in s["dataset"]]
        if len(names) != len(set(names)): errors.append("duplicate signal name: " + sid)
    return errors


def validate(document, *, allow_empty_device=False):
    try:
        _finite(document)
        if not isinstance(document, dict): return ["expected root object"]
        is_device = "device_config_version" in document
        name = "device.schema.json" if is_device else "project.schema.json"
        schema = json.loads((ROOT / "schemas" / name).read_text(encoding="utf-8"))
        errors = ["/" + "/".join(map(str, e.absolute_path)) + ": " + e.message
                  for e in Draft202012Validator(schema).iter_errors(document)]
        if errors: return errors
        if is_device:
            pubs, subs = document["publications"], document["subscriptions"]
            errors += _stream_errors(pubs + subs)
            did = document["device"]["device_id"]
            if not pubs and not subs and not allow_empty_device: errors.append("device has no streams")
            for s in pubs:
                if s["publisher"] != did: errors.append("publication publisher mismatch")
            for s in subs:
                if s["publisher"] == did: errors.append("self-subscription is outside this profile")
            if len(encoded(document)) > 1048576: errors.append("device config exceeds 1 MiB")
            return errors
        streams, devices = document["streams"], document["devices"]
        errors += _stream_errors(streams)
        smap = {s["stream_id"]: s for s in streams}
        dmap = {d["device_id"]: d for d in devices}
        if len(dmap) != len(devices): errors.append("duplicate device_id")
        for d in devices:
            did = d["device_id"]
            if not d["publications"] and not d["subscriptions"]: errors.append("device has no streams: " + did)
            for sid in d["publications"]:
                if sid not in smap or smap[sid]["publisher"] != did:
                    errors.append("invalid publication reference: " + did + "/" + sid)
            for sid in d["subscriptions"]:
                if sid not in smap or smap[sid]["publisher"] == did:
                    errors.append("invalid subscription reference: " + did + "/" + sid)
        for s in streams:
            publisher = dmap.get(s["publisher"])
            if publisher is None or s["stream_id"] not in publisher["publications"]:
                errors.append("stream not assigned to its publisher: " + s["stream_id"])
        if not errors:
            for d in devices:
                errors += validate(device_document(document, d))
        return errors
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return [str(exc)]


def device_document(project, device):
    smap = {s["stream_id"]: s for s in project["streams"]}
    return {
        "device_config_version": "0.2", "project_id": project["project_id"],
        "source_project_sha256": project_hash(project), "libiec61850_commit": project["libiec61850_commit"],
        "experiment": copy.deepcopy(project["experiment"]),
        "device": {key: device[key] for key in ("device_id", "role", "interface")},
        "publications": [copy.deepcopy(smap[sid]) for sid in device["publications"]],
        "subscriptions": [copy.deepcopy(smap[sid]) for sid in device["subscriptions"]]
    }


def expected_files(project):
    errors = validate(project)
    if errors: raise ValueError("; ".join(errors))
    files = {d["device_id"] + ".json": encoded(device_document(project, d)) for d in project["devices"]}
    manifest = {
        "manifest_version": "1.0", "source_project_sha256": project_hash(project),
        "experiment_id": project["experiment"]["experiment_id"], "libiec61850_commit": COMMIT,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())}
    }
    files["manifest.json"] = encoded(manifest)
    return files
