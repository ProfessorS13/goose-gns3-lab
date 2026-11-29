"""Run and record one project-scoped GOOSE scenario independently of the browser."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from hashlib import file_digest
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from lab_devices import write_json
from lab_metrics import VM_RESOURCES, VM_RESOURCE_SAMPLES, resource_summary, sample_vm_resources
from lab_ovs import read_bridge
from lab_qos import read_qos
from live_link_probe import remote_run
from ovs_profiles import effective, switch_snapshot
from reconcile_goose_capture import clock_snapshot
from run_scenario import Action, read_scenario
from scenario_delivery import CONFIG_EPOCHS, MANUAL_JOURNAL, WAIT_MS, delivery, read_manual_actions
from scenario_traffic import traffic_stream
from timed_scenario import analyze, deadline_verdict, request, resolve_project, runtime_config, stage, validate_deadlines


TERMINAL = {"completed", "failed", "cancelled"}
PASSIVE_NODES = {"cloud", "ethernet_hub", "ethernet_switch", "nat"}
WATCH_PLAN = """
from pathlib import Path
import sys
import time

path, run, timeout = sys.argv[1:]
prefix = f"detail=id={run} status="
deadline = time.monotonic() + float(timeout)
with Path(path).open(encoding="utf-8") as log:
    while time.monotonic() < deadline:
        offset = log.tell()
        line = log.readline()
        if line.endswith("\\n"):
            if line.startswith("event=TIMED_PLAN_FINISHED ") and prefix in line:
                print(line.split(prefix, 1)[1].split()[0])
                sys.exit(0)
        else:
            log.seek(offset)
            time.sleep(0.25)
sys.exit(1)
"""

COPY_LOG_SLICE = """
import os
import sys

path, offset = sys.argv[1], int(sys.argv[2])
with open(path, "rb") as log:
    end = os.fstat(log.fileno()).st_size
    if offset > end:
        sys.exit("Device log truncated during recording")
    if offset:
        log.seek(offset - 1)
        if log.read(1) != b"\\n":
            log.readline(end - offset)
    while log.tell() < end:
        line = log.readline(end - log.tell())
        if line.endswith(b"\\n"):
            sys.stdout.buffer.write(line)
"""


class ScenarioRuns:
    def __init__(self, panel):
        self.panel = panel
        self.root = panel.args.state / panel.args.project / "scenario-runs"
        self.latest = self.root / "latest.json"
        self.lock = Lock()
        self.cancelled = Event()
        self.manual_runtimes = {}
        current = self.status()
        if current and current["status"] not in TERMINAL:
            Thread(target=self.recover, args=(current,), daemon=True).start()

    def status(self, run=None):
        if run is None:
            if not self.latest.is_file():
                return None
            run = json.loads(self.latest.read_text(encoding="utf-8"))["id"]
        path = self.root / run / "status.json"
        if not path.is_file():
            raise LookupError("Прогон не найден.")
        return json.loads(path.read_text(encoding="utf-8"))

    def update(self, item, status, **details):
        item = dict(item, status=status, updated_ns=time.time_ns(), **details)
        write_json(self.root / item["id"] / "status.json", item)
        return item

    def begin(self, scenario, traffic=None, *, preparation=None, deadlines=None):
        with self.lock:
            current = self.status()
            if current and current["status"] not in TERMINAL:
                raise ValueError("В этом проекте уже выполняется прогон.")
            manual = scenario is None
            deadlines = None if manual else validate_deadlines(deadlines)
            if manual and not self.probes(self.panel.request("nodes")):
                raise ValueError("Запустите хотя бы одно GOOSE-устройство на схеме.")
            run = uuid4().hex
            folder = self.root / run
            folder.mkdir(parents=True)
            if not manual:
                write_json(folder / "scenario.json", scenario["scenario"])
                (folder / "scenario.goose").write_text(scenario["script"], encoding="utf-8")
            if preparation is not None:
                write_json(folder / "preflight.json", preparation)
            item = self.update({"id": run, "scenario": "Ручная запись" if manual else scenario["scenario"]["name"],
                                "mode": "manual" if manual else "scenario",
                                "project": self.panel.args.project, "started_ns": time.time_ns(),
                                "traffic": traffic, "deadlines": deadlines}, "starting")
            write_json(self.latest, {"id": run})
            self.cancelled = Event()
            Thread(target=self.run, args=(item, self.cancelled), daemon=True).start()
            return item

    def begin_manual(self, body):
        if body:
            raise ValueError("Ручная запись использует текущие настройки проекта.")
        return self.begin(None)

    def manual_actions(self, run):
        item = self.status(run)
        rows = read_manual_actions(self.root / run / MANUAL_JOURNAL)
        return {"actions": rows[-200:] if rows is not None else None,
                "total": len(rows or ()), "start_ns": item.get("capture_start_ns")}

    def manual_action(self, kind, node, action):
        with self.lock:
            item = self.status()
            if not item or item["status"] in TERMINAL:
                return action(None)
            if item.get("mode") != "manual" or item["status"] != "running" or self.cancelled.is_set():
                raise ValueError("Изменение доступно во время активной ручной записи или после завершения прогона.")
            path = self.root / item["id"] / MANUAL_JOURNAL
            event = {"kind": kind, "node": node, "requested_ns": time.time_ns(), "status": "uncertain"}
            if kind == "config":
                event["_expected_runtimes"] = self.manual_runtimes
            # Open before touching the device so a missing journal prevents the command.
            with path.open("a", encoding="utf-8") as output:
                try:
                    result = action(event)
                    if isinstance(result, dict) and result.get("error"):
                        event.update(status="rejected", error=result["error"])
                    else:
                        event["status"] = "applied" if event.get("changes") else "no_change"
                        if updates := event.pop("_runtime_updates", None):
                            transition = {"start_ns": event["transition_start_ns"], "end_ns": time.time_ns(),
                                          "updates": updates}
                            with path.with_name(CONFIG_EPOCHS).open("a", encoding="utf-8") as snapshots:
                                snapshots.write(json.dumps(transition, ensure_ascii=False, allow_nan=False) + "\n")
                            self.manual_runtimes.update({node: update["target"] for node, update in updates.items()})
                    return result
                except (ValueError, LookupError) as failure:
                    event.update(status="uncertain" if event.get("runtime_touched") else "rejected",
                                 error=str(failure))
                    raise
                except (OSError, subprocess.SubprocessError):
                    event.update(status="uncertain", error="Служба не подтвердила результат команды.")
                    raise
                finally:
                    event.pop("_expected_runtimes", None)
                    event.pop("_runtime_updates", None)
                    event["reported_ns"] = time.time_ns()
                    event["reported_monotonic_ns"] = time.monotonic_ns()
                    event["at_ms"] = (event["reported_ns"] - item["capture_start_ns"]) / 1_000_000
                    output.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
                    output.flush()
                    try:
                        self.panel.metric_history.mark(item["id"], event)
                    except (OSError, sqlite3.Error) as error:
                        logging.warning("manual graph marker %s: %s", item["id"], error)

    def stop(self, run):
        with self.lock:
            item = self.status()
            if not item or item["id"] != run or item["status"] in TERMINAL:
                raise ValueError("Этот прогон уже завершён.")
            if item["status"] in {"recording", "stopping", "analyzing"}:
                raise ValueError("Исполнение закончено. Приложение сохраняет результаты.")
            if item.get("mode") == "manual" and item["status"] != "running":
                raise ValueError("Дождитесь начала записи.")
            self.cancelled.set()
            return item

    def stop_nodes(self):
        def active_nodes():
            return any(node["status"] != "stopped" and node["node_type"] not in PASSIVE_NODES
                       for node in self.panel.request("nodes"))

        if not active_nodes():
            return
        self.panel.controller("nodes/stop", "POST", {})
        deadline = time.monotonic() + 30
        while active_nodes():
            if time.monotonic() >= deadline:
                raise ValueError("GNS3 не подтвердил остановку всех узлов.")
            time.sleep(0.5)

    def recover(self, current):
        if current.get("mode") == "manual":
            (self.root / current["id"] / ".end-capture").touch()
            self.finalize(current, "failed", "Служба записи перезапустилась. Целостность захвата не подтверждена.")
            return
        try:
            self.stop_nodes()
            error = "Панель перезапустилась. Узлы остановлены."
        except Exception as failure:
            error = f"Панель перезапустилась. Остановка узлов не подтверждена: {failure}"
        self.finalize(current, "failed", error)

    @staticmethod
    def check_cancelled(cancelled):
        if cancelled.is_set():
            raise ValueError("Прогон остановлен оператором.")

    def probes(self, nodes):
        registered = self.panel.enroll(nodes)
        result = []
        for node in nodes:
            if node["node_type"] == "docker" and node["status"] == "started":
                try:
                    config = self.panel.device_config(node["name"], node["node_id"], registered=registered)
                except LookupError:
                    continue
                if config["publications"] or config["subscriptions"]:
                    result.append(Action(0, node["node_id"], "", ()))
        return result

    def ready(self, cancelled, manual=False):
        deadline = time.monotonic() + 60
        while True:
            self.check_cancelled(cancelled)
            nodes = self.panel.request("nodes")
            try:
                if not manual and any(node["status"] != "started" and node["node_type"] not in PASSIVE_NODES for node in nodes):
                    raise ValueError("GNS3 ещё запускает узлы.")
                probes = self.probes(nodes)
                if not probes:
                    raise ValueError("В проекте нет работающих GOOSE-устройств.")
                return resolve_project(self.panel.args.gns3, self.panel.args.project, probes)[2]
            except (OSError, ValueError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                cancelled.wait(1)

    @contextmanager
    def capture(self, folder, cancelled):
        nodes = self.panel.request("nodes")
        taps = sorted(set(self.panel.switch_mappings(nodes).values()))
        if not taps:
            raise ValueError("В проекте нет TAP-портов коммутатора OVS.")
        flag = folder / ".end-capture"
        log = folder / "capture-clock.jsonl"
        command = ["sudo", "-n", "/usr/bin/python3", "-I", "-B",
                   str(self.panel.args.root / "tools/capture_goose_taps.py"), self.panel.args.bridge,
                   *taps, "--stop-file", str(flag), "--clock-metadata"]
        with (folder / "capture.pcapng").open("wb") as output, log.open("wb") as events:
            with subprocess.Popen(command, stdout=output, stderr=events) as process:
                try:
                    deadline = time.monotonic() + 12
                    while b'"capture_batch"' not in log.read_bytes():
                        self.check_cancelled(cancelled)
                        if process.poll() is not None or time.monotonic() >= deadline:
                            raise ValueError("Захват OVS не подтвердил готовность.")
                        cancelled.wait(0.2)
                    yield process
                finally:
                    flag.touch()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        raise ValueError("Захват OVS не смог завершить PCAPNG.")
                if process.returncode or b'"capture_finished"' not in log.read_bytes():
                    raise ValueError("Захват OVS завершился с ошибкой.")
                final = json.loads(log.read_bytes().splitlines()[-1])
                if any(final["dropped"]):
                    raise ValueError("В захвате обнаружены потери. Прогон сохранён как неполный.")

    @staticmethod
    def snapshot(folder, targets):
        def device(node, target):
            config = runtime_config(target)
            write_json(folder / f"{node}.config.json", config)
            device = config["device"]["device_id"]
            experiment = config["experiment"]["experiment_id"]
            pid = target["run"].split("-")[1]
            container = target["container"]
            nic = json.loads(remote_run(["docker", "exec", container, "ip", "-j", "link", "show",
                                         "dev", config["device"]["interface"]]))[0]
            return dict(target, log=f"/opt/goose-device/artifacts/logs/{experiment}/{device}/{target['run']}.log",
                        mac=nic.get("address"), interface=config["device"]["interface"],
                        image_id=remote_run(["docker", "inspect", "-f", "{{.Image}}", container]).strip(),
                        binary_sha256=remote_run(["docker", "exec", container, "sha256sum", f"/proc/{pid}/exe"]).split()[0])
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            pending = {node: pool.submit(device, node, target) for node, target in targets.items()}
            manifests = {node: future.result() for node, future in pending.items()}
        write_json(folder / "devices.json", manifests)
        return manifests

    @staticmethod
    def collect(folder, manifests):
        def copy(node, target):
            path = folder / f"{node}.log"
            if "log_offset" in target:
                with path.open("wb") as output:
                    subprocess.run(["docker", "exec", target["container"], "python3", "-c", COPY_LOG_SLICE,
                                    target["log"], str(target["log_offset"])],
                                   check=True, stdout=output, stderr=subprocess.PIPE, timeout=30)
            else:
                subprocess.run(["docker", "cp", f"{target['container']}:{target['log']}", str(path)],
                               check=True, capture_output=True, timeout=10)
            return path
        with ThreadPoolExecutor(max_workers=max(1, min(16, len(manifests)))) as pool:
            pending = {node: pool.submit(copy, node, target) for node, target in manifests.items()}
            return {node: future.result() for node, future in pending.items()}

    def clock_targets(self, devices):
        nodes = self.panel.request("nodes")
        links = self.panel.request("links")
        mappings = self.panel.switch_mappings(nodes)
        clocks = {}
        for node, target in devices.items():
            tap = self.panel.tap_for(node, links, mappings)
            if tap:
                clocks[tap] = target["container"]
        return clocks

    def wait_execution(self, plan, devices, end_ns, capture, cancelled):
        source = (self.panel.args.root / "tools/device_control_client.py").read_text(encoding="utf-8")
        pending = {}
        missing = False
        deadline = end_ns + 6_000_000_000
        try:
            for node, target in devices.items():
                wait_seconds = max(1, (deadline - time.monotonic_ns()) / 1e9)
                pending[node] = subprocess.Popen(["docker", "exec", target["container"], "python3", "-c",
                                                  WATCH_PLAN, target["log"], plan, str(wait_seconds)],
                                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            while pending or missing:
                self.check_cancelled(cancelled)
                if capture.poll() is not None:
                    raise ValueError("Захват OVS прервался во время прогона.")
                if time.monotonic_ns() >= deadline:
                    # The saved device logs remain the authority on execution outcome.
                    break
                for node, watcher in list(pending.items()):
                    if watcher.poll() is None:
                        continue
                    result, _ = watcher.communicate()
                    del pending[node]
                    if watcher.returncode or not result.strip():
                        missing = True
                    elif result.strip() != "completed":
                        raise ValueError(f"{devices[node]['name']}: устройство отклонило действие сценария.")
                cancelled.wait(0.25)
        except Exception:
            with ThreadPoolExecutor(max_workers=min(16, len(devices))) as pool:
                futures = [pool.submit(request, source, target, {"action": "cancel", "id": plan})
                           for target in devices.values()]
                for future in futures:
                    try:
                        future.result()
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
            raise
        finally:
            for watcher in pending.values():
                if watcher.poll() is None:
                    watcher.kill()
                watcher.communicate()

    def run(self, item, cancelled):
        folder = self.root / item["id"]
        error = None
        status = "failed"
        devices = {}
        armed = {}
        clock_targets = {}
        project_listener = ExitStack()
        sampling_stop = Event()
        sampler = None
        resource_sampler = Thread(target=sample_vm_resources, args=(folder / VM_RESOURCE_SAMPLES, sampling_stop),
                                  daemon=True)
        resource_sampler.start()
        engaged = False
        manual = item.get("mode") == "manual"
        try:
            self.check_cancelled(cancelled)
            base = f"{self.panel.args.gns3}/v2/projects/{self.panel.args.project}"
            stream = project_listener.enter_context(urlopen(f"{base}/notifications", timeout=10))
            if not stream.readline(65536):
                raise ValueError("GNS3 не подтвердил подписку на уведомления проекта.")
            if self.panel.controller("", "GET", None)["status"] != "opened":
                self.panel.controller("open", "POST", {})
            if not manual:
                engaged = True
                self.stop_nodes()
                self.check_cancelled(cancelled)
                self.panel.controller("nodes/start", "POST", {})
            ready = self.ready(cancelled, manual)
            devices = self.snapshot(folder, ready)
            nodes = self.panel.request("nodes")
            mappings = self.panel.switch_mappings(nodes)
            links = self.panel.request("links")
            topology = {
                "project_id": self.panel.args.project,
                "nodes": [{key: node[key] for key in ("node_id", "name", "node_type", "x", "y")} for node in nodes],
                "links": [{"link_id": link["link_id"], "nodes": link["nodes"],
                           "tap": self.panel.switch_end(link, mappings)[1]} for link in links],
            }
            write_json(folder / "topology.json", topology)
            write_json(folder / "ovs.json", asdict(read_bridge(self.panel.args.bridge)))
            self.snapshot_qos(folder / "qos-before.json", item)
            delays = self.panel.artificial_delays()
            write_json(folder / "delay-check.json", {"before": delays})
            if delays:
                raise ValueError("При запуске обнаружена добавленная задержка: " + ", ".join(delays))
            clock_targets = self.clock_targets(devices)
            write_json(folder / "clock-before.json", clock_snapshot(clock_targets))
            if manual:
                if not clock_targets:
                    raise ValueError("У работающих GOOSE-устройств нет подтверждённой привязки к TAP.")
                write_json(folder / "continuity.json", {"error": "Непрерывность ручной записи не подтверждена."})
                for device in devices.values():
                    device["log_offset"] = int(remote_run(["docker", "exec", device["container"], "stat", "-c", "%s",
                                                           device["log"]]))
                write_json(folder / "devices.json", devices)
                (folder / MANUAL_JOURNAL).touch()
                (folder / CONFIG_EPOCHS).touch()
                self.manual_runtimes = dict(ready)
            self.update(item, "preparing")
            with self.capture(folder, cancelled) as capture, traffic_stream(
                    folder, item.get("traffic"), devices, clock_targets, cancelled):
                sampler = Thread(target=self.panel.record_run_rates, args=(sampling_stop, topology["links"]), daemon=True)
                sampler.start()
                if manual:
                    with (folder / "capture-clock.jsonl").open(encoding="utf-8") as clock:
                        first_batch = next(row for line in clock
                                           if (row := json.loads(line)).get("event") == "capture_batch")
                    item = self.update(item, "running", capture_start_ns=first_batch["start_ns"])
                    try:
                        while not cancelled.wait(0.25):
                            if capture.poll() is not None:
                                raise ValueError("Захват OVS прервался во время записи.")
                    finally:
                        with self.lock:
                            item = self.update(item, "recording")
                else:
                    scenario = folder / "scenario.json"
                    _, _, actions = read_scenario(scenario, allow_names=True)
                    resolved = resolve_project(self.panel.args.gns3, self.panel.args.project, actions)
                    armed = resolved[2]
                    if any(devices[node]["run"] != target["run"] for node, target in armed.items()):
                        raise ValueError("Устройство перезапустилось после снимка конфигурации.")
                    opts = SimpleNamespace(scenario=scenario, project=self.panel.args.project,
                                           check_targets=False, journal=folder / "plan.jsonl", lead_ms=15000)
                    plan, start, _ = stage(opts, resolved=resolved, cancelled=cancelled)
                    self.update(item, "running")
                    self.wait_execution(plan, {node: devices[node] for node in armed},
                                        start + actions[-1].at_ms * 1_000_000, capture, cancelled)
                    cancelled.wait(1)
                    self.check_cancelled(cancelled)
            sampling_stop.set()
            write_json(folder / "clock-after.json", clock_snapshot(clock_targets))
            if manual:
                changes = read_manual_actions(folder / MANUAL_JOURNAL)
                touched = [row for row in changes if row.get("runtime_touched")]
                epochs = read_manual_actions(folder / CONFIG_EPOCHS)
                continuity = "Состав, подключения или запуски GOOSE-устройств изменились во время записи."
                write_json(folder / "continuity.json", {"error": continuity})
                current = self.probes(self.panel.request("nodes"))
                final_runtimes = {node: target for node, target in self.manual_runtimes.items() if target["run"]}
                resolved_runtimes = resolve_project(self.panel.args.gns3, self.panel.args.project, current)[2] if current else {}
                if self.clock_targets(devices) != clock_targets or resolved_runtimes != final_runtimes:
                    raise ValueError(continuity)
                if len(touched) != len(epochs) or any(row["status"] != "applied" for row in touched):
                    write_json(folder / "continuity.json", {
                        "config_changed": True,
                        "error": "Одна или несколько смен конфигурации не подтверждены."
                    })
                else:
                    write_json(folder / "continuity.json", {"error": None})
            delays = self.panel.artificial_delays()
            write_json(folder / "delay-check.json", {"before": [], "after": delays})
            if delays:
                raise ValueError("После захвата обнаружена добавленная задержка: " + ", ".join(delays))
            status = "completed"
        except Exception as failure:
            status = "cancelled" if not manual and cancelled.is_set() else "failed"
            error = str(failure)
            if isinstance(failure, HTTPError):
                try:
                    payload = json.loads(failure.read(4096))
                    error = f"GNS3 HTTP {failure.code} · {payload['message']}"
                except (OSError, KeyError, TypeError, ValueError):
                    pass
            logging.warning("scenario run %s: %s", item["id"], error)
        finally:
            sampling_stop.set()
            if sampler is not None:
                sampler.join(timeout=7)
            resource_sampler.join(timeout=2)
            try:
                if resources := resource_summary(folder / VM_RESOURCE_SAMPLES):
                    write_json(folder / VM_RESOURCES, resources)
            except (OSError, ValueError, KeyError) as failure:
                logging.warning("VM resource summary %s: %s", item["id"], failure)
            if (folder / "qos-before.json").is_file():
                self.snapshot_qos(folder / "qos-after.json", item)
            capture_log = folder / "capture-clock.jsonl"
            if capture_log.is_file() and not (folder / "clock-after.json").is_file():
                try:
                    if b'"capture_finished"' in capture_log.read_bytes():
                        write_json(folder / "clock-after.json", clock_snapshot(clock_targets))
                except (OSError, ValueError, subprocess.SubprocessError) as failure:
                    logging.warning("scenario final clock %s: %s", item["id"], failure)
            try:
                self.update(item, "recording")
                logs = self.collect(folder, devices)
                if manual:
                    self.collect(folder, {
                        f"{node}.{update['target']['run']}": dict(update["target"], log=update["log"], log_offset=0)
                        for epoch in read_manual_actions(folder / CONFIG_EPOCHS) or ()
                        for node, update in epoch["updates"].items() if update["target"]["run"]
                    })
                if armed and (folder / "plan.jsonl").is_file():
                    report = analyze(folder / "plan.jsonl", {node: logs[node] for node in armed})
                    verdict = deadline_verdict(report, item["deadlines"])
                    report.update(deadlines=item["deadlines"], deadline_result=verdict)
                    write_json(folder / "timing.json", report)
                    item["deadline_result"] = verdict
            except Exception as failure:
                error = f"{error} / {failure}" if error else str(failure)
                if status == "completed":
                    status = "failed"
            try:
                if engaged:
                    self.update(item, "stopping")
                    self.stop_nodes()
            except Exception as failure:
                error = f"{error} / {failure}" if error else str(failure)
                status = "failed"
            finally:
                project_listener.close()
            if (folder / "capture.pcapng").is_file():
                try:
                    self.update(item, "analyzing")
                    write_json(folder / "delivery.json", delivery(folder, item["id"]))
                except (AttributeError, KeyError, OSError, TypeError, ValueError) as failure:
                    logging.warning("scenario delivery %s: %s", item["id"], failure)
            self.finalize(item, status, error)

    def snapshot_qos(self, path, item):
        try:
            bridge = self.panel.args.bridge
            qos = read_qos(bridge, counters=True).public
            write_json(path, qos)
            conditions = {"delivery_wait_ms": effective(WAIT_MS, "lab_assumption")}
            for key in ("traffic", "deadlines"):
                if item.get(key) is not None:
                    conditions[key] = effective(item[key], "scenario_configuration")
            write_json(path.with_name(path.name.replace("qos-", "switch-model-")),
                       switch_snapshot(bridge, qos, conditions))
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            logging.warning("scenario QoS snapshot %s: %s", path.name, error)

    def finalize(self, item, status, error):
        if item.get("mode") == "scenario":
            item = dict(item)
            item.setdefault("deadline_result", {"status": "unverified", "violations": []})
            if status == "completed" and item["deadline_result"]["status"] != "verified":
                status = "failed"
                error = ("Превышены заданные пределы жёсткого реального времени."
                         if item["deadline_result"]["status"] == "violated"
                         else "Сроки сценария не подтверждены журналами исполнения.")
        folder = self.root / item["id"]
        archive = self.root / (item["id"] + ".zip")
        temporary = archive.with_suffix(".zip.tmp")
        result = dict(item, status=status, error=error, updated_ns=time.time_ns(), archive=True)
        try:
            files = sorted(path for path in folder.iterdir() if not path.name.startswith(".") and
                           path.name not in {"manifest.json", "status.json"})
            hashes = []
            for path in files:
                with path.open("rb") as data:
                    hashes.append({"file": path.name, "bytes": path.stat().st_size,
                                   "sha256": file_digest(data, "sha256").hexdigest()})
            write_json(folder / "manifest.json", dict(result, format="goose-scenario-run/v1", files=hashes))
            with ZipFile(temporary, "w", ZIP_DEFLATED) as package:
                for path in [*files, folder / "manifest.json"]:
                    package.write(path, path.name)
            temporary.replace(archive)
        except (OSError, ValueError) as failure:
            result.update(status="failed", error=f"Архив не сформирован: {failure}", archive=False)
        finally:
            temporary.unlink(missing_ok=True)
        write_json(folder / "status.json", result)
