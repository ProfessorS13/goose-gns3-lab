"""Import and browse completed GOOSE experiment runs."""
import argparse
from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from uuid import UUID
from zipfile import BadZipFile, ZipFile

from dataset_summary import ASDR_METHOD
from scenario_delivery import FORMAT as SCENARIO_DELIVERY_FORMAT, from_archive
from lab_metrics import VM_RESOURCES
from mandatory_checks import TAP_METHOD, TT6_METHOD, mandatory_checks


TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    experiment TEXT NOT NULL, run TEXT NOT NULL, label TEXT NOT NULL,
    fingerprint TEXT NOT NULL, report TEXT NOT NULL, started_ns INTEGER,
    PRIMARY KEY (experiment, run)
);
CREATE TABLE IF NOT EXISTS artifacts (
    experiment TEXT NOT NULL, run TEXT NOT NULL, slot INTEGER NOT NULL,
    kind TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL,
    PRIMARY KEY (experiment, run, slot),
    FOREIGN KEY (experiment, run) REFERENCES runs(experiment, run)
);
"""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def token(value):
    if not TOKEN.fullmatch(value):
        raise ValueError("Для опыта и прогона допустимы буквы ASCII, цифры, точки, дефисы и подчёркивания.")
    return value


def safe_name(name):
    if name in {".", ".."} or not TOKEN.fullmatch(name):
        raise ValueError("Недопустимое имя файла артефакта.")
    return name


class History:
    def __init__(self, state, project):
        self.path = state / str(UUID(project)) / "history"
        self.db = self.path / "runs.sqlite3"

    def connect(self):
        db = sqlite3.connect(self.db, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def import_run(self, experiment, run, label, report_path, configs, snapshots):
        experiment, run = token(experiment), token(run)
        if not label.strip() or len(label) > 160:
            raise ValueError("Название прогона должно содержать от 1 до 160 символов.")
        report_bytes = report_path.read_bytes()
        report = json.loads(report_bytes)
        if report["format"] != "goose-subscription-reconciliation/v1":
            raise ValueError("Ожидается завершённый отчёт сверки GOOSE v1.")
        taps = [pair["tap"] for pair in report["pairs"]]
        if not taps or len(taps) != len(set(taps)) or set(taps) != set(configs):
            raise ValueError("Нужен снимок конфигурации для каждого TAP подписчика.")
        files = [("report", report_path, sha256(report_bytes).hexdigest()),
                 ("pcapng", report_path.parent / "capture.pcapng", report["pcapng_sha256"])]
        for pair in report["pairs"]:
            files.append(("subscriber-config", configs[pair["tap"]], pair["config_sha256"]))
            for entry in pair["logs"]:
                files.append(("subscriber-log", report_path.parent / safe_name(entry["name"]), entry["sha256"]))
        files.extend((kind, path, None) for kind, path in sorted(snapshots.items()))
        # Copy and hash the same bytes; only verified objects become visible through the database.
        self.path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.path) as work:
            items = []
            for index, (kind, source, expected) in enumerate(files):
                name = safe_name(source.name)
                staged = Path(work) / str(index)
                shutil.copyfile(source, staged)
                with staged.open("rb") as f:
                    digest = file_digest(f, "sha256").hexdigest()
                if expected is not None and digest != expected:
                    raise ValueError(f"{name}: SHA-256 отличается от исходного отчёта.")
                items.append((kind, name, digest, staged.stat().st_size))
            fingerprint = sha256(canonical([label, items]).encode()).hexdigest()
            with closing(self.connect()) as db:
                db.executescript(SCHEMA)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    existing = db.execute("SELECT fingerprint FROM runs WHERE experiment=? AND run=?",
                                          (experiment, run)).fetchone()
                    if existing:
                        if existing["fingerprint"] != fingerprint:
                            raise ValueError(f"Конфликт данных для {experiment}/{run}.")
                        return "unchanged"
                    objects = self.path / "objects"
                    objects.mkdir(exist_ok=True)
                    for index, (_, _, digest, _) in enumerate(items):
                        target = objects / digest
                        if not target.exists():
                            (Path(work) / str(index)).replace(target)
                    begin = [pair["window"]["start_ns"] for pair in report["pairs"]
                             if pair["window"]["start_ns"] is not None]
                    db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)",
                               (experiment, run, label, fingerprint, canonical(report), min(begin, default=None)))
                    db.executemany("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
                                   ((experiment, run, i, *item) for i, item in enumerate(items)))
        return "imported"

    def list_runs(self):
        if not self.db.exists():
            return []
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT experiment,run,label,started_ns FROM runs ORDER BY started_ns DESC,experiment,run")]

    def details(self, experiment, run):
        if not self.db.exists():
            raise LookupError("Прогон не найден.")
        with closing(self.connect()) as db:
            row = db.execute("SELECT label,report FROM runs WHERE experiment=? AND run=?",
                             (token(experiment), token(run))).fetchone()
            if row is None:
                raise LookupError("Прогон не найден.")
            artifacts = [dict(row) for row in db.execute(
                "SELECT slot,kind,name,digest,size FROM artifacts WHERE experiment=? AND run=? ORDER BY slot",
                (experiment, run))]
        return {"label": row["label"], "report": json.loads(row["report"]), "artifacts": artifacts}

    def artifact(self, experiment, run, slot):
        if not self.db.exists():
            raise LookupError("Файл прогона не найден.")
        with closing(self.connect()) as db:
            row = db.execute("SELECT name,digest,size FROM artifacts WHERE experiment=? AND run=? AND slot=?",
                             (token(experiment), token(run), slot)).fetchone()
        if row is None:
            raise LookupError("Файл прогона не найден.")
        return self.path / "objects" / row["digest"], row["name"], row["size"]


class ScenarioHistory:
    """Read the archives generated by the browser runner without copying them."""

    def __init__(self, state, project):
        self.project = str(UUID(project))
        self.path = state / self.project / "scenario-runs"

    def run(self, identifier):
        run = UUID(identifier).hex
        try:
            status = json.loads((self.path / run / "status.json").read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise LookupError("Прогон не найден.") from error
        if (status["status"] not in {"completed", "failed", "cancelled"}
                or status["id"] != run or status["project"] != self.project):
            raise LookupError("Завершённый прогон не найден.")
        return status

    def list_runs(self):
        runs = []
        for path in self.path.glob("*/status.json"):
            try:
                status = self.run(path.parent.name)
                runs.append({key: status.get(key) for key in
                             ("id", "scenario", "status", "started_ns", "updated_ns", "archive", "mode",
                              "artifact_schema_version")})
            except (LookupError, ValueError, KeyError, OSError):
                continue
        return sorted(runs, key=lambda item: (item["updated_ns"] or 0, item["id"]), reverse=True)

    def engineering_run(self, identifier):
        from run_artifact import GENERAL_SCHEMA_VERSION, _evidence_refs, validate_run
        status = self.run(identifier)
        if not status.get("archive") or status.get("artifact_schema_version") != GENERAL_SCHEMA_VERSION:
            raise LookupError("У этого прогона нет сохранённого run.json версии 1.1.")
        with ZipFile(self.path / (status["id"] + ".zip")) as package:
            manifest = json.loads(package.read("manifest.json"))
            if (manifest.get("project"), manifest.get("id"), manifest.get("status")) != (
                    self.project, status["id"], status["status"]):
                raise ValueError("Архив относится к другому прогону.")
            records = [r for r in manifest["files"] if r["file"] == "run.json"]
            if len(records) != 1 or package.namelist().count("run.json") != 1:
                raise ValueError("Запись run.json отсутствует или дублируется в архиве.")
            raw = package.read("run.json")
            if len(raw) != records[0]["bytes"] or sha256(raw).hexdigest() != records[0]["sha256"]:
                raise ValueError("Контрольная сумма run.json не совпадает с манифестом.")
            result = validate_run(json.loads(raw))
            meta = result["metadata"]
            if (meta["schema_version"], meta["project_id"], UUID(meta["run_id"]).hex, meta["status"]) != (
                    GENERAL_SCHEMA_VERSION, self.project, status["id"], status["status"]):
                raise ValueError("run.json относится к другому прогону или статусу.")
            entries = {r["file"]:r for r in manifest["files"]}
            if len(entries) != len(manifest["files"]) or len(set(package.namelist())) != len(package.namelist()):
                raise ValueError("В архиве или манифесте есть повторяющиеся имена.")
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for ref in _evidence_refs(result):
                    name = safe_name(ref["path"])
                    entry = entries.get(name)
                    if not entry or name not in package.NameToInfo or entry["sha256"] != ref["sha256"]:
                        raise ValueError(f"{name}: нет подтверждённого источника в архиве.")
                    if package.getinfo(name).file_size != entry["bytes"]:
                        raise ValueError(f"{name}: размер источника не совпадает с манифестом.")
                    if not (root/name).exists():
                        with package.open(name) as source, (root/name).open("xb") as target:
                            shutil.copyfileobj(source, target)
                validate_run(result, root)
        return result

    def details(self, identifier):
        status = self.run(identifier)
        result = {"run": status}
        if status.get("mode") != "manual":
            result["mandatory_checks"] = mandatory_checks(None, None)
        if not status.get("archive"):
            if status.get("mandatory_checks"):
                result["mandatory_checks"] = status["mandatory_checks"]
            return result
        try:
            with ZipFile(self.path / (status["id"] + ".zip")) as package:
                manifest_raw = package.read("manifest.json")
                manifest = json.loads(manifest_raw)
                if (manifest["format"] != "goose-scenario-run/v1"
                        or any(manifest[key] != status[key] for key in ("project", "id", "status"))):
                    raise ValueError("Манифест относится к другому прогону.")
                entries = {safe_name(row["file"]): row for row in manifest["files"]}
                if len(entries) != len(manifest["files"]):
                    raise ValueError("В манифесте есть повторяющиеся файлы.")

                def read_text(name):
                    entry = entries.get(name)
                    if entry is None:
                        return None
                    if package.getinfo(name).file_size != entry["bytes"]:
                        raise ValueError(f"{name}: размер отличается от манифеста.")
                    raw = package.read(name)
                    if sha256(raw).hexdigest() != entry["sha256"]:
                        raise ValueError(f"{name}: SHA-256 отличается от манифеста.")
                    return raw.decode("utf-8")

                def parsed(name):
                    text = read_text(name)
                    return json.loads(text) if text is not None else None

                def lines(name):
                    text = read_text(name)
                    return [json.loads(line) for line in text.splitlines()] if text else []

                timing = parsed("timing.json")
                if status.get("mode") != "manual":
                    result["mandatory_checks"] = mandatory_checks(timing, None)
                plan = next((row for row in lines("plan.jsonl") if row["event"] == "plan_ready"), None)
                if timing and plan:
                    if timing["id"] != plan["id"]:
                        raise ValueError("Отчёт о расписании относится к другому плану.")
                    for group in timing["groups"]:
                        group["at_ms"] = (group["host_deadline_ns"] - plan["host_start_ns"]) // 1_000_000
                devices = parsed("devices.json") or {}
                clock_rows = []
                capture_diagnostics = False
                for line in (read_text("capture-clock.jsonl") or "").splitlines():
                    try:
                        row = json.loads(line)
                    except ValueError:
                        capture_diagnostics = True
                        continue
                    if isinstance(row, dict):
                        clock_rows.append(row)
                    else:
                        capture_diagnostics = True
                start = next((row for row in clock_rows if row.get("event") == "capture_started"), {})
                finish = next((row for row in reversed(clock_rows) if row.get("event") == "capture_finished"), None)
                capture = None
                if clock_rows or "capture.pcapng" in entries:
                    capture = {"taps": start.get("taps", []), "finished": bool(finish),
                               "start_ns": finish.get("start_ns") if finish else None,
                               "end_ns": finish.get("end_ns") if finish else None,
                               "captured": finish.get("captured", []) if finish else [],
                               "dropped": finish.get("dropped", []) if finish else [],
                               "clock_anomaly": any(row.get("clock_step") or row.get("capture_gap")
                                                    for row in clock_rows),
                               "diagnostics": capture_diagnostics}
                result.update(timing=timing, devices=devices, capture=capture, vm_resources=parsed(VM_RESOURCES),
                              script=read_text("scenario.goose"), files=manifest["files"])
                result.update(qos_before=parsed("qos-before.json"), qos_after=parsed("qos-after.json"),
                              traffic=parsed("traffic.json"),
                              traffic_result=next((row for row in lines("traffic.jsonl") if row["event"] == "finished"), None))
                try:
                    delivery = parsed("delivery.json")
                    derived = self.path / (status["id"] + ".delivery.json")
                    if delivery is None and derived.is_file():
                        delivery = json.loads(derived.read_bytes())
                        hashes = delivery["input_sha256"]
                        if (delivery["manifest_sha256"] != sha256(manifest_raw).hexdigest()
                                or any(entries[name]["sha256"] != digest for name, digest in hashes.items())):
                            raise ValueError("Сохранённый расчёт относится к другому архиву.")
                    if delivery is not None:
                        if (delivery["format"] not in {SCENARIO_DELIVERY_FORMAT, "goose-scenario-delivery/v1"}
                                or delivery["run"] != status["id"]
                                or ("pcapng_sha256" in delivery
                                    and delivery["pcapng_sha256"] != entries["capture.pcapng"]["sha256"])):
                            raise ValueError("Отчёт о доставке не соответствует архиву.")
                        result["delivery"] = delivery
                    if status.get("mode") != "manual":
                        if ("capture.pcapng" in entries
                                and (not delivery or not delivery.get("pcapng_sha256")
                                     or delivery.get("tap_method") != TAP_METHOD
                                     or (delivery.get("asdr") or {}).get("method") != ASDR_METHOD
                                     or ("tap-counters.json" in entries and "link_utilization" not in delivery)
                                     or ("traffic-phases.json" in entries and "traffic_phases" not in delivery)
                                     or any((pair.get("tap_delivery") or {}).get("quality_ok")
                                            and not {"delivery_observed_ratio", "rx_followup_min_ms"}
                                            <= pair["tap_delivery"].keys()
                                            for pair in delivery.get("pairs", ()))
                                     or (timing and delivery.get("tt6_method") != TT6_METHOD))):
                            delivery = from_archive(self.path / (status["id"] + ".zip"))
                            result["delivery"] = delivery
                        result["mandatory_checks"] = mandatory_checks(timing, delivery)
                except (BadZipFile, KeyError, OSError, TypeError, ValueError) as error:
                    result["delivery_error"] = str(error)
        except (BadZipFile, KeyError, OSError, TypeError, ValueError) as error:
            result["archive_error"] = f"Не удалось прочитать отчёт из архива. {error}"
        return result


def paths(values):
    result = {}
    for value in values:
        key, separator, path = value.partition("=")
        if not key or not separator or not path or key in result:
            raise ValueError("Ожидаются уникальные аргументы ИМЯ=ПУТЬ.")
        result[key] = Path(path)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("/var/lib/gns3-lab-panel"))
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--experiment", required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--subscriber-config", action="append", required=True, metavar="TAP=PATH")
    parser.add_argument("--snapshot", action="append", default=[], metavar="KIND=PATH")
    args = parser.parse_args()
    try:
        snapshots = paths(args.snapshot)
        if not snapshots.keys() <= {"topology", "ovs", "publisher-config"}:
            raise ValueError("Для снимка допустимы topology, ovs и publisher-config.")
        outcome = History(args.state, str(args.project)).import_run(
            args.experiment, args.run, args.label, args.report, paths(args.subscriber_config), snapshots)
        print(outcome)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
