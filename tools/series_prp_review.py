"""Import PRP trial evidence into the standalone series analyzer."""

from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import shutil
from stat import S_IFLNK, S_IFMT
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from analyze_goose_capture import capture_metadata
from compact_run import CHUNK_BYTES, MAX_MEMBERS, NODE, UPLOAD_HEADER_BYTES, digest as file_sha256
from goose_prp_background_report import analyze as analyze_background
from goose_prp_delay_report import analyze as analyze_delay
from goose_prp_load_compare import COMPARISON_KEYS, MODES, compare_runs, measure_run, read_json
from goose_prp_tap_delivery import analyze as analyze_tap
from goose_redundancy_analysis import analyze as analyze_network
from goose_redundancy_timing import analyze_timing

MANIFEST = "redundancy-manifest.json"
CAPTURE = "capture.pcapng"
FILES = {MANIFEST, CAPTURE, "scenario.json", "devices.json", "capture-stats.json", "timed-plan.jsonl",
         "timing.json", "network.json", "checks.json", "tap-delivery.json", "delay-report.json",
         "background.json", "background-report.json", "traffic-counters.json", "clock-before.json",
         "clock-after.json", "run-ready.json", "transport-experiment.json", "topology-before.json",
         "topology-after.json", "trace/scheduler.json"}
REQUIRED = {MANIFEST, CAPTURE, "scenario.json", "devices.json"}
DERIVED = {"network.json", "checks.json", "tap-delivery.json", "background-report.json", "delay-report.json"}
NODE_FILE = re.compile(rf"{NODE}\.(?:config\.json|log)")
EVIDENCE_ERRORS = (ValueError, KeyError, TypeError, OSError, SubprocessError)
MANIFEST_BYTES = 1 << 20


def member_allowed(name):
    return name in FILES or NODE_FILE.fullmatch(name) is not None


def prp_manifests(package):
    """Accept individual evidence or a bundle of trials in ZIP directories."""
    for item in package.infolist():
        name = item.filename
        path = PurePosixPath(name)
        if path.name != MANIFEST:
            continue
        if (name != str(path) or path.is_absolute() or ".." in path.parts
                or "\\" in name or ":" in name or S_IFMT(item.external_attr >> 16) == S_IFLNK
                or not 0 < item.file_size <= MANIFEST_BYTES):
            raise ValueError("Недопустимый путь манифеста в ZIP.")
        yield path


def folder_members(package, manifest):
    prefix = str(manifest.parent)
    prefix = "" if prefix == "." else prefix + "/"
    files = {}
    for item in package.infolist():
        if item.filename.startswith(prefix):
            name = item.filename[len(prefix):]
            if member_allowed(name):
                if name in files or S_IFMT(item.external_attr >> 16) == S_IFLNK:
                    raise ValueError("В исходных данных PRP не допускаются повторные файлы или символические ссылки.")
                files[name] = item
    if not REQUIRED <= files.keys():
        raise ValueError("В прогоне PRP нужны манифест, capture.pcapng, scenario.json и devices.json.")
    return files


def receive_prp_folder(stream, destination, length):
    header = stream.readline(min(length, UPLOAD_HEADER_BYTES) + 1)
    if len(header) > UPLOAD_HEADER_BYTES or not header.endswith(b"\n"):
        raise ValueError("Некорректный заголовок передачи папки PRP.")
    inventory = json.loads(header)
    if not isinstance(inventory, list) or len(inventory) > MAX_MEMBERS:
        raise ValueError("Слишком много файлов в папке PRP.")
    sizes = {}
    for row in inventory:
        name, size = row["file"], row["bytes"]
        if not isinstance(name, str) or not member_allowed(name) or name in sizes or type(size) is not int or size < 0:
            raise ValueError("Некорректная запись передачи папки PRP.")
        sizes[name] = size
    if not REQUIRED <= sizes.keys() or sum(sizes.values()) != length - len(header):
        raise ValueError("В папке PRP нужны манифест, capture.pcapng, scenario.json и devices.json с подтверждёнными размерами.")
    if not 0 < sizes[MANIFEST] <= MANIFEST_BYTES:
        raise ValueError("Недопустимый размер манифеста PRP.")
    for name, remaining in sizes.items():
        path = destination / name
        path.parent.mkdir(exist_ok=True)
        with path.open("xb") as output:
            while remaining:
                data = stream.read(min(remaining, CHUNK_BYTES))
                if not data:
                    raise ValueError("Передача папки PRP прервалась.")
                output.write(data)
                remaining -= len(data)


def validate_manifest(manifest):
    if manifest.get("mode") != "prp" or manifest.get("version") != 1:
        raise ValueError("Ожидается манифест PRP версии 1.")
    if not isinstance(manifest.get("subscribers"), list) or not manifest["subscribers"] or any(
            not isinstance(node, str) or re.fullmatch(NODE, node) is None
            for node in (manifest.get("publisher"), *manifest["subscribers"])):
        raise ValueError("Идентификаторы узлов прогона PRP должны быть UUID из GNS3.")
    maps = [manifest.get(name, []) for name in ("points", "host_points", "background_points")]
    if manifest.get("capture", CAPTURE) != CAPTURE or any(
            not isinstance(points, list) or any(not isinstance(point, dict) or point.get("capture", CAPTURE) != CAPTURE
                                                for point in points) for points in maps):
        raise ValueError("Точки наблюдения PRP должны ссылаться на capture.pcapng из этой папки.")


def source_hashes(folder):
    paths = (folder / name for name in sorted(FILES - DERIVED))
    node_paths = (path for path in sorted(folder.iterdir()) if NODE_FILE.fullmatch(path.name))
    return {path.relative_to(folder).as_posix(): file_sha256(path)
            for path in (*paths, *node_paths) if path.is_file()}


def saved_report(path, digest, sources, validate=None):
    try:
        report = read_json(path)
        return (report.get("manifest_sha256") == digest and report.get("source_sha256") == sources
                and (validate is None or validate(report)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def verify_timing_sources(report, folder, manifest):
    evidence = report["evidence"]
    plan = evidence.get("plan", {})
    checks = [(folder / name, plan[key]) for name, key in
              (("scenario.json", "scenario_sha256"), ("timed-plan.jsonl", "journal_sha256")) if key in plan]
    logs = evidence["subscribers"] | {manifest["publisher"]: evidence.get("publisher_log", {})}
    checks.extend((folder / f"{node}.log", logs[node]["sha256"])
                  for node in (manifest["publisher"], *manifest["subscribers"])
                  if node in logs and "sha256" in logs[node])
    return all(file_sha256(path) == digest for path, digest in checks)


def ensure_reports(folder, manifest, digest, sources):
    path = folder / MANIFEST
    network_path = folder / "network.json"
    network_changed = not saved_report(network_path, digest, sources)
    network = None

    def save(target, report):
        report["source_sha256"] = sources
        target.write_text(json.dumps(report, ensure_ascii=True, allow_nan=False), encoding="utf-8")

    def ensure(name, calculate, *, dependency_changed=False, optional=False, applicable=True, validate=None):
        target = folder / (name + ".json")
        if applicable and not dependency_changed and saved_report(target, digest, sources, validate):
            return False
        target.unlink(missing_ok=True)
        if applicable:
            try:
                report = calculate()
            except EVIDENCE_ERRORS:
                if not optional:
                    raise
            else:
                save(target, report)
        return True

    if network_changed:
        network = analyze_network(path)
        save(network_path, network)

    checks_changed = ensure("checks", lambda: analyze_timing(folder, network or read_json(network_path)),
                            dependency_changed=network_changed,
                            validate=lambda report: verify_timing_sources(report, folder, manifest))
    ensure("tap-delivery", lambda: analyze_tap(folder, "tshark", network=network), dependency_changed=network_changed,
           optional=True, applicable=bool(manifest.get("host_points")))
    ensure("background-report", lambda: analyze_background(folder.resolve(), "tshark"),
           optional=True, applicable=bool(manifest.get("background_points") and (folder / "background.json").is_file()))
    ensure("delay-report", lambda: analyze_delay(folder, folder / "trace" / "scheduler.json", network=network), optional=True,
           dependency_changed=checks_changed,
           applicable=all((folder / f"clock-{edge}.json").is_file() for edge in ("before", "after")))


def inspect_trial(folder, name, sources=None):
    source = folder / MANIFEST
    manifest = read_json(source)
    validate_manifest(manifest)
    capture = folder / CAPTURE
    with capture.open("rb") as stream:
        if not capture_metadata(stream, capture.stat().st_size):
            raise ValueError("В PCAPNG нет интерфейсов захвата.")
    profile = manifest.get("background")
    if profile not in MODES:
        raise ValueError("Неизвестный режим фоновой нагрузки PRP.")
    condition = "history" if profile == "none" and not manifest.get("background_points") else profile
    sources = source_hashes(folder) if sources is None else sources
    identifier = sources[MANIFEST]
    declared_capture = manifest.get("capture_sha256")
    if declared_capture is not None and declared_capture != sources[CAPTURE]:
        raise ValueError("SHA-256 файла capture.pcapng отличается от манифеста PRP.")
    ensure_reports(folder, manifest, identifier, sources)
    run = measure_run(folder, condition)
    scenario = read_json(folder / "scenario.json").get("name") or "Сценарий PRP"
    start = min(window["start_ns"] for window in run["phase_windows"].values())
    end = manifest.get("measurement_end_ns", max(window["end_ns"] for window in run["phase_windows"].values()))
    run.update(identifier=identifier, name=(name or manifest.get("label") or "Прогон PRP")[:200], source_sha256=sources)
    return run, dict(identifier=identifier, name=run["name"], project=run["project"], scenario=scenario,
                     condition=condition, duration_ms=(end - start) / 1_000_000, transport=run["transport"],
                     capture_sha256=sources[CAPTURE], error=None)


def check_same_trial(trial, sources):
    if trial[0]["source_sha256"] != sources:
        raise ValueError("Совпадает манифест PRP, но различаются первичные файлы. Сверьте содержимое прогона.")
    return trial[1]


class PrpRuns:
    def __init__(self, folder):
        self.folder = folder
        self.trials = {}

    def info(self):
        return [metadata for _, metadata in self.trials.values()]

    def clear(self):
        self.trials.clear()

    def import_folder(self, folder, name, limit):
        """Register a staged upload where absent reports can be recalculated."""
        sources = source_hashes(folder)
        identifier = sources[MANIFEST]
        if identifier in self.trials:
            metadata = check_same_trial(self.trials[identifier], sources)
        else:
            if len(self.trials) >= limit:
                raise ValueError("В одной сессии можно открыть до 32 прогонов.")
            self.trials[identifier] = inspect_trial(folder, name, sources)
            metadata = self.trials[identifier][1]
        return {"kind": "prp", "runs": [metadata]}

    def import_zip(self, path, name, limit):
        imported, pending = {}, {}
        with ZipFile(path) as package:
            for manifest in prp_manifests(package):
                data = package.read(str(manifest))
                document = json.loads(data)
                if not isinstance(document, dict):
                    raise ValueError(f"{manifest}: ожидался JSON-объект.")
                if document.get("mode") != "prp":
                    continue
                identifier = sha256(data).hexdigest()
                previous = self.trials.get(identifier) or pending.get(identifier)
                if not previous and len(self.trials) + len(pending) >= limit:
                    raise ValueError("В одной сессии можно открыть до 32 прогонов.")
                with TemporaryDirectory(prefix="prp-", dir=self.folder) as temporary:
                    folder = Path(temporary)
                    for member, item in folder_members(package, manifest).items():
                        member_path = folder / member
                        member_path.parent.mkdir(exist_ok=True)
                        with package.open(item) as source, member_path.open("xb") as target:
                            shutil.copyfileobj(source, target, CHUNK_BYTES)
                    sources = source_hashes(folder)
                    if previous:
                        imported[identifier] = check_same_trial(previous, sources)
                    else:
                        label = manifest.parent.name or name
                        pending[identifier] = inspect_trial(folder, label, sources)
                        imported[identifier] = pending[identifier][1]
        if not imported:
            raise ValueError("В ZIP отсутствуют прогоны PRP.")
        self.trials.update(pending)
        return {"kind": "prp", "runs": list(imported.values())}

    def reports(self):
        groups = defaultdict(list)
        for run, metadata in self.trials.values():
            key = json.dumps([run[field] for field in COMPARISON_KEYS], sort_keys=True)
            groups[key].append((run, metadata))
        return {"comparisons": [{"key": sha256(key.encode()).hexdigest(), "scenario": group[0][1]["scenario"],
                                 "project": group[0][1]["project"],
                                 "report": compare_runs([run for run, _ in group])} for key, group in groups.items()]}
