"""Launch a local archive analyzer for GOOSE trials and frequency sweeps."""

import argparse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import shutil
from subprocess import SubprocessError
from tempfile import TemporaryDirectory, mkdtemp
from threading import RLock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import webbrowser
from zipfile import BadZipFile, ZipFile

from compact_run import UPLOAD_HEADER_BYTES, receive_compact
from dataset_summary import summarize_groups
from lab_delivery import expected_pairs
from lab_metrics import VM_RESOURCES
from offline_review import PAGES, STYLE, Review, milliseconds
from scenario_delivery import WAIT_MS, attachments, config_epochs, open_archive, read_json
from series_metrics import METHOD, measure_run, observation_mode
from series_prp_review import PrpRuns, prp_manifests, receive_prp_folder

ASSETS = Path(__file__).resolve().parents[1] / "assets/series-review"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
         "/app.js": ("app.js", "text/javascript"), "/plotly.js": ("plotly-basic.min.js", "text/javascript")}
CAP_BYTES = 512 * 1024**2
EXPANDED_BYTES = 2 * 1024**3
MAX_RUNS = 32
TOKEN = re.compile(r"[0-9a-f]{32}")
INPUT_ERRORS = (ValueError, KeyError, OSError, BadZipFile, SubprocessError, StopIteration, TypeError)


def validate_zip(path, *, allow_prp=False):
    if path.stat().st_size > CAP_BYTES:
        raise ValueError("Выберите ZIP размером до 512 МБ.")
    with ZipFile(path) as package:
        entries = package.infolist()
        if (len(entries) > 1500 or len({entry.filename for entry in entries}) != len(entries)
                or sum(entry.file_size for entry in entries) > EXPANDED_BYTES):
            raise ValueError("Размер распакованных данных или структура ZIP выходят за пределы анализатора.")
        if allow_prp and any(prp_manifests(package)):
            return "prp"
        if "manifest.json" not in package.namelist():
            raise ValueError("Откройте ZIP прогона с manifest.json или архив с прогонами PRP.")
        return "series"


@dataclass
class Run:
    path: Path
    name: str
    identifier: str
    project: str
    scenario: str
    duration_ms: str | None
    pairs: list
    error: str | None
    capture_tail: dict | None = None

    def info(self):
        return {key: value for key, value in vars(self).items() if key != "path"}


@dataclass
class SeriesSource:
    folder: Path
    manifest: dict
    hashes: dict
    start: int
    end: int
    vm_resources: dict
    verified_window: bool = True

    @classmethod
    def load(cls, folder, manifest, hashes):
        first = last = None
        with (folder / "capture-clock.jsonl").open(encoding="utf-8") as clock:
            for line in clock:
                if line.lstrip().startswith("{"):
                    last = json.loads(line)
                    if first is None:
                        first = last
        if (not first or first.get("event") != "capture_started" or last.get("event") != "capture_finished"
                or type(last.get("start_ns")) is not int or type(last.get("end_ns")) is not int
                or last["start_ns"] >= last["end_ns"]):
            raise ValueError("В архиве нет подтверждённых границ захвата.")
        resources = folder / VM_RESOURCES
        return cls(folder, manifest, hashes, last["start_ns"], last["end_ns"],
                   read_json(resources) if resources.is_file() else {})

    def pair_keys(self):
        devices = read_json(self.folder / "devices.json")
        configs = {node: read_json(self.folder / f"{node}.config.json") for node in devices}
        before, after = (read_json(self.folder / f"clock-{phase}.json") for phase in ("before", "after"))
        attached, _ = attachments(devices, configs, before, after)
        epochs, _ = config_epochs(self.folder, self.start, self.end, configs, devices)
        keys = set()
        for _, configurations, active in epochs:
            members = {name: item for name, item in attached.items() if item.node in active}
            for pair in expected_pairs(members, {name: configurations[item.node] for name, item in members.items()}):
                keys.add((pair.source.name, pair.target.name, pair.stream_id))
        return sorted(keys)

    def background(self):
        traffic = self.manifest.get("traffic")
        result = {"status": "unverified", "scope": "generator_span", "measured_kbps": None, "target_kbps": None}
        journal = self.folder / "traffic.jsonl"
        if traffic is None:
            if self.manifest.get("mode") == "scenario" and not journal.is_file():
                result.update(status="off", target_kbps=0)
            return result
        if not isinstance(traffic, dict):
            return result
        result.update(target_kbps=traffic.get("rate_kbps"), source=traffic.get("source"), target=traffic.get("target"))
        try:
            with journal.open(encoding="utf-8") as source:
                events = [json.loads(line) for line in source if line.strip()]
            first, final = events[0], events[-1]
            sent, size, bytes_sent, elapsed = (final.get("sent"), first.get("frame_bytes"),
                                              final.get("bytes"), final.get("elapsed_s"))
            if (first.get("event") == "started" and final.get("event") == "finished"
                    and type(sent) is int and sent >= 0 and type(size) is int and size >= 14
                    and type(bytes_sent) is int and bytes_sent == sent * size
                    and type(elapsed) in {int, float} and math.isfinite(elapsed) and elapsed > 0):
                result.update(status="measured", measured_kbps=bytes_sent * 8 / (1000 * elapsed),
                              frame_bytes=size, frames=sent, l2_bytes=bytes_sent, duration_s=elapsed)
        except (OSError, ValueError, IndexError, AttributeError, OverflowError):
            pass
        return result


class Session:
    def __init__(self, folder, demo):
        self.folder = Path(folder)
        self.demo = demo
        self.runs = {}
        self.prp = PrpRuns(self.folder)
        self.lock = RLock()

    @property
    def count(self):
        return len(self.runs) + len(self.prp.trials)

    def add(self, path, name, *, validated=False):
        if not path.is_dir() and not validated:
            validate_zip(path)
        with open_archive(path) as args:
            _, manifest, _, _ = args
            identifier = manifest["id"]
            if identifier in self.runs:
                return self.runs[identifier]
            if self.count >= MAX_RUNS:
                raise ValueError("В одной сессии можно открыть до 32 прогонов.")
            try:
                review = SeriesSource.load(*args[:3])
                pairs = review.pair_keys()
                duration = milliseconds(review.end - review.start)
                error = None
            except INPUT_ERRORS as failure:
                pairs, duration, error = [], None, str(failure)
            run = Run(path, name[:200], identifier, str(manifest["project"]),
                      str(manifest.get("scenario") or "Ручная запись"), duration, pairs, error, manifest.get("capture_tail"))
            self.runs[identifier] = run
            return run

    def measure(self, key, mode, t1, t2, horizon_ms=None):
        results = []
        for run in self.runs.values():
            row = run.info()
            try:
                if run.error:
                    raise ValueError(run.error)
                with open_archive(run.path) as args:
                    review = SeriesSource.load(*args[:3])
                    row.update(measure_run(review, key, mode, t1, t2, horizon_ms))
                    row["study_background"] = review.background()
                    row["execution_status"] = review.manifest.get("execution_status")
            except INPUT_ERRORS as error:
                row["error"] = str(error) or "Расчёт по выбранному потоку недоступен."
                if key is None:
                    row.update(rows=[], publications=[], datasets=[], unmapped_devices=[], horizon_ms=horizon_ms,
                               rx_observation_mode=observation_mode(horizon_ms),
                               summary=summarize_groups([], inventory_complete=False))
            results.append(row)
        return {"runs": results} if key is None else results


def serve(port, no_browser, demo):
    with TemporaryDirectory(prefix="goose-series-") as folder:
        session = Session(folder, demo)

        class Handler(BaseHTTPRequestHandler):
            def local(self):
                return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

            def reply(self, status, data, media, *, file=None):
                self.send_response(status)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(data) if file is None else file.stat().st_size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'self'; "
                                 "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; base-uri 'none'; form-action 'self'")
                if file is not None:
                    self.send_header("Content-Disposition", 'attachment; filename="goose-capture.pcapng"')
                self.end_headers()
                if file is not None:
                    with file.open("rb") as capture:
                        shutil.copyfileobj(capture, self.wfile)
                else:
                    self.wfile.write(data)

            def json(self, data, status=200):
                self.reply(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode(),
                           "application/json; charset=utf-8")

            def do_GET(self):
                if not self.local():
                    return self.send_error(403)
                path = urlsplit(self.path)
                if path.path == "/favicon.ico":
                    return self.reply(204, b"", "image/x-icon")
                if path.path in FILES:
                    name, media = FILES[path.path]
                    return self.reply(200, (ASSETS / name).read_bytes(), media + "; charset=utf-8")
                try:
                    query = {key: vals[0] for key, vals in parse_qs(path.query, max_num_fields=12).items()}
                    with session.lock:
                        if path.path == "/api/runs":
                            return self.json({"runs": [run.info() for run in session.runs.values()],
                                              "prp_runs": session.prp.info(),
                                              "demo": session.demo is not None,
                                              "series_rx_observation": observation_mode(None), "series_method": METHOD})
                        if path.path == "/api/prp":
                            return self.json(session.prp.reports())
                        if path.path == "/api/series":
                            scope = query.get("scope", "pair")
                            if scope not in ("pair", "all"):
                                raise ValueError("Неизвестная область анализа.")
                            key = None
                            if scope == "pair":
                                key = json.loads(query["pair"])
                                if not isinstance(key, list) or len(key) != 3 or not all(isinstance(x, str) for x in key):
                                    raise ValueError("Выберите поток и пару устройств.")
                            horizon = None
                            if query.get("rx_observation_mode") != observation_mode(None) and "horizon_ms" in query:
                                horizon = int(query["horizon_ms"])
                                # Treat zero from an older bulk client as an omitted horizon.
                                if scope == "all" and horizon == 0:
                                    horizon = None
                            if horizon is not None and horizon < WAIT_MS:
                                raise ValueError(f"Укажите целый горизонт наблюдения от {WAIT_MS} мс.")
                            default_mode = "capture" if scope == "all" and horizon is None else "scenario"
                            return self.json(session.measure(key, query.get("mode", default_mode), query.get("t1", ""),
                                                             query.get("t2", ""), horizon))
                        _, prefix, identifier, *rest = path.path.split("/")
                        if prefix != "run" or not TOKEN.fullmatch(identifier) or identifier not in session.runs:
                            return self.send_error(404)
                        page = "/" + "/".join(rest)
                        if page == "/style.css":
                            return self.reply(200, STYLE.read_bytes(), "text/css; charset=utf-8")
                        run = session.runs[identifier]
                        with open_archive(run.path) as args:
                            if page == "/capture" and "capture.pcapng" in args[2]:
                                return self.reply(200, b"", "application/vnd.tcpdump.pcap", file=args[0] / "capture.pcapng")
                            if page not in PAGES:
                                return self.send_error(404)
                            review = Review(*args, optional_topology=None, use_saved_summary=True)
                            body = review.render(page, query)
                            body = re.sub(r'((?:href|action)=")/', rf'\g<1>/run/{identifier}/', body)
                            body = body.replace('</header>', '<a href="/">К списку прогонов</a></header>', 1)
                            return self.reply(200, body.encode(), "text/html; charset=utf-8")
                except INPUT_ERRORS as error:
                    return self.json({"error": str(error) or "Проверьте параметры запроса."}, 400)

            def do_POST(self):
                if (not self.local() or self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}"
                        or self.headers.get("X-GOOSE-Action") != "1"):
                    return self.send_error(403)
                path = urlsplit(self.path)
                try:
                    with session.lock:
                        if path.path == "/api/clear":
                            for run in session.runs.values():
                                if run.path.parent == session.folder:
                                    if run.path.is_dir():
                                        shutil.rmtree(run.path)
                                    else:
                                        run.path.unlink(missing_ok=True)
                            session.runs.clear()
                            session.prp.clear()
                            return self.json([])
                        if path.path == "/api/demo" and session.demo:
                            return self.json([session.add(file, file.name).info() for file in sorted(session.demo.glob("period-*.zip"))])
                        if path.path in ("/api/compact", "/api/prp-folder"):
                            length = int(self.headers.get("Content-Length", "0"))
                            if not 0 < length <= CAP_BYTES + UPLOAD_HEADER_BYTES:
                                raise ValueError("Размер папки или число открытых прогонов превышает предел.")
                            name = parse_qs(path.query, max_num_fields=1).get("name", ["Папка прогона"])[0]
                            if path.path == "/api/prp-folder":
                                with TemporaryDirectory(prefix="prp-", dir=session.folder) as folder:
                                    temporary = Path(folder)
                                    receive_prp_folder(self.rfile, temporary, length)
                                    return self.json(session.prp.import_folder(temporary, Path(name).name,
                                                                               MAX_RUNS - len(session.runs)))
                            temporary = Path(mkdtemp(prefix="compact-", dir=session.folder))
                            try:
                                receive_compact(self.rfile, temporary, length)
                                run = session.add(temporary, Path(name).name)
                                return self.json(run.info())
                            finally:
                                if all(run.path != temporary for run in session.runs.values()):
                                    shutil.rmtree(temporary)
                        if path.path != "/api/runs":
                            return self.send_error(404)
                        length = int(self.headers.get("Content-Length", "0"))
                        if not 0 < length <= CAP_BYTES:
                            raise ValueError("Размер ZIP или число открытых прогонов превышает предел.")
                        name = parse_qs(path.query, max_num_fields=1).get("name", ["Прогон.zip"])[0]
                        name = Path(name).name
                        temporary = session.folder / f"{uuid4().hex}.zip"
                        try:
                            with temporary.open("wb") as target:
                                remaining = length
                                while remaining:
                                    data = self.rfile.read(min(1 << 20, remaining))
                                    if not data:
                                        raise ValueError("Передача файла прервалась.")
                                    target.write(data)
                                    remaining -= len(data)
                            if validate_zip(temporary, allow_prp=True) == "prp":
                                return self.json(session.prp.import_zip(temporary, name, MAX_RUNS - len(session.runs)))
                            return self.json(session.add(temporary, name, validated=True).info())
                        finally:
                            if all(run.path != temporary for run in session.runs.values()):
                                temporary.unlink(missing_ok=True)
                except INPUT_ERRORS as error:
                    return self.json({"error": str(error)}, 400)

        with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
            url = f"http://127.0.0.1:{server.server_port}/"
            print(url, flush=True)
            if not no_browser:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--demo", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    options = parser.parse_args()
    if not shutil.which("tshark"):
        for path in (Path("C:/Program Files/Wireshark"), Path("C:/Program Files (x86)/Wireshark")):
            if (path / "tshark.exe").is_file():
                os.environ["PATH"] = str(path) + os.pathsep + os.environ["PATH"]
                break
        else:
            parser.error("Установите Wireshark с TShark или добавьте tshark в PATH.")
    if options.demo and not options.demo.is_dir():
        parser.error("Каталог демонстрационных архивов не найден.")
    serve(options.port, options.no_browser, options.demo.resolve() if options.demo else None)


if __name__ == "__main__":
    main()
