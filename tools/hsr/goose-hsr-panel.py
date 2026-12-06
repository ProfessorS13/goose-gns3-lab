"""Serve the HSR profile of GOOSE Lab alongside the existing PRP panel."""

import argparse
import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
from uuid import uuid4


HERE = Path(__file__).resolve()
RUN_ID = re.compile(r"[0-9a-f]{32}")
ACTIVE = {"queued", "running", "analyzing"}


def load_runner():
    filename = HERE.with_name("run-goose-hsr-gns3.py")
    spec = importlib.util.spec_from_file_location("goose_hsr_timed", filename)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def summarize(network, names):
    rows = []
    for phase in network["phases"]:
        for node, values in phase["subscribers"].items():
            delivery = values["network_delivery"]
            ratio = delivery["total_delivery_ratio"]
            rows.append({"phase": phase["id"], "subscriber": names[node], "delivery": ratio,
                         "delivered": delivery["delivered"], "lost": delivery["lost"],
                         "unknown": delivery["delivery_unknown"],
                         "loss": None if ratio is None else delivery["lost"] / (delivery["delivered"] + delivery["lost"]),
                         "delayP99Us": values["logical_delay"].get("p99_us"),
                         "jitterP99Us": values["logical_jitter"].get("p99_us"),
                         "duplicates": values["dedup"].get("duplicate", 0),
                         "dedupUnknown": values["dedup"].get("unverified", 0)})
    return rows


def analyze(folder, names):
    from goose_prp_gns3 import write_json
    from goose_prp_panel import make_zip
    from goose_redundancy_analysis import analyze as analyze_network
    from goose_redundancy_timing import analyze_timing
    from series_prp_review import source_hashes

    evidence = folder / "evidence"
    reports = folder / "reports"
    reports.mkdir()
    transfer = analyze_network(evidence / "redundancy-manifest.json")
    checks = analyze_timing(evidence, transfer)
    hashes = source_hashes(evidence)
    write_json(reports / "network.json", {**transfer, "source_sha256": hashes})
    write_json(reports / "checks.json", {**checks, "source_sha256": hashes})
    make_zip(folder)
    return summarize(transfer, names)


def checked_state(tools, hsr, deployment):
    project = hsr.checked_project(tools, deployment)
    return project, Path(project["path"]) / "goose-hsr-panel-state"


def work(tools, hsr, runner, receipt, folder):
    import fcntl
    from goose_prp_panel import record

    tools.confirm_dev()
    deployment = tools.read_json(receipt)
    _, state = checked_state(tools, hsr, deployment)
    if (os.geteuid() != 0 or folder.parent != state / "runs" or folder != folder.resolve(strict=True)
            or not RUN_ID.fullmatch(folder.name) or (folder / "status.json").is_symlink()
            or tools.read_json(folder / "status.json")["status"] != "queued"):
        raise ValueError("Invalid HSR worker directory or authorization.")
    cancel, done = Event(), Event()

    def wait_cancel():
        while not done.is_set():
            if (folder / "cancel").exists():
                cancel.set()
                return
            done.wait(.1)

    descriptor = os.open("/run/lock/goose-hsr-dev-timed.lock", os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                         0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        Thread(target=wait_cancel, daemon=True).start()
        try:
            if (folder / "cancel").exists():
                raise InterruptedError("Прогон остановлен до запуска.")
            record(folder, status="running", message="Подготовка захвата на четырёх устройствах.")
            runner.scenario_run(tools, hsr, deployment, receipt, folder / "evidence", cancelled=cancel,
                                progress=lambda message: record(folder, message=message))
        finally:
            done.set()


class Runs:
    def __init__(self, tools, hsr, repo, receipt, gns3_url):
        from goose_prp_panel import now, record

        self.tools = tools
        self.hsr = hsr
        self.repo = repo
        self.receipt = receipt
        self.deployment = tools.read_json(receipt)
        project, self.state_dir = checked_state(tools, hsr, self.deployment)
        self.folders = self.state_dir / "runs"
        self.folders.mkdir(parents=True, exist_ok=True)
        self.project_url = f"{gns3_url.rstrip('/')}/static/web-ui/server/1/project/{project['project_id']}"
        self.lock = Lock()
        self.active = None
        self.names = {node: name for name, node in self.deployment["nodes"].items()}
        for folder in self.folders.iterdir():
            if RUN_ID.fullmatch(folder.name) and (folder / "status.json").is_file():
                if self.tools.read_json(folder / "status.json")["status"] in ACTIVE:
                    record(folder, status="failed", message="Панель была остановлена во время прогона.", finished_at=now())

    def health(self):
        try:
            opened = {p["project_id"] for p in self.tools.api("GET", "projects") if p["status"] == "opened"}
            if self.deployment["project_id"] not in opened:
                return {"ready": False, "nodes": [], "links": [], "error": "Проект HSR закрыт."}
            _, nodes, links = self.hsr.checked_layout(self.tools, self.deployment)
            return {"ready": all(row["status"] == "started" for row in nodes.values())
                    and not any(link["capturing"] or link["suspend"] for link in links.values()),
                    "nodes": [{"name": name, "status": node["status"]} for name, node in sorted(nodes.items())],
                    "links": [{"label": label, "endpoints": self.hsr.EDGES[label], "suspended": link["suspend"],
                               "capturing": link["capturing"]} for label, link in links.items()], "error": None}
        except (OSError, ValueError, KeyError) as error:
            return {"ready": False, "nodes": [], "links": [], "error": str(error)}

    def history(self):
        rows = [self.tools.read_json(folder / "status.json") for folder in self.folders.iterdir()
                if RUN_ID.fullmatch(folder.name) and (folder / "status.json").is_file()]
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)[:12]

    def status(self):
        activity = self.health()
        return {"project": self.project_url, **activity, "active": self.active, "runs": self.history()}

    def begin(self):
        from goose_prp_panel import Conflict, now

        with self.lock:
            if self.active:
                raise Conflict("Прогон уже выполняется.")
            if not self.health()["ready"]:
                raise Conflict("Запустите все устройства в GNS3, восстановите связи и завершите ручной захват.")
            identifier = uuid4().hex
            folder = self.folders / identifier
            folder.mkdir()
            row = {"id": identifier, "status": "queued", "created_at": now(), "message": "Подготовка прогона."}
            self.tools.write_json(folder / "status.json", row)
            self.active = identifier
            Thread(target=self.execute, args=(folder,), daemon=True).start()
            return row

    def stop(self, identifier):
        from goose_prp_panel import Conflict

        with self.lock:
            folder = self.folders / identifier
            if identifier != self.active or self.tools.read_json(folder / "status.json")["status"] not in {"queued", "running"}:
                raise Conflict("Прогон уже завершает обработку или остановлен.")
            (folder / "cancel").touch(exist_ok=True)

    def execute(self, folder):
        from goose_prp_panel import make_zip, now, record

        try:
            with (folder / "worker.log").open("wb") as log:
                result = subprocess.run(["sudo", "-n", sys.executable, "-B", str(HERE), "--repo", str(self.repo),
                                         "--deployment", str(self.receipt), "--worker", str(folder)],
                                        stdout=log, stderr=subprocess.STDOUT)
            if result.returncode == 2:
                if (folder / "evidence").is_dir():
                    make_zip(folder)
                record(folder, status="stopped", finished_at=now(), message="Прогон остановлен.")
                return
            if result.returncode:
                with (folder / "worker.log").open("rb") as log:
                    size = log.seek(0, 2)
                    log.seek(max(0, size - 4096))
                    detail = log.read().decode(errors="replace").strip().splitlines()
                message = next((line for line in reversed(detail) if line.startswith("HSR panel: ")), None)
                raise RuntimeError(message or "Не удалось выполнить сценарий HSR. Причина записана в журнале.")
            record(folder, status="analyzing", message="Обработка PCAPNG и журналов устройств.")
            rows = analyze(folder, self.names)
            record(folder, status="complete", finished_at=now(), message="Прогон завершён.", metrics=rows)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            if (folder / "evidence").is_dir() and not (folder / "archive.zip").exists():
                try:
                    make_zip(folder)
                except OSError as archive_error:
                    error = ValueError(f"{error}. Ошибка сохранения архива: {archive_error}")
            record(folder, status="failed", finished_at=now(), message=str(error))
        finally:
            with self.lock:
                self.active = None


def serve(args, tools, hsr):
    from goose_prp_panel import Conflict, exclusively

    _, state_dir = checked_state(tools, hsr, tools.read_json(args.deployment))
    state_dir.mkdir(exist_ok=True)
    roots = {f"127.0.0.1:{port}" for port in (args.port, args.client_port)}
    assets = HERE.parents[2] / "assets"
    files = {"/": (assets / "hsr-panel/index.html", "text/html"),
             "/app.js": (assets / "hsr-panel/app.js", "text/javascript"),
             "/app.css": (args.repo / "assets/prp-panel/app.css", "text/css")}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, media, *, content=b"", file=None, download=None):
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(file.stat().st_size if file else len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            self.end_headers()
            if file:
                with file.open("rb") as stream:
                    shutil.copyfileobj(stream, self.wfile)
            else:
                self.wfile.write(content)

        def json(self, status, value):
            self.reply(status, "application/json; charset=utf-8", content=json.dumps(value, ensure_ascii=False,
                                                                                     allow_nan=False).encode())

        def do_GET(self):
            if self.headers.get("Host") not in roots:
                return self.send_error(403)
            route = urlsplit(self.path).path
            if route in files:
                path, media = files[route]
                if path.is_file():
                    return self.reply(200, media + "; charset=utf-8", file=path)
            if route == "/api/hsr/state":
                return self.json(200, runs.status())
            if match := re.fullmatch(r"/api/hsr/runs/([0-9a-f]{32})/archive", route):
                path = runs.folders / match[1] / "archive.zip"
                if path.is_file():
                    return self.reply(200, "application/zip", file=path, download=f"hsr-{match[1]}.zip")
            return self.send_error(404)

        def do_POST(self):
            host = self.headers.get("Host")
            if host not in roots or self.headers.get("Origin") != "http://" + host or self.headers.get("X-GOOSE-Action") != "1":
                return self.send_error(403)
            route = urlsplit(self.path).path
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < size <= 32 or json.loads(self.rfile.read(size)) != {}:
                    return self.json(400, {"error": "Некорректный запрос."})
                if route == "/api/hsr/runs":
                    return self.json(202, runs.begin())
                if match := re.fullmatch(r"/api/hsr/runs/([0-9a-f]{32})/stop", route):
                    runs.stop(match[1])
                    return self.json(200, {})
                return self.send_error(404)
            except Conflict as error:
                return self.json(409, {"error": str(error)})
            except (OSError, ValueError) as error:
                return self.json(400, {"error": str(error)})

    with exclusively(state_dir / "server.lock"):
        runs = Runs(tools, hsr, args.repo, args.deployment, args.gns3_url)
        with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
            print(f"http://127.0.0.1:{args.port}/", flush=True)
            server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--client-port", type=int, default=3184)
    parser.add_argument("--gns3-url", default="http://127.0.0.1:3181")
    parser.add_argument("--worker", type=Path)
    args = parser.parse_args()
    if os.name != "posix":
        parser.exit(1, "Start this panel on GNS3 VM GOOSE Dev.\n")
    try:
        args.repo = args.repo.resolve(strict=True)
        args.deployment = args.deployment.resolve(strict=True)
        sys.path.insert(0, str(args.repo / "tools"))
        import goose_prp_gns3 as tools

        runner = load_runner()
        hsr = runner.load_deployer()
        if args.worker:
            work(tools, hsr, runner, args.deployment, args.worker)
        else:
            serve(args, tools, hsr)
    except InterruptedError as error:
        parser.exit(2, f"HSR panel: {error}\n")
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"HSR panel: {error}\n")


if __name__ == "__main__":
    main()
