"""Launch a local archive analyzer for GOOSE trials and frequency sweeps."""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from threading import RLock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import webbrowser
from zipfile import BadZipFile, ZipFile

from offline_review import PAGES, STYLE, Review, milliseconds
from scenario_delivery import open_archive
from series_metrics import pair_key, point

ASSETS = Path(__file__).resolve().parents[1] / "assets/series-review"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
         "/app.js": ("app.js", "text/javascript"), "/plotly.js": ("plotly-basic.min.js", "text/javascript")}
CAP_BYTES = 512 * 1024**2
EXPANDED_BYTES = 2 * 1024**3
MAX_RUNS = 32
TOKEN = re.compile(r"[0-9a-f]{32}")
INPUT_ERRORS = (ValueError, KeyError, OSError, BadZipFile, SubprocessError, StopIteration, TypeError)


def validate_zip(path):
    if path.stat().st_size > CAP_BYTES:
        raise ValueError("Выберите ZIP размером до 512 МБ.")
    with ZipFile(path) as package:
        entries = package.infolist()
        if (len(entries) > 1500 or len({entry.filename for entry in entries}) != len(entries)
                or sum(entry.file_size for entry in entries) > EXPANDED_BYTES):
            raise ValueError("Размер распакованных данных или структура ZIP выходят за пределы анализатора.")
        if "manifest.json" not in package.namelist():
            raise ValueError("Откройте исходный ZIP отдельного прогона с manifest.json.")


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

    def info(self):
        return {key: value for key, value in vars(self).items() if key != "path"}


class Session:
    def __init__(self, folder, demo):
        self.folder = Path(folder)
        self.demo = demo
        self.runs = {}
        self.lock = RLock()

    def add(self, path, name):
        validate_zip(path)
        with open_archive(path) as args:
            _, manifest, _, _ = args
            identifier = manifest["id"]
            if identifier in self.runs:
                return self.runs[identifier]
            if len(self.runs) >= MAX_RUNS:
                raise ValueError("В одной сессии можно открыть до 32 прогонов.")
            try:
                review = Review(*args, optional_topology=None, use_saved_summary=True)
                pairs = sorted({tuple(pair_key(pair)) for pair in review.pairs.values()})
                duration = milliseconds(review.end - review.start)
                error = review.summary.get("reason")
            except (ValueError, KeyError) as failure:
                pairs, duration, error = [], None, str(failure)
            run = Run(path, name[:200], identifier, str(manifest["project"]),
                      str(manifest.get("scenario") or "Ручная запись"), duration, pairs, error)
            self.runs[identifier] = run
            return run

    def measure(self, key, mode, t1, t2):
        results = []
        for run in self.runs.values():
            row = run.info()
            try:
                if run.error:
                    raise ValueError(run.error)
                with open_archive(run.path) as args:
                    review = Review(*args, optional_topology=None, use_saved_summary=True)
                    row.update(point(review, key, mode, t1, t2))
            except INPUT_ERRORS as error:
                row["error"] = str(error) or "Расчёт по выбранному потоку недоступен."
            results.append(row)
        return results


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
                            return self.json({"runs": [run.info() for run in session.runs.values()], "demo": session.demo is not None})
                        if path.path == "/api/series":
                            key = json.loads(query["pair"])
                            if not isinstance(key, list) or len(key) != 3 or any(not isinstance(x, str) for x in key):
                                raise ValueError("Выберите поток и пару устройств.")
                            return self.json(session.measure(key, query.get("mode", "scenario"), query.get("t1", ""), query.get("t2", "")))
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
                                    run.path.unlink(missing_ok=True)
                            session.runs.clear()
                            return self.json([])
                        if path.path == "/api/demo" and session.demo:
                            return self.json([session.add(file, file.name).info() for file in sorted(session.demo.glob("period-*.zip"))])
                        if path.path != "/api/runs":
                            return self.send_error(404)
                        length = int(self.headers.get("Content-Length", "0"))
                        if not 0 < length <= CAP_BYTES or len(session.runs) >= MAX_RUNS:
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
                            run = session.add(temporary, name)
                        except BaseException:
                            temporary.unlink(missing_ok=True)
                            raise
                        if run.path != temporary:
                            temporary.unlink(missing_ok=True)
                        return self.json(run.info())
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
