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
