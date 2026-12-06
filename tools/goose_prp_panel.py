"""Serve the local control panel for the dedicated GNS3 PRP project."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Event, RLock, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import goose_prp_background_report as background
from goose_prp_gns3 import NAME, confirm_dev, confirm_project, project_api, read_json, start, write_json
from goose_prp_gns3_timed import CAPTURE_TAIL_MS, IDLE_MS, run_timed, scenario_file
import goose_prp_delay_report as delay
import goose_prp_tap_delivery as tap
import goose_redundancy_analysis as network
from goose_redundancy_timing import analyze_timing
from series_prp_review import source_hashes


HERE = Path(__file__).resolve()
ASSETS = HERE.parents[1] / "assets/prp-panel"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
         "/app.js": ("app.js", "text/javascript")}
MODES = ("none", "a", "ab")
TERMINAL = {"complete", "failed", "stopped"}
STOPPABLE = {"queued", "preparing", "running", "finalizing"}
ID = re.compile(r"[0-9a-f]{32}")
BACKGROUND_RECEIPT = re.compile(r"background-source-[ab](?:-ready)?\.json")
RUN_LOCK = Path("/run/lock/goose-prp-dev-timed.lock")
RATE_MBPS = 10


class Conflict(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def exclusively(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Conflict("Для goose-prp-dev уже выполняется другая операция.") from error
        yield


def record(folder, **updates):
    path = folder / "status.json"
    state = read_json(path)
    state.update(updates)
    write_json(path, state)


def check_idle(deployment):
    nodes = project_api(deployment, "GET", "/nodes")
    links = project_api(deployment, "GET", "/links")
    expected = {link for lane in deployment["links"].values() for link in lane.values()}
    if ({row["name"]: row["node_id"] for row in nodes} != deployment["nodes"]
            or {row["link_id"] for row in links} != expected):
        raise ValueError("Схема goose-prp-dev отличается от сохранённой конфигурации.")
    if any(row.get("capturing") or row.get("suspend") for row in links):
        raise Conflict("Остановите ручной захват в GNS3 и восстановите обе LAN перед прогоном.")


def restart_project(deployment_path, deployment):
    project = confirm_project(deployment)
    if project["status"] == "opened":
        project_api(deployment, "POST", "/nodes/stop", {})
        until = time.monotonic() + 12
        while time.monotonic() < until:
            nodes = project_api(deployment, "GET", "/nodes")
            if all(row.get("status") == "stopped" for row in nodes if row["node_type"] == "docker"):
                break
            time.sleep(0.25)
        else:
            raise ValueError("GNS3 не подтвердил остановку устройств goose-prp-dev.")
    start(deployment_path, deployment)


def capture(folder, deployment_path):
    confirm_dev()
    deployment = read_json(deployment_path)
    project = confirm_project(deployment)
    state_root = (Path(project["path"]) / "goose-prp-panel-state").resolve()
    if folder.parent != state_root / "runs" or not ID.fullmatch(folder.name):
        raise ValueError("Папка прогона находится вне выделенного проекта.")
    mode = read_json(folder / "status.json")["mode"]
    if mode not in MODES:
        raise ValueError("Некорректный режим нагрузки.")
    cancel, done = Event(), Event()

    def watch_cancel():
        while not done.wait(0.1):
            if (folder / "cancel").exists():
                cancel.set()
                break

    def progress(stage, message):
        record(folder, status=stage, message=message)

    def prepare():
        check_idle(deployment)
        progress("preparing", "Подготовка устройств и точек захвата PRP.")
        try:
            restart_project(deployment_path, deployment)
            if cancel.is_set():
                raise InterruptedError("Прогон остановлен оператором.")
        except Exception:
            restart_project(deployment_path, deployment)
            raise

    with exclusively(RUN_LOCK):
        if (folder / "cancel").exists():
            raise InterruptedError("Прогон остановлен оператором.")
        Thread(target=watch_cancel, daemon=True).start()
        try:
            run_timed(folder / "evidence", deployment, folder.name, None, True, mode, RATE_MBPS,
                      cancelled=cancel, progress=progress, prepare=prepare,
                      restore=lambda: restart_project(deployment_path, deployment))
        except ValueError as error:
            if cancel.is_set() and str(error) == "Прогон остановлен оператором.":
                raise InterruptedError(str(error)) from error
            raise
        finally:
            done.set()


def quota(row, status):
    return {"status": status, **{key: row[key] for key in ("on_time", "eligible", "failed", "unknown") if key in row}}


def analyze(folder):
    evidence = folder / "evidence"
    reports = folder / "reports"
    reports.mkdir(exist_ok=True)
    sources = source_hashes(evidence)

    def save(name, report):
        report["source_sha256"] = sources
        write_json(reports / (name + ".json"), report)

    manifest = evidence / "redundancy-manifest.json"
    transfer = network.analyze(manifest)
    save("network", transfer)
    checks = analyze_timing(evidence, transfer)
    save("checks", checks)
    detail = delay.analyze(evidence, evidence / "trace/scheduler.json", checks=checks, network=transfer)
    save("delay-report", detail)
    (reports / "delay-report.md").write_text(delay.markdown(detail), encoding="utf-8")
    physical = tap.analyze(evidence, "tshark", network=transfer)
    save("tap-delivery", physical)
    traffic = background.analyze(evidence, "tshark")
    save("background-report", traffic)
    return summarize(transfer, checks, traffic)


def summarize(transfer, checks, traffic):
    gates = checks["checks"]
    schedule = gates["schedule"]
    total = schedule.get("expected_steps", 0)
    measured = schedule.get("measured_steps", 0)
    failed = len({(row.get("node"), row.get("step")) for row in schedule.get("violations", ())
                  if row.get("kind") == "lateness"})
    check_summary = {
        "schedule_1_ms": dict(status=schedule["status"], on_time=max(0, measured-failed),
                              eligible=total, failed=failed, unknown=max(0, total-measured)),
        "logical_100_ms_all_subscribers": quota(transfer["network_asdr"], gates["network"]["status"]),
        "changed_state_tt6_3_ms_all_subscribers": quota(gates["tt6"]["state_asdr"], gates["tt6"]["status"]),
    }
    rates = {lane: item["measured"]["mbps"] if item["measured"]["complete"] else None
             for lane, item in traffic["lanes"].items()}
    return check_summary, rates


def make_zip(folder):
    temporary = folder / "archive.tmp"
    with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=4) as archive:
        for source in (folder / "evidence", folder / "reports"):
            for item in sorted(source.rglob("*")):
                # The privileged source receipts are already embedded in background.json.
                if item.parent == source and BACKGROUND_RECEIPT.fullmatch(item.name):
                    continue
                if item.is_file() and not item.is_symlink() and item.suffix != ".tmp":
                    archive.write(item, item.relative_to(source).as_posix())
    temporary.replace(folder / "archive.zip")


class Runs:
    def __init__(self, state, deployment_path, gns3_url):
        self.path = state / "runs"
        self.path.mkdir(parents=True, exist_ok=True)
        self.deployment_path = deployment_path
        deployment = read_json(deployment_path)
        project = confirm_project(deployment)
        if state != (Path(project["path"]) / "goose-prp-panel-state").resolve():
            raise ValueError("Выберите каталог состояния выделенной панели в goose-prp-dev.")
        self.project = {"name": NAME, "url": f"{gns3_url.rstrip('/')}/static/web-ui/server/1/project/{project['project_id']}"}
        self.scenario_path = state / "scenario.json"
        scenario_file(self.scenario_path, deployment["nodes"]["kc-01"])
        self.scenario = {"name": "GOOSE PRP · поочерёдное отключение LAN", "steps": 15,
                         "active_after_last_change_ms": IDLE_MS, "capture_tail_ms": CAPTURE_TAIL_MS}
        self.lock = RLock()
        self.active = None
        for row in self.history():
            if row["status"] not in TERMINAL:
                record(self.path / row["id"], status="failed", finished_at=now(),
                       message="Панель прервалась. Проверьте состояние устройств перед повтором.")

    def history(self):
        result = []
        for folder in self.path.iterdir():
            if folder.is_dir() and ID.fullmatch(folder.name) and (folder / "status.json").is_file():
                result.append(self.read(folder))
        return sorted(result, key=lambda row: row["created_at"], reverse=True)

    def read(self, folder):
        run = read_json(folder / "status.json")
        for check in run.get("checks", {}).values():
            if check.get("status") == "available":
                check["status"] = ("failed" if check.get("failed") else "unverified"
                                   if check.get("unknown") or not check.get("eligible") else "passed")
        return dict(run, archive=(folder / "archive.zip").is_file(),
                    stop_requested=(folder / "cancel").exists() and run["status"] not in TERMINAL)

    def state(self):
        with self.lock:
            return {"project": self.project, "scenario": self.scenario,
                    "nominalRateMbps": RATE_MBPS, "capabilities": {"stop": True},
                    "active": self.read(self.active) if self.active else None, "runs": self.history()}

    def begin(self, mode):
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError("Выберите режим «без фона», A или A+B.")
        with self.lock:
            if self.active is not None:
                raise Conflict("Дождитесь завершения текущего прогона.")
            folder = self.path / uuid4().hex
            folder.mkdir()
            write_json(folder / "status.json", {"id": folder.name, "mode": mode, "status": "queued",
                                               "created_at": now(), "finished_at": None, "message": "Подготовка запуска."})
            self.active = folder
            Thread(target=self.run, args=(folder,), daemon=True).start()
            return self.read(folder)

    def stop(self, identifier):
        with self.lock:
            if self.active is None or self.active.name != identifier:
                raise Conflict("Прогон уже завершён или не найден.")
            folder = self.active
            if self.read(folder)["status"] not in STOPPABLE:
                raise Conflict("Захват завершён. Сохраняется отчёт.")
            (folder / "cancel").touch(exist_ok=True)
            return self.read(folder)

    def run(self, folder):
        try:
            with (folder / "worker.log").open("wb") as log:
                result = subprocess.run(["sudo", "-n", sys.executable, "-B", "-u", str(HERE),
                                         "--worker", str(folder), "--deployment", str(self.deployment_path)],
                                        stdout=log, stderr=subprocess.STDOUT)
            if result.returncode == 2:
                if (folder / "evidence").is_dir():
                    make_zip(folder)
                record(folder, status="stopped", finished_at=now(), message="Прогон остановлен. Схема восстановлена.")
                return
            if result.returncode:
                with (folder / "worker.log").open("rb") as log:
                    log.seek(max(0, log.seek(0, 2) - 4096))
                    detail = log.read().decode("utf-8", errors="replace").strip().splitlines()
                raise ValueError(detail[-1].removeprefix("PRP panel: ") if detail else "Не удалось запустить опыт.")
            record(folder, status="analyzing", message="Рассчитываются 1/100/3 мс и сохраняется архив.")
            checks, rates = analyze(folder)
            make_zip(folder)
            record(folder, status="complete", finished_at=now(), checks=checks, background=rates,
                   message="Прогон завершён. Схема восстановлена.")
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            if (folder / "evidence").is_dir() and not (folder / "archive.zip").is_file():
                try:
                    make_zip(folder)
                except OSError:
                    pass
            record(folder, status="failed", finished_at=now(), message=str(error))
        finally:
            with self.lock:
                self.active = None


def serve(state, deployment, port, client_port, gns3_url):
    state.mkdir(parents=True, exist_ok=True)
    with exclusively(state / "server.lock"):
        runs = Runs(state, deployment, gns3_url)

        class Handler(BaseHTTPRequestHandler):
            def local(self):
                return self.headers.get("Host") in {f"127.0.0.1:{n}" for n in (self.server.server_port, client_port)}

            def reply(self, status, data, media, *, file=None, download=None):
                self.send_response(status)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(file.stat().st_size if file else len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                if download:
                    self.send_header("Content-Disposition", f'attachment; filename="{download}"')
                self.end_headers()
                if file:
                    with file.open("rb") as source:
                        shutil.copyfileobj(source, self.wfile)
                else:
                    self.wfile.write(data)

            def json(self, status, data):
                body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
                self.reply(status, body, "application/json; charset=utf-8")

            def do_GET(self):
                if not self.local():
                    return self.send_error(403)
                path = urlsplit(self.path).path
                if path in FILES:
                    name, mime = FILES[path]
                    return self.reply(200, b"", mime + "; charset=utf-8", file=ASSETS / name)
                if path == "/api/prp/state":
                    return self.json(200, runs.state())
                if path == "/api/prp/scenario":
                    return self.reply(200, b"", "application/json; charset=utf-8", file=runs.scenario_path,
                                      download="goose-prp-scenario.json")
                if match := re.fullmatch(r"/api/prp/runs/([0-9a-f]{32})/archive", path):
                    archive = runs.path / match[1] / "archive.zip"
                    if archive.is_file():
                        return self.reply(200, b"", "application/zip", file=archive, download=f"prp-{match[1]}.zip")
                return self.send_error(404)

            def do_POST(self):
                if (not self.local() or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                        or self.headers.get("X-GOOSE-Action") != "1"):
                    return self.send_error(403)
                path = urlsplit(self.path).path
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 512 or self.headers.get_content_type() != "application/json":
                        raise ValueError("Некорректные параметры прогона.")
                    payload = json.loads(self.rfile.read(length))
                    if path == "/api/prp/runs" and isinstance(payload, dict) and set(payload) == {"mode"}:
                        return self.json(202, {"run": runs.begin(payload["mode"])})
                    match = re.fullmatch(r"/api/prp/runs/([0-9a-f]{32})/stop", path)
                    if match and payload == {}:
                        return self.json(200, {"run": runs.stop(match[1])})
                    return self.json(400, {"error": "Некорректные параметры прогона."})
                except Conflict as error:
                    return self.json(409, {"error": str(error)})
                except (OSError, ValueError) as error:
                    return self.json(400, {"error": str(error)})

        with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
            print(f"http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--client-port", type=int, default=3183)
    parser.add_argument("--gns3-url", default="http://127.0.0.1:3181")
    parser.add_argument("--worker", type=Path)
    args = parser.parse_args()
    deployment = args.deployment.resolve()
    try:
        if args.worker:
            folder = args.worker.resolve()
            try:
                capture(folder, deployment)
            except InterruptedError as error:
                parser.exit(2, f"PRP panel: {error}\n")
        else:
            state = args.state.resolve() if args.state else deployment.parent / "goose-prp-panel-state"
            serve(state, deployment, args.port, args.client_port, args.gns3_url)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"PRP panel: {error}\n")


if __name__ == "__main__":
    main()
