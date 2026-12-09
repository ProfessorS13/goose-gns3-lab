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
import tempfile
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from capture_goose_taps import TICK_S
from background_node import STAR, CASCADE
from compact_run import export_compact
from gns3_autostart import load_config as autostart_config, reconcile_devices
from lab_devices import write_json
from lab_metrics import VM_RESOURCES, VM_RESOURCE_SAMPLES, resource_summary, sample_vm_resources
from lab_ovs import bridge_lock
from lab_qos import read_qos, require_verified
from live_link_probe import remote_run
from manual_run_artifact import publish_replay, write_manual_run
from nps_cascade_transit import visual_ports
from ovs_profiles import effective, switch_snapshot
from project_isolation import run_guard
from reconcile_goose_capture import clock_snapshot, monotonic_offset
from run_scenario import Action, EVENT_WINDOW, read_scenario, scenario_window
from scenario_delivery import CONFIG_EPOCHS, MANUAL_JOURNAL, TRAFFIC_PHASES, WAIT_MS, delivery, read_manual_actions
from mandatory_checks import mandatory_checks
from scenario_traffic import traffic_stream, validate_traffic
from timed_scenario import analyze, deadline_verdict, request, resolve_project, runtime_config, stage, validate_deadlines


TERMINAL = {"completed", "failed", "cancelled"}
PASSIVE_NODES = {"cloud", "ethernet_hub", "ethernet_switch", "nat"}
WATCH_PLAN = """
from pathlib import Path
import json
import sys
import time

path, plan_id, run, timeout, expected_json = sys.argv[1:]
expected = json.loads(expected_json)
seen = 0
valid = True
last_applied = last_decision = None
deadline = time.monotonic() + float(timeout)
with Path(path).open(encoding="utf-8") as log:
    while time.monotonic() < deadline:
        offset = log.tell()
        line = log.readline()
        if not line.endswith("\\n"):
            log.seek(offset)
            time.sleep(0.25)
            continue
        if not line.startswith(("event=TIMED_ACTION ", "event=TIMED_PLAN_FINISHED ")):
            continue
        head, _, detail = line.partition(" detail=")
        if not detail.startswith(f"id={plan_id} "):
            continue
        fields = dict(token.split("=", 1) for token in head.split())
        data = dict(token.split("=", 1) for token in detail.split())
        if fields.get("run") != run or fields.get("detail_truncated") != "0":
            valid = False
        if fields["event"] == "TIMED_PLAN_FINISHED":
            valid = valid and int(data["total"]) == int(data["processed"]) == seen == len(expected)
            print(json.dumps(dict(status=data["status"], verified=valid,
                                  last_applied=last_applied, last_decision=last_decision)))
            sys.exit(0)
        seen += 1
        step, due, decision = (int(data[k]) for k in ("step", "deadline_ns", "decision_ns"))
        if step != seen or seen > len(expected) or expected[seen-1] != [fields.get("stream"), due] or decision < due:
            valid = False
        if last_decision is None or decision > last_decision[0]:
            last_decision = [decision, step]
        if data["status"] == "applied":
            before, after = int(data["apply_before_ns"]), int(data["apply_after_ns"])
            if not decision <= before <= after:
                valid = False
            if last_applied is None or after > last_applied[0]:
                last_applied = [after, step]
        elif data["status"] != "no_change":
            valid = False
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
        self.console_poll_lock = Lock()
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

    def begin(self, scenario, traffic=None, *, validate=None, prepare=None, deadlines=None):
        if traffic is not None:
            traffic = validate_traffic(traffic, project=self.panel.args.project)
        if not self.lock.acquire(blocking=False):
            raise ValueError("Уже выполняется операция записи в этом проекте.")
        try:
            current = self.status()
            if current and current["status"] not in TERMINAL:
                raise ValueError("В этом проекте уже выполняется прогон.")
            manual = scenario is None
            deadlines = None if manual else validate_deadlines(deadlines)
            run = uuid4().hex
            folder = self.root / run
            folder.mkdir(parents=True)
            item = self.update({"id": run, "scenario": "Ручная запись" if manual else scenario["scenario"]["name"],
                                "mode": "manual" if manual else "scenario", "project": self.panel.args.project,
                                "started_ns": time.time_ns(), "traffic": traffic, "deadlines": deadlines,
                                "scenario_source": None, "project_isolation": True}, "starting")
            # A console read in flight finishes before the new run becomes visible.
            with self.console_poll_lock:
                write_json(self.latest, {"id": run})
            try:
                return self.start_worker(item, folder, scenario, validate, prepare)
            except Exception as failure:
                self.finalize(item, "failed", str(failure))
                raise
        finally:
            self.lock.release()

    def start_worker(self, item, folder, scenario, validate, prepare):
        with ExitStack() as pending:
            guard = pending.enter_context(run_guard(self.panel.args.project, folder, gns3=self.panel.args.gns3))
            if validate:
                scenario = validate()
            nodes = self.panel.request("nodes")
            if scenario is None and not self.probes(nodes):
                raise ValueError("Запустите хотя бы одно GOOSE-устройство на схеме.")
            bridges = self.panel.scenario_bridges(nodes)
            # The NPS measurement guard already holds the audited bridge locks.
            for bridge in sorted(set(bridges) - guard.qos_bridges):
                pending.enter_context(bridge_lock(bridge))
            if prepare:
                preparation = prepare()
            else:
                preparation = None
                for bridge in bridges:
                    require_verified(read_qos(bridge, counters=True).public)
            source_file = None
            if scenario is not None:
                document = scenario["scenario"]
                actions = document["actions"]
                item["window"] = dict(scenario_window(document), measure_s=actions[-1]["at_ms"] / 1000 if actions else 0)
                write_json(folder / "scenario.json", scenario["scenario"])
                source = scenario.get("source")
                if source and source["format"] == "json":
                    source_file = "scenario-source.json"
                    (folder / source_file).write_bytes(source["content"].encode("utf-8"))
                else:
                    source_file = "scenario.goose"
                script = source["content"] if source and source["format"] == "goose" else scenario["script"]
                (folder / "scenario.goose").write_bytes(script.encode("utf-8"))
                write_json(folder / TRAFFIC_PHASES, self.new_traffic_phases(item["window"]))
            else:
                item["window"] = dict(EVENT_WINDOW)
            if preparation is not None:
                write_json(folder / "preflight.json", preparation)
            item = self.update(item, "starting", scenario_source=source_file)
            self.cancelled = Event()
            lease = pending.pop_all()
            try:
                Thread(target=self.run_locked, args=(item, self.cancelled, lease, bridges, guard), daemon=True).start()
            except BaseException:
                lease.close()
                raise
            return item

    def run_locked(self, item, cancelled, lease, bridges, guard):
        status, error = "failed", None
        published = False
        handled_error = None

        def finish(postflight_error):
            nonlocal published, handled_error, status, error
            handled_error = postflight_error
            if postflight_error is not None:
                status = "failed"
                error = f"{error} / {postflight_error}" if error else str(postflight_error)
            self.finalize(item, status, error)
            published = True

        try:
            with lease:
                if item.get("mode") == "manual":
                    guard.on_postflight = finish
                item, status, error = self.run(item, cancelled, bridges, guard)
        except Exception as failure:
            if published and handled_error is failure:
                return
            if published:
                # Restoration of polling itself failed after the postflight and ZIP.
                # Keep the original result, then publish the terminal failure explicitly.
                path = self.root / item["id"] / "run.json"
                if path.exists():
                    path.replace(path.with_name("run-before-release.json"))
            finish(failure)
        else:
            if not published:
                finish(None)

    def begin_manual(self, body):
        if body:
            raise ValueError("Ручная запись использует текущие настройки проекта.")
        return self.begin(None)

    def manual_actions(self, run):
        item = self.status(run)
        rows = read_manual_actions(self.root / run / MANUAL_JOURNAL)
        start = item.get("measure_start_mono_ns")
        end = item.get("measure_end_mono_ns", time.monotonic_ns())
        return {"actions": rows[-200:] if rows is not None else None,
                "total": len(rows or ()), "start_ns": item.get("measure_start_realtime_ns", item.get("capture_start_ns")),
                "server_now_ns": time.time_ns(), "elapsed_ms": None if start is None else (end-start) // 1_000_000}

    def manual_action(self, kind, node, action, *, authorize=None):
        with self.lock, ExitStack() as access:
            item = self.status()
            if authorize is not None:
                access.enter_context(authorize(item))
            if not item or item["status"] in TERMINAL:
                return action(None)
            if item.get("mode") != "manual" or item["status"] != "running" or self.cancelled.is_set():
                raise ValueError("Изменение доступно во время активной ручной записи или после завершения прогона.")
            path = self.root / item["id"] / MANUAL_JOURNAL
            event = {"kind": kind, "node": node, "node_id": node, "requested_ns": time.time_ns(), "status": "uncertain"}
            if kind == "config" or authorize is not None:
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
                    if "measure_start_mono_ns" in item:
                        elapsed = event["reported_monotonic_ns"] - item["measure_start_mono_ns"]
                    else:
                        elapsed = event["reported_ns"] - item["capture_start_ns"]
                    event.update(at_ms=elapsed / 1_000_000, t_ms=elapsed // 1_000_000)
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
            if item.get("mode") == "manual":
                item = self.update(item, "recording", phase="rx_tail", measure_end_mono_ns=time.monotonic_ns(),
                                   measure_end_realtime_ns=time.time_ns())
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
        folder = self.root / current["id"]
        (folder / ".end-capture").touch()
        if current.get("project_isolation"):
            for phase in ("before", "after"):
                path = folder / f"project-isolation-{phase}.json"
                if not path.exists():
                    write_json(path, {"project": self.panel.args.project, "phase": phase, "status": "unverified",
                                      "error": "Служба перезапустилась до сохранения наблюдения."})
        if current.get("mode") == "manual":
            self.finalize(current, "failed", "Служба записи перезапустилась. Целостность захвата не подтверждена.")
            return
        if (tail := current.get("capture_tail")) and tail["status"] == "recording":
            tail["status"] = "interrupted"
        if (folder / TRAFFIC_PHASES).is_file():
            phases = current.get("traffic_phases") or self.new_traffic_phases(current.get("window", EVENT_WINDOW))
            phases["status"] = "interrupted"
            write_json(folder / TRAFFIC_PHASES, phases)
            current["traffic_phases"] = phases
        try:
            # A different project's run may already own the VM after this process restarted.
            with tempfile.TemporaryDirectory(prefix=".recovery-", dir=folder) as temp:
                try:
                    with run_guard(self.panel.args.project, Path(temp), gns3=self.panel.args.gns3,
                                   switch=False, qos_panel=None):
                        self.stop_nodes()
                finally:
                    for snapshot in Path(temp).glob("project-isolation-*.json"):
                        snapshot.replace(folder / ("recovery-" + snapshot.name))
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
        args = self.panel.args
        if not manual:
            project, baseline = autostart_config(args.autostart_config or args.root / "configs/gns3-autostart.json")
            if project != args.project:
                raise ValueError("Профиль запуска устройств относится к другому проекту.")
            binary = args.runtime_binary or args.root / "runtime/goose-device-live.2"
            checks, missing, recoveries, running = {}, {}, {}, {}
        while True:
            self.check_cancelled(cancelled)
            nodes = self.panel.request("nodes")
            try:
                if not manual and any(node["status"] != "started" and node["node_type"] not in PASSIVE_NODES for node in nodes):
                    raise ValueError("GNS3 ещё запускает узлы.")
                probes = self.probes(nodes)
                if not probes:
                    raise ValueError("В проекте нет работающих GOOSE-устройств.")
                if not manual:
                    reconcile_devices(f"{args.gns3.rstrip('/')}/v2/projects/{project}", project, baseline,
                                      nodes, args.state, binary, checks, missing, recoveries, running)
                return resolve_project(self.panel.args.gns3, self.panel.args.project, probes)[2]
            except (OSError, ValueError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                cancelled.wait(1)

    @contextmanager
    def capture(self, folder, cancelled, taps, bridges):
        if not taps:
            raise ValueError("В проекте нет TAP-портов коммутатора OVS.")
        flag = folder / ".end-capture"
        log = folder / "capture-clock.jsonl"
        command = ["sudo", "-n", "/usr/bin/python3", "-I", "-B",
                   str(self.panel.args.root / "tools/capture_goose_taps.py"), self.panel.args.bridge,
                   *taps, "--stop-file", str(flag), "--clock-metadata"]
        if len(bridges) > 1:
            command.extend(("--project", self.panel.args.project))
            for bridge, node in bridges.items():
                if bridge != self.panel.args.bridge:
                    command.extend(("--additional-bridge", bridge, node))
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
                        binary_sha256=remote_run(["docker", "exec", container, "sha256sum", f"/proc/{pid}/exe"],
                                                 timeout=30).split()[0])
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

    @staticmethod
    def counter_snapshot(read):
        snapshot = {"taps": {}}
        try:
            snapshot["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            snapshot["boot_id"] = None
        wall_start = time.time_ns()
        mono_start = time.monotonic_ns()
        try:
            snapshot["taps"] = read()
        except (KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
            snapshot.update(error=str(error), taps={})
        snapshot["monotonic_ns"] = [mono_start, time.monotonic_ns()]
        snapshot["observed_ns"] = [wall_start, time.time_ns()]
        return snapshot

    def tap_counters(self, taps):
        def read():
            result = {}
            for row in json.loads(remote_run(["ip", "-j", "-s", "link", "show"])):
                name = row["ifname"]
                if name in taps:
                    stats = row.get("stats64") or row.get("stats", {})
                    counters = {"ifindex": row["ifindex"]}
                    for direction in ("rx", "tx"):
                        values = stats.get(direction, {})
                        for field in ("bytes", "packets", "dropped"):
                            counters[f"{direction}_{field}"] = values.get(field)
                    result[name] = counters
            return result

        return self.counter_snapshot(read)

    def boundary_counters(self, folder, subject, taps):
        def read_qdiscs():
            result = {}
            for row in json.loads(remote_run(["tc", "-s", "-j", "qdisc", "show"])):
                if row.get("dev") in taps:
                    result.setdefault(row["dev"], []).append(row)
            return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            tc = pool.submit(self.counter_snapshot, read_qdiscs)
            tap = self.tap_counters(taps)
        write_json(folder / f"qos-{subject}-end.json", tc.result())
        return tap

    @staticmethod
    def new_traffic_phases(window):
        return {"format": "goose-traffic-phases/v1", "status": "unverified", "window": dict(window),
                "capture_tail_requested_ms": round(window["rx_tail_s"] * 1000)}

    def publication_targets(self, folder, devices):
        source = (self.panel.args.root / "tools/device_control_client.py").read_text(encoding="utf-8")

        def support(node, target):
            config = json.loads((folder / f"{node}.config.json").read_text(encoding="utf-8"))
            if config["publications"]:
                reply = request(source, target, {"action": "get", "stream": config["publications"][0]["stream_id"]})
                if reply.get("publications_quiesced") is not False:
                    raise ValueError(f"{target['name']}: нужен рантайм GOOSE с управляемой остановкой публикаций.")
                return True
            return False

        with ThreadPoolExecutor(max_workers=max(1, min(16, len(devices)))) as pool:
            pending = {node: pool.submit(support, node, target) for node, target in devices.items()}
            return source, {node: devices[node] for node, future in pending.items() if future.result()}

    @staticmethod
    def stop_active_traffic(source, publishers, stop_background, clock):
        by_container = {container: clock["tap_clocks"][tap] for tap, container in clock["containers"].items()}

        def quiesce(target):
            before = time.monotonic_ns()
            response = request(source, target, {"action": "quiesce_publications"})
            after = time.monotonic_ns()
            device_bounds = [response.get(key) for key in ("quiesce_before_ns", "quiesce_after_ns")]
            if (response.get("publications_quiesced") is not True or response.get("run") != target["run"]
                    or any(type(value) is not int for value in device_bounds)
                    or not 0 < device_bounds[0] <= device_bounds[1]):
                raise ValueError(f"{target['name']}: не подтверждена остановка GOOSE-публикаций.")
            stop_bounds = [before, after]
            if clock_info := by_container.get(target["container"]):
                offset = clock_info["monotonic_offset_ns"] - clock["monotonic_offset_ns"]
                stop_bounds = [stamp - offset for stamp in device_bounds]
                if not (clock_info["boot_id"] == clock["boot_id"] and before <= stop_bounds[0] <= stop_bounds[1] <= after):
                    raise ValueError(f"{target['name']}: часы остановки издателя не согласованы с часами ВМ.")
            return {"run": target["run"], "host_request_bounds_mono_ns": [before, after],
                    "host_stop_bounds_mono_ns": stop_bounds,
                    "device_stop_bounds_mono_ns": device_bounds}

        with ThreadPoolExecutor(max_workers=min(17, len(publishers) + 1)) as pool:
            background = pool.submit(stop_background)
            pending = {node: pool.submit(quiesce, target) for node, target in publishers.items()}
            stops = {node: future.result() for node, future in pending.items()}
            background_stop = background.result()
        bounds = [stop["host_stop_bounds_mono_ns"] for stop in stops.values()]
        if background_stop is not None:
            bounds.append(background_stop)
        if not bounds:
            raise ValueError("Не найдены генераторы активной фазы сценария.")
        before, wall, after = time.monotonic_ns(), time.time_ns(), time.monotonic_ns()
        return {"active_end_ns": wall + 1, "active_end_mono_ns": after,
                "active_end_clock": {"mono_before_ns": before, "wall_ns": wall, "mono_after_ns": after},
                "active_stop_bounds_mono_ns": [max(bound[index] for bound in bounds) for index in (0, 1)],
                "publisher_stops": stops, "background_stop_bounds_mono_ns": background_stop}

    def wait_until(self, deadline_ns, cancelled, capture=None):
        while True:
            self.check_cancelled(cancelled)
            if capture is not None and capture.poll() is not None:
                raise ValueError("Захват OVS прервался во время прогона.")
            remaining = (deadline_ns - time.monotonic_ns()) / 1e9
            if remaining <= 0:
                return
            cancelled.wait(remaining if capture is None else min(0.25, remaining))

    def wait_execution(self, plan, devices, start_ns, capture, cancelled, journal, item):
        source = (self.panel.args.root / "tools/device_control_client.py").read_text(encoding="utf-8")
        pending = {}
        confirmed = {}
        missing = False
        window = item["window"]
        end_ns = start_ns + round(window["measure_s"] * 1e9)
        deadline = end_ns + 6_000_000_000
        try:
            # Device plans are armed ahead of time. Only the requested final interval before
            # the plan's origin is warmup; assignment of deadlines is preparation overhead.
            self.wait_until(start_ns - round(window["settle_s"] * 1e9), cancelled, capture)
            self.update(item, "running", phase="settle")
            self.wait_until(start_ns, cancelled, capture)
            self.update(item, "running", phase="measure")
            with journal.open(encoding="utf-8") as log:
                prepared, = (r for r in map(json.loads, log) if r["event"] == "plan_ready" and r["id"] == plan)
            for node, target in devices.items():
                wait_seconds = max(1, (deadline - time.monotonic_ns()) / 1e9)
                expected = [[step["stream"], step["deadline_ns"]] for step in prepared["actions"][node]]
                pending[node] = subprocess.Popen(["docker", "exec", target["container"], "python3", "-c",
                                                  WATCH_PLAN, target["log"], plan, target["run"], str(wait_seconds),
                                                  json.dumps(expected, separators=(",", ":"))],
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
                    else:
                        record = json.loads(result)
                        if record["status"] != "completed":
                            raise ValueError(f"{devices[node]['name']}: устройство отклонило действие сценария.")
                        if record["verified"]:
                            confirmed[node] = record
                cancelled.wait(0.25)
            # A final no_change still belongs to the event window. Applied changes end
            # at apply_after, which can be later than the decision for the same step.
            if len(confirmed) == len(devices):
                anchors = [(row[key][0] - prepared["offsets_ns"][node], key == "last_applied", node, row[key][1])
                           for node, row in confirmed.items() for key in ("last_applied", "last_decision")
                           if row[key] is not None]
                if anchors:
                    stamp, applied, node, step = max(anchors)
                    if 0 < stamp <= time.monotonic_ns():
                        return dict(source="last_applied" if applied else "last_no_change_decision",
                                    anchor_mono_ns=stamp, node=node, step=step)
            return dict(source="watcher_fallback", anchor_mono_ns=time.monotonic_ns())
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

    def wait_capture_tail(self, clock_log, tail, capture, cancelled):
        # Wait for the collector's lower monotonic bound on its committed batch timestamp.
        # A slow writer can still be serializing an older batch when the host reaches the deadline.
        target = tail["deadline_mono_ns"]
        timeout = max(time.monotonic_ns(), target) + 3 * TICK_S * 1_000_000_000
        try:
            host = json.loads(clock_log.with_name("clock-before.json").read_text(encoding="utf-8"))
            capture_offset = None
            with clock_log.open(encoding="utf-8") as log:
                while True:
                    self.check_cancelled(cancelled)
                    if capture.poll() is not None:
                        raise ValueError("Захват OVS прервался во время хвоста записи.")
                    offset = log.tell()
                    line = log.readline()
                    if line.endswith("\n"):
                        if not line.lstrip().startswith("{"):
                            continue
                        event = json.loads(line)
                        if event.get("event") == "capture_started":
                            if event["boot_id"] != host["boot_id"]:
                                raise ValueError("Монотонные часы сборщика и сценария относятся к разным загрузкам.")
                            capture_offset = monotonic_offset(event["timens_offsets"]) - host["monotonic_offset_ns"]
                        elif event.get("event") == "capture_batch":
                            if capture_offset is None:
                                raise ValueError("Не подтверждена шкала часов сборщика.")
                            if event["clock_step"] or event["capture_gap"]:
                                raise ValueError("Захват прервался на границе хвоста записи.")
                            stamp = event["before_wall_ns"] - capture_offset
                            if stamp >= target:
                                tail["observed_end_mono_ns"] = stamp
                                return
                        continue
                    log.seek(offset)
                    if time.monotonic_ns() >= timeout:
                        raise ValueError("Сборщик не подтвердил необходимую границу записи.")
                    cancelled.wait(0.25)
        except Exception:
            tail["status"] = "interrupted"
            raise

    @staticmethod
    def verify_capture_tail(tail, timing):
        """Confirm the anchor against the archived plan and device logs, including watcher fallback."""
        end = tail.get("observed_end_mono_ns")
        if end is None:
            return
        tail["status"] = "unverified"
        if not timing or timing.get("status") != "complete":
            return
        events = []
        for group in timing["groups"]:
            due = group["host_deadline_ns"]
            for step in group["steps"]:
                applied = step["status"] == "applied"
                late = step["apply_lateness_ns"][1] if applied else step["decision_lateness_ns"]
                events.append((due + late, applied, step["node"], step["step"]))
        if not events:
            return
        stamp, applied, node, step = max(events)
        deadline = stamp + round(tail["seconds"] * 1_000_000_000)
        if tail["source"] == "watcher_fallback":
            tail["fallback_wait_from_mono_ns"] = tail["anchor_mono_ns"]
        tail.update(source="last_applied" if applied else "last_no_change_decision",
                    anchor_mono_ns=stamp, deadline_mono_ns=deadline, node=node, step=step,
                    duration_lower_bound_ns=end - stamp, status="verified" if end >= deadline else "unverified")

    def run(self, item, cancelled, bridges, guard):
        folder = self.root / item["id"]
        timing_report = None
        error = None
        status = "failed"
        devices = {}
        armed = {}
        clock_targets = {}
        project_listener = ExitStack()
        sampling_stop = Event()
        sampler = None
        qos_before = None
        counters_before = None
        counters_active = None
        counters_drain = None
        capture_completed = False
        resource_sampler = Thread(target=sample_vm_resources, args=(folder / VM_RESOURCE_SAMPLES, sampling_stop),
                                  daemon=True)
        resource_sampler.start()
        engaged = False
        manual = item.get("mode") == "manual"
        phases = None if manual else self.new_traffic_phases(item["window"])
        try:
            self.check_cancelled(cancelled)
            base = f"{self.panel.args.gns3}/v2/projects/{self.panel.args.project}"
            stream = project_listener.enter_context(urlopen(f"{base}/notifications", timeout=10))
            if not stream.readline(65536):
                raise ValueError("GNS3 не подтвердил подписку на уведомления проекта.")
            if self.panel.controller("", "GET", None)["status"] != "opened":
                raise ValueError("Выбранный проект закрыт после проверки изоляции.")
            if not manual:
                engaged = True
                self.stop_nodes()
                self.check_cancelled(cancelled)
                self.panel.controller("nodes/start", "POST", {})
            ready = self.ready(cancelled, manual)
            devices = self.snapshot(folder, ready)
            if not manual:
                client_source, publishers = self.publication_targets(folder, devices)
            nodes = self.panel.request("nodes")
            if self.panel.scenario_bridges(nodes) != bridges:
                raise ValueError("Состав OVS проекта изменился после начала прогона.")
            ovs_bridges, tap_bridges = self.panel.scenario_ports(nodes, bridges)
            capture_taps = sorted(tap_bridges)
            mappings = {end: tap for end, tap in self.panel.switch_mappings(nodes).items() if tap in tap_bridges}
            links = self.panel.request("links")
            topology = {
                "project_id": self.panel.args.project,
                "nodes": [{key: node[key] for key in ("node_id", "name", "node_type", "x", "y")} for node in nodes],
                "links": [{"link_id": link["link_id"], "nodes": link["nodes"], "suspend": link.get("suspend", False),
                           "tap": self.panel.switch_end(link, mappings)[1]} for link in links],
            }
            ovs_snapshot = asdict(ovs_bridges[self.panel.args.bridge])
            kernel = self.panel.kernel_link(nodes, bridges)
            if kernel:
                topology["interbridge_transport"] = {"kind": "linux_veth", **kernel}
            elif aliases := visual_ports(self.panel.args.project):
                topology["interbridge_transport"] = {"kind": "linux_veth", "visual_hub": "Hub-transit",
                                                      "disabled_tap_to_veth": aliases}
            if len(ovs_bridges) > 1:
                ovs_snapshot["bridges"] = {bridge: asdict(snapshot) for bridge, snapshot in ovs_bridges.items()}
                ovs_snapshot["config"]["ports"] = {
                    tap: ovs_bridges[bridge].config["ports"][tap] for tap, bridge in tap_bridges.items()}
            write_json(folder / "ovs.json", ovs_snapshot)
            qos_before = self.snapshot_qos(folder / "qos-before.json", item, bridges)
            delays = self.panel.artificial_delays()
            write_json(folder / "delay-check.json", {"before": delays})
            if delays:
                raise ValueError("При запуске обнаружена добавленная задержка: " + ", ".join(delays))
            clock_targets = self.clock_targets(devices)
            if not clock_targets.keys() <= tap_bridges.keys():
                raise ValueError("В схеме есть устройства с TAP за пределами зарегистрированных мостов проекта.")
            initial_clock = clock_snapshot(clock_targets)
            write_json(folder / "clock-before.json", initial_clock)
            if phases is not None:
                phases["boot_id"] = initial_clock["boot_id"]
                write_json(folder / TRAFFIC_PHASES, phases)
            counter_taps = set(capture_taps)
            counters_before = self.tap_counters(counter_taps)
            if len(bridges) > 1:
                link_ids = {link["tap"]: link["link_id"] for link in topology["links"] if link["tap"]}
                if kernel:
                    link_ids.update({end["tap"]: kernel["id"] for end in kernel["ends"]})
                topology["capture_points"] = [
                    {"tap": tap, "bridge": tap_bridges[tap], "link_id": link_ids.get(tap), "section": 0,
                     "interface_id": index, "ifindex": counters_before["taps"].get(tap, {}).get("ifindex"),
                     "boot_id": counters_before["boot_id"]}
                    for index, tap in enumerate(capture_taps)]
            write_json(folder / "topology.json", topology)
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
            guard.checkpoint("capture-ready")
            with self.capture(folder, cancelled, capture_taps, bridges) as capture, traffic_stream(
                    folder, item.get("traffic"), devices, clock_targets, cancelled, project=self.panel.args.project,
                    nodes=nodes, links=topology["links"],
                    qos=qos_before.get("port_status", {})) as stop_background:
                sampler = Thread(target=self.panel.record_run_rates, args=(sampling_stop, topology["links"]), daemon=True)
                sampler.start()
                if manual:
                    with (folder / "capture-clock.jsonl").open(encoding="utf-8") as clock:
                        first_batch = next(row for line in clock
                                           if (row := json.loads(line)).get("event") == "capture_batch")
                    window = item["window"]
                    self.update(item, "preparing", phase="settle")
                    self.wait_until(time.monotonic_ns() + round(window["settle_s"] * 1e9), cancelled, capture)
                    with self.lock:
                        item = self.update(item, "running", phase="measure", capture_start_ns=first_batch["start_ns"],
                                           measure_start_mono_ns=time.monotonic_ns(), measure_start_realtime_ns=time.time_ns())
                    try:
                        while not cancelled.wait(0.25):
                            if capture.poll() is not None:
                                raise ValueError("Захват OVS прервался во время записи.")
                    finally:
                        with self.lock:
                            latest = self.status(item["id"])
                            if "measure_end_mono_ns" in latest:
                                item = latest
                            else:
                                item = self.update(item, "recording", measure_end_mono_ns=time.monotonic_ns(),
                                                   measure_end_realtime_ns=time.time_ns())
                    # The stop signal closes admission for DataSet edits. The capture has
                    # its own stop file; finish its RX interval before closing its context.
                    tail = {"status": "recording", "deadline_mono_ns":
                            item["measure_end_mono_ns"] + round(window["rx_tail_s"] * 1e9)}
                    self.wait_capture_tail(folder / "capture-clock.jsonl", tail, capture, Event())
                    item["rx_tail_observed_end_mono_ns"] = tail["observed_end_mono_ns"]
                else:
                    scenario = folder / "scenario.json"
                    _, _, actions = read_scenario(scenario, allow_names=True)
                    resolved = resolve_project(self.panel.args.gns3, self.panel.args.project, actions)
                    armed = resolved[2]
                    if any(devices[node]["run"] != target["run"] for node, target in armed.items()):
                        raise ValueError("Устройство перезапустилось после снимка конфигурации.")
                    window = item["window"]
                    opts = SimpleNamespace(scenario=scenario, project=self.panel.args.project, check_targets=False,
                                           journal=folder / "plan.jsonl", lead_ms=15000 + round(window["settle_s"] * 1000))
                    plan, start, _ = stage(opts, resolved=resolved, cancelled=cancelled)
                    phases.update(settle_start_mono_ns=start - round(window["settle_s"] * 1e9),
                                  measure_start_mono_ns=start)
                    item = self.update(item, "preparing", phase="armed", traffic_phases=phases)
                    anchor = self.wait_execution(plan, {node: devices[node] for node in armed}, start,
                                                 capture, cancelled, opts.journal, item)
                    phases["measure_end_mono_ns"] = anchor["anchor_mono_ns"]
                    clock_log = folder / "capture-clock.jsonl"
                    self.check_cancelled(cancelled)
                    item = self.update(item, "running", phase="quiescing")
                    phases.update(self.stop_active_traffic(client_source, publishers, stop_background, initial_clock))
                    tail_ms = phases["capture_tail_requested_ms"]
                    phases["drain_deadline_mono_ns"] = phases["active_end_mono_ns"] + tail_ms * 1_000_000
                    tail = dict(anchor, seconds=window["rx_tail_s"], status="recording",
                                deadline_mono_ns=phases["drain_deadline_mono_ns"])
                    item = self.update(item, "running", phase="rx_tail", capture_tail=tail,
                                       capture_tail_requested_ms=tail_ms, traffic_phases=phases)
                    counters_active = self.boundary_counters(folder, "active", counter_taps)
                    write_json(folder / TRAFFIC_PHASES, phases)
                    self.wait_capture_tail(clock_log, tail, capture, cancelled)
                    phases["drain_observed_end_mono_ns"] = tail["observed_end_mono_ns"]
                    self.check_cancelled(cancelled)
            capture_completed = True
            sampling_stop.set()
            if phases is not None:
                counters_drain = self.boundary_counters(folder, "drain", counter_taps)
                finished = json.loads(clock_log.read_bytes().splitlines()[-1])
                capture_end = finished["end_ns"]
                if not finished["start_ns"] < phases["active_end_ns"] < capture_end:
                    raise ValueError("Граница активного трафика находится вне подтверждённого захвата.")
                phases.update(status="verified", capture_end_ns=capture_end,
                              drain_duration_lower_bound_ns=phases["drain_observed_end_mono_ns"] - phases["active_end_mono_ns"])
            write_json(folder / "clock-after.json", clock_snapshot(clock_targets))
            guard.checkpoint("capture-end")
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
            if counters_before is not None:
                try:
                    snapshots = {"before": counters_before}
                    if manual:
                        snapshots["after"] = self.tap_counters(counter_taps)
                    else:
                        if counters_active is not None:
                            snapshots["after"] = counters_active
                        if counters_drain is not None:
                            snapshots["drain_after"] = counters_drain
                    write_json(folder / "tap-counters.json", snapshots)
                except OSError as failure:
                    logging.warning("TAP counters %s: %s", item["id"], failure)
            if sampler is not None:
                sampler.join(timeout=7)
            resource_sampler.join(timeout=2)
            try:
                if resources := resource_summary(folder / VM_RESOURCE_SAMPLES):
                    write_json(folder / VM_RESOURCES, resources)
            except (OSError, ValueError, KeyError) as failure:
                logging.warning("VM resource summary %s: %s", item["id"], failure)
            if qos_before is not None:
                try:
                    qos_after = self.snapshot_qos(folder / "qos-after.json", item, bridges)
                    before_states = {name: port.get("state_revision") for name, port in qos_before.get("port_status", {}).items()}
                    after_states = {name: port.get("state_revision") for name, port in qos_after.get("port_status", {}).items()}
                    if qos_before["revision"] != qos_after["revision"] or before_states != after_states:
                        raise ValueError("Конфигурация QoS или экземпляр TAP изменились во время прогона.")
                except (KeyError, OSError, ValueError, subprocess.SubprocessError) as failure:
                    error = f"{error} / {failure}" if error else str(failure)
                    if status == "completed":
                        status = "failed"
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
                    timing_report = analyze(folder / "plan.jsonl", {node: logs[node] for node in armed})
                    verdict = deadline_verdict(timing_report, item["deadlines"])
                    timing_report.update(deadlines=item["deadlines"], deadline_result=verdict)
                    write_json(folder / "timing.json", timing_report)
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
            if not manual:
                if tail := item.get("capture_tail"):
                    if capture_completed:
                        self.verify_capture_tail(tail, timing_report)
                    elif tail["status"] == "recording":
                        tail["status"] = "interrupted"
                    if status == "completed" and tail["status"] != "verified":
                        status = "failed"
                        error = "Не подтверждена заданная длительность дозаписи RX после последнего действия сценария."
                    if tail["status"] == "verified":
                        phases["measure_end_mono_ns"] = tail["anchor_mono_ns"]
                if phases["status"] != "verified" and ("active_end_ns" in phases or cancelled.is_set()):
                    phases["status"] = "interrupted"
                item["traffic_phases"] = phases
                try:
                    write_json(folder / TRAFFIC_PHASES, phases)
                except OSError as failure:
                    phases["status"] = "unverified"
                    error = f"{error} / {failure}" if error else str(failure)
                    if status == "completed":
                        status = "failed"
                item["mandatory_checks"] = mandatory_checks(timing_report, None)
            if (folder / "capture.pcapng").is_file():
                try:
                    self.update(item, "analyzing")
                    selection = None
                    if manual and "measure_end_realtime_ns" in item:
                        selection = (item["measure_start_realtime_ns"], item["measure_end_realtime_ns"])
                    delivery_report = delivery(folder, item["id"], selection_ns=selection)
                    write_json(folder / "delivery.json", delivery_report)
                    if not manual:
                        item["mandatory_checks"] = delivery_report["mandatory_checks"]
                except (AttributeError, KeyError, OSError, TypeError, ValueError) as failure:
                    logging.warning("scenario delivery %s: %s", item["id"], failure)
        if status == "completed":
            item = self.update(item, "recording" if manual else "running", phase="cooldown")
            try:
                self.wait_until(time.monotonic_ns() + round(item["window"]["cooldown_s"] * 1e9),
                                Event() if manual else cancelled)
            except ValueError as failure:
                status, error = "cancelled", str(failure)
        return item, status, error

    def snapshot_qos(self, path, item, bridges):
        bridge = self.panel.args.bridge
        snapshots = {name: read_qos(name, counters=True).public for name in bridges}
        qos = snapshots[bridge]
        conditions = {"delivery_wait_ms": effective(WAIT_MS, "lab_assumption")}
        for key in ("traffic", "deadlines"):
            if item.get(key) is not None:
                conditions[key] = effective(item[key], "scenario_configuration")
        model = switch_snapshot(bridge, qos, conditions)
        if len(snapshots) > 1:
            revisions = {name: snapshot["revision"] for name, snapshot in snapshots.items()}
            qos = {**qos, "bridges": snapshots, "revision": revisions}
            for key in ("port_configs", "port_status", "setting_sources"):
                qos[key] = {tap: data for snapshot in snapshots.values() for tap, data in snapshot.get(key, {}).items()}
            model["bridges"] = {name: switch_snapshot(name, snapshot, conditions)
                                for name, snapshot in snapshots.items()}
        write_json(path, qos)
        write_json(path.with_name(path.name.replace("qos-", "switch-model-")), model)
        for snapshot in snapshots.values():
            require_verified(snapshot)
        return qos

    def finalize(self, item, status, error):
        if item.get("mode") == "manual" and "measure_end_mono_ns" not in item:
            # A worker or service can fail before returning the updated in-memory item.
            # Use only persisted observations from this recording for its partial artifact.
            latest = self.status(item["id"])
            item = {**latest, **item}
        if item.get("mode") == "scenario":
            item = dict(item, execution_status=status)
            if "mandatory_checks" not in item:
                item["mandatory_checks"] = mandatory_checks(None, None)
            item.setdefault("deadline_result", {"status": "unverified", "violations": []})
            if status == "completed" and item["mandatory_checks"]["status"] != "passed":
                status = "failed"
                error = ("Нарушены обязательные пределы времени."
                         if item["mandatory_checks"]["status"] == "failed"
                         else "Недостаточно данных для обязательных проверок времени.")
            elif status == "completed" and item["deadline_result"]["status"] != "verified":
                status = "failed"
                error = ("Превышены заданные пределы жёсткого реального времени."
                         if item["deadline_result"]["status"] == "violated"
                         else "Сроки сценария не подтверждены журналами исполнения.")
        folder = self.root / item["id"]
        if item.get("mode") == "manual" and "measure_start_mono_ns" in item:
            window = {key: item["window"][key] for key in EVENT_WINDOW}
            start = item["measure_start_mono_ns"]
            stop = item.get("measure_end_mono_ns")
            try:
                if stop is None:
                    # A service interruption has no operator stop timestamp. Bound this
                    # partial record at the last confirmed action, or at measurement start.
                    rows = read_manual_actions(folder / MANUAL_JOURNAL) or []
                    stop = rows[-1]["reported_monotonic_ns"] if rows else start
                    item = dict(item, measure_end_mono_ns=stop, end_source="last_recorded_action_or_start")
                ident = publish_replay(self.panel, folder, item, window)
                item = dict(item, replay_scenario_id=ident)
            except Exception as failure:
                status = "failed"
                error = f"{error} / {failure}" if error else str(failure)
            try:
                topology = {STAR: "star", CASCADE: "cascade"}.get(item["project"], "generic")
                artifact = write_manual_run(folder, dict(item, status=status), measure_start_mono_ns=start,
                                            measure_end_mono_ns=stop, topology=topology,
                                            replay_file="replay.goose" if item.get("replay_scenario_id") else None, **window)
                item = dict(item, artifact_schema_version=artifact["metadata"]["schema_version"])
            except Exception as failure:
                status = "failed"
                error = f"{error} / {failure}" if error else str(failure)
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
            result.pop("artifact_schema_version", None)
            result.update(status="failed", error=f"Архив не сформирован: {failure}", archive=False)
        finally:
            temporary.unlink(missing_ok=True)
        if result["archive"] and (folder / "capture.pcapng").is_file():
            try:
                compact = self.root / "compact" / item["id"]
                export_compact(folder, compact)
                result["compact_folder"] = compact.relative_to(self.root).as_posix()
            except (OSError, KeyError, ValueError, TypeError) as failure:
                result["compact_error"] = str(failure)
                logging.warning("compact scenario %s: %s", item["id"], failure)
        write_json(folder / "status.json", result)
