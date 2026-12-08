"""Export and restore a compact GOOSE Lab run without changing its evidence."""

import argparse
import csv
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from lab_devices import DEVICE_NAME, write_json


FORMAT = "goose-compact-run/v1"
LEGACY = "goose-scenario-run/v1"
MAX_BYTES = 2 * 1024**3
MAX_MEMBERS = 1500
CHUNK_BYTES = 1 << 20
UPLOAD_HEADER_BYTES = 256 << 10
MANIFEST = "run.json"
CAPTURE = "capture.pcapng"
SCENARIOS = {"scenario.goose", "scenario.json"}
SOURCE_SCENARIOS = SCENARIOS | {"scenario-source.json"}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
NODE = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
LOG = re.compile(rf"({NODE})(?:\.dev-[1-9][0-9]*-[0-9]+)?\.log")
CSV_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,80}\.csv")
WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])")
EVENT_FIELDS = {
    "event_type": "event", "device_id": "device", "runtime_id": "run", "experiment_id": "experiment",
    "mono_ms": "mono_ms", "mono_ns": "mono_ns", "clock_id": "clock_id",
    "stream_id": "stream", "epoch": "epoch", "st_num": "stNum", "sq_num": "sqNum",
    "revision": "revision", "status": "status", "plan_id": "id", "step_id": "step",
    "deadline_ns": "deadline_ns", "loop_wake_ns": "loop_wake_ns", "decision_ns": "decision_ns",
    "apply_before_ns": "apply_before_ns", "apply_after_ns": "apply_after_ns",
    "send_before_ns": "send_before_ns", "send_after_ns": "send_after_ns", "rc": "rc",
    "socket_read_ns": "socket_read_ns", "callback_ns": "callback_ns",
    "accept_before_ns": "accept_before_ns", "accept_after_ns": "accept_after_ns",
}
CSV_FIELDS = ["source_file", "source_line", "event_seq", *EVENT_FIELDS, "raw_record"]


def load_text(stream):
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Текстовая часть прогона превышает допустимый размер.")
    return data.decode("utf-8")


def member_name(name, *, compact=False):
    if not isinstance(name, str):
        return False
    if compact:
        return name in {MANIFEST, CAPTURE} | SCENARIOS or bool(CSV_NAME.fullmatch(name))
    return bool(NAME.fullmatch(name))


def normal_file(root, name):
    path = root / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{name}: требуется обычный файл прогона.")
    return path


def inventory(records, *, compact=False):
    if not isinstance(records, list) or len(records) > MAX_MEMBERS:
        raise ValueError("Недопустимый список файлов прогона.")
    files = {}
    for row in records:
        name = row["file"]
        if (not member_name(name, compact=compact) or name in files
                or type(row["bytes"]) is not int or row["bytes"] < 0
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
            raise ValueError(f"{name}: некорректная запись списка файлов прогона.")
        files[name] = row
    if sum(row["bytes"] for row in files.values()) > MAX_BYTES:
        raise ValueError("Размер прогона превышает допустимые 2 ГБ.")
    return files


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def entry(path):
    return {"file": path.name, "bytes": path.stat().st_size, "sha256": digest(path)}


def check_bytes(data, expected):
    if len(data) != expected["bytes"] or sha256(data).hexdigest() != expected["sha256"]:
        raise ValueError(f"{expected['file']}: содержимое отличается от исходного манифеста.")


def check_file(path, expected):
    if path.stat().st_size != expected["bytes"] or digest(path) != expected["sha256"]:
        raise ValueError(f"{expected['file']}: размер или SHA-256 отличается от манифеста.")


@contextmanager
def original_source(source):
    source = Path(source)
    with ExitStack() as stack:
        if source.is_dir():
            def open_member(name):
                return normal_file(source, name).open("rb")
        else:
            archive = stack.enter_context(ZipFile(source))
            if len(archive.namelist()) != len(set(archive.namelist())):
                raise ValueError("ZIP содержит повторяющиеся имена файлов.")
            open_member = archive.open
        with open_member("manifest.json") as stream:
            raw = load_text(stream)
        manifest = json.loads(raw.encode("utf-8"))
        if (manifest.get("format") != LEGACY
                or not re.fullmatch(r"[0-9a-f]{32}", manifest.get("id", ""))):
            raise ValueError("Нужен исходный прогон GOOSE Lab формата v1.")
        yield manifest, raw, inventory(manifest["files"]), open_member


def write_csv(path, logs):
    counts = {}
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for name, text in logs:
            # split at LF only so carriage returns and a missing terminal LF are preserved.
            pieces = text.split("\n")
            for i, piece in enumerate(pieces):
                if i == len(pieces) - 1 and not piece:
                    break
                raw = piece + ("\n" if i + 1 < len(pieces) else "")
                head, _, detail = piece.partition(" detail=")
                fields = dict(token.split("=", 1) for token in head.split() if "=" in token)
                extra = dict(token.split("=", 1) for token in detail.split() if "=" in token)
                typed = {}
                for key, source in EVENT_FIELDS.items():
                    value = fields.get(source, extra.get(source, ""))
                    if value == "NA":
                        value = ""
                    elif value.startswith(("=", "+", "-", "@")) and not re.fullmatch(r"-?[0-9]+", value):
                        value = "'" + value
                    typed[key] = value
                device_generation = fields.get("run")
                event_seq = ""
                if head.startswith("event=") and device_generation:
                    counts[device_generation] = counts.get(device_generation, 0) + 1
                    event_seq = counts[device_generation]
                writer.writerow(dict(source_file=name, source_line=i + 1, event_seq=event_seq,
                                     raw_record=json.dumps(raw, ensure_ascii=False), **typed))


def export_compact(source, destination):
    """Write a sibling temporary folder and rename it only after verification."""
    destination = Path(destination).absolute()
    if destination.exists():
        raise FileExistsError("Выходная папка уже существует.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with original_source(source) as (manifest, raw_manifest, files, open_member), \
            TemporaryDirectory(prefix=".goose-compact-", dir=destination.parent) as staging:
        if CAPTURE not in files:
            raise ValueError("В исходном прогоне нет capture.pcapng.")
        root = Path(staging) / "run"
        root.mkdir()
        scenario_source = manifest.get("scenario_source")
        original_scenario = scenario_source in SOURCE_SCENARIOS and scenario_source in files
        if not original_scenario:
            scenario_source = next((name for name in ("scenario.goose", "scenario.json") if name in files), None)
        scenario = "scenario.json" if scenario_source == "scenario-source.json" else scenario_source
        inline, logs, external = {}, {}, []
        for name, expected in files.items():
            with open_member(name) as stream:
                if name in {CAPTURE, scenario_source}:
                    target = root / (scenario if name == scenario_source else name)
                    with target.open("wb") as out:
                        shutil.copyfileobj(stream, out, CHUNK_BYTES)
                    check_file(target, expected)
                    external.append(dict(expected, file=target.name))
                else:
                    text = load_text(stream)
                    check_bytes(text.encode("utf-8"), expected)
                    if match := LOG.fullmatch(name):
                        logs.setdefault(match[1], []).append((name, text))
                    else:
                        inline[name] = text
        devices = json.loads(inline.get("devices.json", "{}"))
        descriptors, used = {}, set()
        for node in sorted(set(devices) | set(logs)):
            if not re.fullmatch(NODE, node):
                raise ValueError(f"{node}: недопустимый идентификатор узла.")
            config = json.loads(inline.get(f"{node}.config.json", "{}"))
            name = config.get("device", {}).get("device_id") or devices.get(node, {}).get("name")
            if isinstance(name, str) and DEVICE_NAME.fullmatch(name) and not WINDOWS_DEVICE.fullmatch(name) and name not in used:
                stem = name
            else:
                stem = node
            if stem in used:
                raise ValueError(f"{node}: имя CSV уже занято.")
            used.add(stem)
            target = root / f"{stem}.csv"
            device_logs = logs.get(node, [])
            write_csv(target, device_logs)
            external.append(entry(target))
            descriptors[node] = {"device_id": name, "file": target.name, "logs": [file for file, _ in device_logs]}
        result = {"format": FORMAT, "id": manifest["id"], "project": manifest["project"],
                  "mode": manifest.get("mode"), "status": manifest.get("status"),
                  "started_ns": str(manifest["started_ns"]) if manifest.get("started_ns") is not None else None,
                  "capture": CAPTURE, "scenario": scenario, "scenario_source": scenario_source,
                  "scenario_source_confirmed": original_scenario,
                  "devices": descriptors, "files": external, "evidence": inline,
                  "source_manifest": raw_manifest, "source_manifest_sha256": sha256(raw_manifest.encode("utf-8")).hexdigest()}
        write_json(root / MANIFEST, result)
        if destination.exists():
            raise FileExistsError("Выходная папка уже существует.")
        os.rename(root, destination)
        return destination


def restore_logs(root, destination, descriptors, files, entries):
    seen = set()
    for node, item in descriptors.items():
        csv_name = item["file"]
        if not re.fullmatch(NODE, node) or not CSV_NAME.fullmatch(csv_name) or csv_name in seen or csv_name not in files:
            raise ValueError("Некорректное соответствие устройства и CSV.")
        seen.add(csv_name)
        names = item["logs"]
        if (not isinstance(names, list) or len(names) != len(set(names))
                or any(not (match := LOG.fullmatch(name)) or match[1] != node or name not in entries for name in names)):
            raise ValueError(f"{csv_name}: недопустимый список журналов устройства.")
        check_file(normal_file(root, csv_name), files[csv_name])
        counts = dict.fromkeys(names, 0)
        with ExitStack() as stack:
            outputs = {name: stack.enter_context((destination / name).open("wb")) for name in names}
            stream = stack.enter_context((root / csv_name).open(encoding="utf-8", newline=""))
            reader = csv.DictReader(stream)
            if reader.fieldnames != CSV_FIELDS:
                raise ValueError(f"{csv_name}: не совпадают колонки событий.")
            for row in reader:
                name = row["source_file"]
                if name not in outputs or row["source_line"] != str(counts[name] + 1):
                    raise ValueError(f"{csv_name}: нарушен порядок исходных строк журнала.")
                raw = json.loads(row["raw_record"])
                if not isinstance(raw, str):
                    raise ValueError(f"{csv_name}: неверное исходное событие.")
                outputs[name].write(raw.encode("utf-8"))
                counts[name] += 1
        for name in names:
            check_file(destination / name, entries[name])
    return seen


def read_compact_into(root, destination, wanted):
    """Verify a compact folder and extract evidence into an analysis-only workspace."""
    root = Path(root)
    with normal_file(root, MANIFEST).open("rb") as stream:
        run = json.loads(load_text(stream))
    if run["format"] != FORMAT:
        raise ValueError("Неподдерживаемый формат папки прогона.")
    raw = run["source_manifest"]
    original_hash = sha256(raw.encode("utf-8")).hexdigest()
    manifest = json.loads(raw.encode("utf-8"))
    if (original_hash != run["source_manifest_sha256"] or manifest.get("format") != LEGACY
            or run["id"] != manifest["id"] or not re.fullmatch(r"[0-9a-f]{32}", run["id"])
            or run["project"] != manifest["project"]):
        raise ValueError("Исходный манифест прогона не совпадает с run.json.")
    entries = inventory(manifest["files"])
    external = inventory(run["files"], compact=True)
    if run["capture"] != CAPTURE or CAPTURE not in external:
        raise ValueError("В папке прогона нет исходного capture.pcapng.")
    scenario = run["scenario"]
    scenario_source = run["scenario_source"]
    if ((scenario is None) != (scenario_source is None)
            or scenario is not None and (scenario not in SCENARIOS or
                scenario_source not in {scenario, "scenario-source.json"} or
                scenario_source == "scenario-source.json" and scenario != "scenario.json")):
        raise ValueError("Недопустимое имя файла сценария.")
    outside = {CAPTURE: CAPTURE}
    if scenario is not None:
        outside[scenario] = scenario_source
    expected_outside = set(outside.values())
    for external_name, name in outside.items():
        path = normal_file(root, external_name)
        if external[external_name] != dict(entries[name], file=external_name):
            raise ValueError(f"{external_name}: описание не совпадает с исходным манифестом.")
        if wanted(name):
            target = destination / name
            shutil.copyfile(path, target)
            path = target
        check_file(path, entries[name])
    emitted = set()
    for name, text in run["evidence"].items():
        if name not in entries or name in expected_outside or LOG.fullmatch(name):
            raise ValueError(f"{name}: неожиданная встроенная часть прогона.")
        data = text.encode("utf-8")
        check_bytes(data, entries[name])
        if wanted(name):
            (destination / name).write_bytes(data)
        emitted.add(name)
    try:
        device_files = restore_logs(root, destination, run["devices"], external, entries)
    except csv.Error as error:
        raise ValueError(f"Некорректный CSV устройства. {error}") from error
    restored_logs = {name for item in run["devices"].values() for name in item["logs"]}
    if set(external) != set(outside) | device_files or set(entries) != expected_outside | emitted | restored_logs:
        raise ValueError("Папка прогона содержит неполный список исходных данных.")
    return manifest, {name: row["sha256"] for name, row in entries.items() if wanted(name)}, original_hash


def receive_compact(stream, destination, length):
    """Read a bounded JSON inventory followed by each root file's exact bytes."""
    header = stream.readline(min(length, UPLOAD_HEADER_BYTES) + 1)
    if len(header) > UPLOAD_HEADER_BYTES or not header.endswith(b"\n"):
        raise ValueError("Некорректный заголовок передачи папки прогона.")
    files = json.loads(header)
    if not isinstance(files, list) or len(files) > MAX_MEMBERS:
        raise ValueError("Слишком много файлов в папке прогона.")
    sizes = {}
    for row in files:
        name, size = row["file"], row["bytes"]
        if not member_name(name, compact=True) or name in sizes or type(size) is not int or size < 0:
            raise ValueError(f"{name}: некорректная запись передачи папки.")
        sizes[name] = size
    if not {MANIFEST, CAPTURE} <= sizes.keys() or sum(sizes.values()) != length - len(header):
        raise ValueError("Папка должна содержать run.json и capture.pcapng с подтверждёнными размерами.")
    for name, remaining in sizes.items():
        with (destination / name).open("xb") as out:
            while remaining:
                chunk = stream.read(min(remaining, CHUNK_BYTES))
                if not chunk:
                    raise ValueError("Передача папки прервалась.")
                out.write(chunk)
                remaining -= len(chunk)


def main():
    parser = argparse.ArgumentParser(description="Подготовить компактную папку из исходного прогона GOOSE Lab.")
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(export_compact(args.archive, args.output))
    except (OSError, KeyError, TypeError, ValueError, BadZipFile) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
