"""Panel jobs share one admission check with the existing scenario controller."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
from threading import Event, Lock, Thread
import time
from uuid import UUID, uuid4

import live_background
from lab_devices import write_json
from lab_history import ScenarioHistory
from scenario_lifecycle import TERMINAL
from scenario_traffic import TARGETS
import stand_console


STATIONARY_UNSUPPORTED = (
    "Стационарный исполнитель и закреплённый ELF c05a041c… поддерживают только профили star и cascade."
)


def require_stationary_project(project):
    if project not in TARGETS:
        raise ValueError(STATIONARY_UNSUPPORTED)


def plan(panel, body):
    from matrix_runner import plan_series
    require_stationary_project(panel.args.project)
    mode = body.get("mode")
    if mode not in ("matrix", "stationary"):
        raise ValueError("Выберите стационарное окно или матрицу.")
    fields = {"topologies", "levels", "repeats", "settle_s", "measure_s", "cooldown_s"}
    if body.keys() - (fields | {"mode"}):
        raise ValueError("В запросе присутствуют неизвестные параметры окна.")
    options = {k: body[k] for k in fields if k in body}
    if mode == "stationary":
        alias = TARGETS[panel.args.project][0]
        if options.get("topologies", [alias]) != [alias] or options.get("repeats", 1) != 1:
            raise ValueError("Стационарное окно выполняется один раз в выбранном проекте.")
        options.update(topologies=[alias], repeats=1)
        options.setdefault("levels", [0])
        if not isinstance(options["levels"], list) or len(options["levels"]) != 1:
            raise ValueError("Выберите один уровень для стационарного окна.")
    return plan_series(**options, stationary=mode == "stationary")


def _event_row(panel, data):
    if not data:
        return None
    status = "stopped" if data["status"] == "cancelled" else data["status"]
    mode = "manual" if data.get("mode") == "manual" else "event"
    return dict(data, status=status, mode=mode, project=panel.args.project)


def window_criteria(files, index):
    observed = [json.loads(p.read_bytes()) for p in files]
    if not observed:
        return {}
    def peak(values):
        return max(values) if values and None not in values else None
    fields = {}
    for label, rule in (("q0_drops","Q0_drops"), ("goose_lost","goose_lost")):
        fields[label] = peak([next((r["value"] for r in w["outcomes"]["rules"] if r["id"] == rule), None)
                              for w in observed])
    pairs = [p for w in observed for p in w["goose_transport"]["pairs"].values()]
    for key in ("p95","p99"):
        fields[key+"_ms"] = peak([p["latency_ms"][key] for p in pairs])
    loaded = [w for w in observed if w["background"]["generator_invoked"]]
    fields["fdb"] = all(w["fdb"]["zero_flood"] is True for w in loaded) if loaded else None
    fields["ac5"] = bool(index.get("restoration") and (index.get("console_lock_after") or {}).get("blocked") is False)
    return fields


class Jobs:
    def __init__(self, panels):
        self.panels = panels
        self.admission = Lock()
        self.current = None
        self.cancel = None
        self.worker = None
        self.closing = False

    def shutdown(self):
        with self.admission:
            self.closing = True
            thread = self.worker
            if self.cancel:
                self.cancel.set()
        if thread:
            thread.join()

    def lock_state(self, panel):
        state = stand_console.lock_status(panel, TERMINAL)
        if self.closing:
            return dict(state, blocked=True, reason="Служба панели завершает работу.")
        if self.current is not None:
            return dict(state, blocked=True, reason="Идёт прогон стенда.")
        for other in self.panels.values():
            if other is panel:
                continue
            row = other.scenario_runs.status()
            if row and row["status"] not in TERMINAL:
                return dict(state, blocked=True, scenario_active=True, reason="Идёт сценарий другого проекта.")
        return state

    @contextmanager
    def admission_check(self, panel):
        if not self.admission.acquire(blocking=False):
            raise stand_console.ConsoleLocked("Подготавливается запуск стенда.")
        try:
            state = self.lock_state(panel)
            if state["blocked"]:
                raise stand_console.ConsoleLocked(state["reason"])
            yield
        finally:
            self.admission.release()

    def legacy_start(self, panel, start):
        with self.admission_check(panel):
            return start()

    def preflight(self, panel):
        from matrix_runtime import preflight
        if panel.args.project not in TARGETS:
            state = self.lock_state(panel)
            project = panel.controller("", "GET", None)
            nodes = panel.controller("nodes", "GET", None) if project.get("status") == "opened" else []
            devices = [n for n in nodes if n.get("node_type") == "docker" and n.get("status") == "started"]
            return {"topology": "generic", "ready": False, "stationary_supported": False,
                    "stationary_reason": STATIONARY_UNSUPPORTED, "issues": [STATIONARY_UNSUPPORTED],
                    "event_ready": bool(devices) and not state["blocked"], "lock": state,
                    "project_open": project.get("status") == "opened", "running_devices": len(devices)}
        alias = TARGETS[panel.args.project][0]
        observed = preflight(alias)
        state = self.lock_state(panel)
        source = live_background.runtime(panel) if panel.args.project in observed.get("opened_projects", ()) or observed.get("ports_verified") else {}
        issues = [r["detail"] for r in observed.get("checks", ()) if not r["ok"]]
        if state["reason"]:
            issues.append(state["reason"])
        return dict(observed, stationary_supported=True, ready=bool(observed["passed"] and not state["blocked"]), lock=state, background=source,
                    ports_total=observed.get("ports_expected"), subscriptions_total=6,
                    confrev_ok=observed.get("confrev_mismatches")==0, issues=issues)

    def state(self, panel):
        root = panel.args.state / panel.args.project / "live-runs"
        saved = [json.loads(p.read_bytes()) for p in root.glob("*/job.json")]
        history = ScenarioHistory(panel.args.state, panel.args.project).list_runs()
        saved.extend(_event_row(panel, r) for r in history)
        recent = sorted(saved, key=lambda x:x["started_ns"], reverse=True)[:8]
        scenario = panel.scenario_runs.status()
        active = self.current or (_event_row(panel, scenario) if scenario and scenario["status"] not in TERMINAL else None)
        return {"active":active, "last":recent[0] if recent else None, "recent":recent, "lock":self.lock_state(panel)}

    def start(self, panel, body):
        require_stationary_project(panel.args.project)
        mode = body.get("mode")
        if mode == "trial":
            if set(body) != {"mode"}:
                raise ValueError("Пробный пуск использует сохранённый профиль bg-01.")
            spec = live_background.profile(panel)
            if not spec["rate_kbps"]:
                raise ValueError("Для пробного пуска выберите положительную скорость.")
        else:
            spec = plan(panel, body)
        with self.admission_check(panel):
            ident = uuid4().hex
            folder = panel.args.state / panel.args.project / "live-runs" / ident
            folder.mkdir(parents=True)
            data = {"id":ident,"mode":mode,"status":"starting","project":panel.args.project,
                    "topology":TARGETS[panel.args.project][0], "started_ns":time.time_ns(),
                    "levels":spec.get("levels"), "rate_kbps":spec.get("rate_kbps"),
                    "progress":{},"outcomes":{},"links":{}}
            write_json(folder/"job.json", data)
            write_json(folder/"request.json", spec)
            cancelled = Event()
            self.current, self.cancel = data, cancelled
            try:
                self.worker = Thread(target=self._worker, args=(panel,folder,spec,data,cancelled), name="GOOSE live")
                self.worker.start()
            except BaseException as exc:
                self.current, self.cancel, self.worker = None, None, None
                write_json(folder/"job.json", dict(data,status="failed",error=str(exc)))
                raise
            return data

    def stop(self, ident):
        with self.admission:
            if self.current is None or self.current["id"] != ident:
                raise LookupError("Активный прогон не найден.")
            self.cancel.set()
            return dict(self.current, stopping=True)

    def _worker(self, panel, folder, spec, job, cancelled):
        def update(**fields):
            nonlocal job
            job = dict(job, **fields)
            write_json(folder/"job.json", job)
            self.current = job

        def progress(observation):
            update(progress=observation)
        links = {}
        outcomes = {}
        error = None
        criteria = {}
        status = "failed"
        try:
            update(status="running")
            if job["mode"] == "trial":
                outcomes = live_background.trial(panel, folder, spec, cancelled, progress)
                status = "passed"
            else:
                from matrix_runner import execute_series
                execute_series(spec, folder, cancelled=cancelled, progress=progress)
                index = json.loads((folder/"matrix-index.json").read_bytes())
                if index["status"] not in ("pass","warn"):
                    raise ValueError(index.get("error") or "Серия не завершилась.")
                status = "passed" if index["status"] == "pass" else "warn"
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            if isinstance(exc, InterruptedError) and cancelled.is_set():
                status = "stopped"
        finally:
            try:
                if cancelled.is_set() and not error:
                    status = "stopped"
                base = "/goose-lab/panel/" + panel.args.project + "/live-runs/" + job["id"] + "/"
                files = sorted(folder.rglob("run.json"))
                if (folder/"matrix-index.json").exists():
                    index = json.loads((folder/"matrix-index.json").read_bytes())
                    criteria = window_criteria(files,index)
                    outcomes = {"windows_completed":len(index.get("windows", [])), "status":index.get("status")}
                    if status == "stopped" and not index.get("restoration"):
                        status = "failed"
                if files:
                    links["json"] = base+"json"
                links["report"] = base+"report"
                links["archive"] = base+"archive"
                full_result = index if (folder/"matrix-index.json").exists() else outcomes
                write_json(folder/"report.json", dict(job,status=status,error=error,outcomes=full_result,
                                                     criteria=criteria,links=links))
                completed = dict(job, status=status, error=error, outcomes=outcomes, criteria=criteria, links=links)
                write_json(folder/"job.json", completed)
                shutil.make_archive(str(folder), "zip", str(folder))
            except Exception as exc:
                status, error = "failed", str(exc)
            finally:
                with self.admission:
                    try:
                        write_json(folder/"job.json", dict(job,status=status,error=error,outcomes=outcomes,criteria=criteria,links=links))
                    finally:
                        self.current, self.cancel, self.worker = None, None, None

    @staticmethod
    def artifact(panel, identifier, kind):
        ident = UUID(identifier).hex
        folder = panel.args.state / panel.args.project / "live-runs" / ident
        if kind == "archive":
            path = folder.with_suffix(".zip")
        elif kind == "report":
            path = folder/"report.json"
        elif kind == "json":
            files = sorted(folder.rglob("run.json"))
            if not files:
                raise LookupError("Артефакт окна ещё не готов.")
            path = files[-1]
        else:
            raise LookupError("Неизвестный артефакт.")
        if not path.is_file():
            raise LookupError("Артефакт ещё не готов.")
        return path
