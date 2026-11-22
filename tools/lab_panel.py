"""Serve selection details and saved drafts for the GNS3 Web lab panel."""
import argparse
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Lock, Thread, current_thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
from uuid import UUID, uuid4

from config_core import validate
from goose_gateway_manager import DEVICE as GATEWAY_DEVICE, GatewayManager
from lab_devices import DEVICE_NAME, device_lock, enroll_native_devices, read_devices, reserve_device, write_json
from lab_metrics import TapHistory
from lab_ovs import apply_bridge, read_bridge, validate_config as validate_ovs
from live_link import RateWindow, drawing_request
from live_link_probe import ACTIVE_RUN_CODE, discover_container, remote_run, sample
from live_monitor import Display, READ_STATES, update_data

GOOSE_FILTER = (
    "ether[12:2] = 0x88b8 or "
    "((ether[12:2] = 0x8100 or ether[12:2] = 0x88a8) and ether[16:2] = 0x88b8) or "
    "((ether[12:2] = 0x88a8 or ether[12:2] = 0x8100) and "
    "ether[16:2] = 0x8100 and ether[20:2] = 0x88b8)"
)


class WireDatasets:
    """Share a passive GOOSE capture across the open map views."""

    def __init__(self):
        self.lock = Lock()
        self.worker = None
        self.decoder = None
        self.taps = ()
        self.frames = {}

    def refresh(self, taps):
        with self.lock:
            if taps == self.taps and (not taps or self.worker and self.worker.is_alive()):
                return
            previous = self.taps
            self.taps = taps
            if taps != previous:
                self.frames.clear()
                if self.decoder and self.decoder.poll() is None:
                    self.decoder.terminate()
            self.decoder = None
            if not taps:
                return
            self.worker = Thread(target=self.capture, args=(taps,), daemon=True)
            self.worker.start()

    def capture(self, taps):
        interfaces = [arg for tap in taps for arg in ("-i", tap)]
        try:
            with subprocess.Popen(
                ["sudo", "-n", "dumpcap", "-q", "-f", GOOSE_FILTER, *interfaces,
                 "-a", "duration:20", "-w", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ) as capture:
                with subprocess.Popen(
                    ["tshark", "-n", "-l", "-r", "-", "-T", "fields", "-E", "occurrence=f",
                     "-e", "frame.interface_id", "-e", "goose.goID", "-e", "goose.datSet",
                     "-e", "goose.timeAllowedtoLive"],
                    stdin=capture.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    encoding="utf-8", errors="replace",
                ) as decoder:
                    capture.stdout.close()
                    with self.lock:
                        if self.worker is not current_thread() or taps != self.taps:
                            decoder.terminate()
                            return
                        self.decoder = decoder
                    for line in decoder.stdout:
                        row = line.rstrip("\r\n").split("\t")
                        if len(row) != 4:
                            continue
                        index, go_id, dataset, tal = row
                        if not index.isdigit() or int(index) >= len(taps) or not dataset or not tal.isdigit():
                            continue
                        with self.lock:
                            if self.decoder is not decoder:
                                return
                            frames = self.frames.setdefault(taps[int(index)], OrderedDict())
                            key = (go_id[:128], dataset[:256])
                            frames[key] = time.monotonic() + min(int(tal), 60000) / 1000
                            frames.move_to_end(key)
                            if len(frames) > 64:
                                frames.popitem(last=False)
        except OSError:
            return

    def current(self, tap):
        now = time.monotonic()
        with self.lock:
            return [{"go_id": go_id, "dataset": dataset}
                    for (go_id, dataset), expiry in self.frames.get(tap, {}).items() if expiry > now]


def validate_draft(kind, draft, current):
    if not isinstance(draft, dict):
        return ["Ожидается JSON-объект."]
    if kind == "device":
        errors = validate(draft)
        if not errors and draft["device"]["device_id"] != current["device"]["device_id"]:
            errors.append("device_id должен совпадать с выбранным узлом.")
        if not errors and not (draft["publications"] or draft["subscriptions"]):
            errors.append("Добавьте хотя бы одну публикацию или подписку.")
        return errors
    if kind == "ovs":
        return validate_ovs(draft, current)
    if set(draft) != {"show_rate", "streams"} or type(draft["show_rate"]) is not bool:
        return ["Ожидаются show_rate (true или false) и список streams."]
    streams = draft["streams"]
    if not isinstance(streams, list) or any(not isinstance(s, str) or s not in current["streams"] for s in streams):
        return ["В streams можно указать только известные потоки этой линии."]
    return []


class Panel:
    def __init__(self, args):
        self.args = args
        self.origins = {item.strip() for item in str(args.origin).split(",") if item.strip()}
        for value in tuple(self.origins):
            parts = urlsplit(value)
            if parts.hostname == "127.0.0.1":
                self.origins.add(value.replace("127.0.0.1", "localhost", 1))
            elif parts.hostname == "localhost":
                self.origins.add(value.replace("localhost", "127.0.0.1", 1))
        for value in tuple(self.origins):
            parts = urlsplit(value)
            if parts.scheme == "http" and parts.port == 80:
                self.origins.add(value.replace(":80", "", 1))
            elif parts.scheme == "https" and parts.port == 443:
                self.origins.add(value.replace(":443", "", 1))
        self.cache = OrderedDict()
        self.windows = {}
        self.lock = Lock()
        self.map_lock = Lock()
        self.tap_history = {}
        self.metric_links = []
        self.capture_lock = Lock()
        self.ovs_lock = Lock()
        self.topology_lock = Lock()
        self.map_cached = (0, {})
        self.map_windows = {}
        self.wire = WireDatasets()
        self.gateway = GatewayManager(self.args.root, self.args.state, self.args.project, self.args.bridge)
        bound = self.args.autostart_config or self.args.root / "configs/gns3-autostart.json"
        self.baseline = set(json.loads(bound.read_text(encoding="utf-8"))["nodes"])
        self.template_path = self.args.root / "generated/base/uso-02.json"

    def enroll(self, nodes):
        return enroll_native_devices(self.args.state, self.args.project, nodes, self.baseline, self.template_path)

    def request(self, suffix):
        return drawing_request(f"{self.args.gns3}/v2/projects/{self.args.project}/{suffix}", "GET")

    def identify(self, group, item):
        rows = self.request("nodes" if group == "node" else "links")
        key = f"{group}_id"
        match = next((row for row in rows if row[key] == item), None)
        if match is None:
            raise LookupError("Элемент не найден в проекте.")
        if group == "node":
            self.enroll(rows)
        return match

    def start_capture(self, item):
        url = f"{self.args.gns3}/v2/projects/{self.args.project}/links/{item}"
        with self.capture_lock:
            link = drawing_request(url, "GET")
            if not link["capturing"]:
                if link["link_type"] != "ethernet":
                    raise ValueError("Этот запуск захвата поддерживает Ethernet-линии.")
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
                drawing_request(url + "/start_capture", "POST", {
                    "capture_file_name": f"goose-{item[:8]}-{stamp}.pcap",
                    "data_link_type": "DLT_EN10MB",
                })
                link = drawing_request(url, "GET")
            return {"capturing": link["capturing"], "file": link["capture_file_name"]}

    def device_config(self, name, item=None):
        if item:
            record = read_devices(self.args.state, self.args.project).get(item)
            if record and record[1]["device"]["device_id"] == name:
                return record[1]
        if name in {"uso-01", "uso-02", "kc-01"}:
            return json.loads((self.args.root / "generated/base" / f"{name}.json").read_text(encoding="utf-8"))
        raise LookupError("Устройство не привязано к профилю GOOSE.")

    def controller(self, suffix, method, data):
        return drawing_request(f"{self.args.gns3}/v2/projects/{self.args.project}/{suffix}", method, data,
                               open_url=lambda request, timeout: urlopen(request, timeout=max(timeout, 30)))

    @staticmethod
    def adapter_count(value):
        if type(value) is not int or not 1 <= value <= 99:
            raise ValueError("Число Ethernet-адаптеров должно быть от 1 до 99.")
        return value

    def add_device(self, body):
        name, adapters = body.get("name"), self.adapter_count(body.get("adapters"))
        if not isinstance(name, str) or not DEVICE_NAME.fullmatch(name):
            raise ValueError("Имя должно начинаться с латинской буквы и содержать до 24 строчных букв, цифр или дефисов.")
        x, y = body.get("x"), body.get("y")
        if any(type(value) is not int or abs(value) > 50000 for value in (x, y)):
            raise ValueError("Недопустимая позиция на карте.")
        with self.topology_lock:
            existing = self.request("nodes")
            if any(node["name"] == name for node in existing):
                raise ValueError("Имя уже используется.")
            original = next((node for node in existing if node["node_id"] == self.args.ovs_node), None)
            if original is None:
                raise LookupError("Узел OVS проекта не найден.")
            identifier = str(uuid4())
            with device_lock(self.args.state, self.args.project):
                records = read_devices(self.args.state, self.args.project)
                path, _ = reserve_device(self.args.state, self.args.project, identifier, name, self.template_path, records)
            try:
                return self.controller("nodes", "POST", {
                    "node_id": identifier, "node_type": "docker", "compute_id": original["compute_id"],
                    "name": name, "x": x, "y": y, "symbol": "goose-plc.svg", "console_type": "telnet",
                    "properties": {"image": "goose-device:0.3.2-live.2", "adapters": adapters, "start_command": "/bin/bash"},
                })
            except HTTPError as error:
                if 400 <= error.code < 500:
                    path.unlink(missing_ok=True)
                raise

    def change_node(self, item, body):
        with self.topology_lock:
            node = self.identify("node", item)
            if node["node_type"] != "docker":
                raise ValueError("Параметр доступен для GOOSE-устройств Docker.")
            self.device_config(node["name"], item)
            if set(body) == {"action"} and body["action"] in ("start", "stop", "reload"):
                action = body["action"]
                if action == "reload":
                    if node["status"] != "started":
                        raise ValueError("Перезапуск доступен для запущенного узла.")
                    self.controller(f"nodes/{item}/stop", "POST", {})
                    action = "start"
                return self.controller(f"nodes/{item}/{action}", "POST", {})
            if set(body) == {"apply_config"}:
                if node["status"] != "stopped":
                    raise ValueError("Остановите узел, чтобы применить конфигурацию.")
                self.apply_device_draft(item, node["name"], body["apply_config"])
                return node
            if set(body) != {"adapters"}:
                raise ValueError("Укажите действие или количество адаптеров.")
            count = self.adapter_count(body["adapters"])
            if node["status"] != "stopped":
                raise ValueError("Остановите узел GNS3 перед изменением числа адаптеров.")
            for link in self.request("links"):
                if any(end["node_id"] == item and end["adapter_number"] >= count for end in link["nodes"]):
                    raise ValueError("Сначала отсоедините линии от удаляемых адаптеров.")
            return self.controller(f"nodes/{item}", "PUT", {"properties": {"adapters": count}})

    def apply_device_draft(self, item, name, revision):
        initial = self.device_config(name, item)
        draft = self.draft("node", item, {"initial": initial})
        if type(revision) is not int or revision < 1 or draft["revision"] != revision:
            raise ValueError("Сохраните актуальный черновик перед применением.")
        config = draft["config"]
        errors = validate_draft("device", config, initial)
        if errors:
            raise ValueError("; ".join(errors[:3]))
        if config["device"]["interface"] != "eth0":
            raise ValueError("GOOSE в этом проекте использует eth0.")
        nodes = self.request("nodes")
        with device_lock(self.args.state, self.args.project):
            used = set()
            stream_ids = set()
            for node in nodes:
                if node["node_id"] == item or node["node_type"] != "docker":
                    continue
                try:
                    other = self.device_config(node["name"], node["node_id"])
                except LookupError:
                    continue
                for stream in other["publications"]:
                    used.add((stream["goose"]["appid"], stream["goose"]["destination_mac"].lower()))
                    stream_ids.add(stream["stream_id"])
            for stream in config["publications"]:
                if stream["stream_id"] in stream_ids:
                    raise ValueError(f"ID потока уже используется: {stream['stream_id']}.")
                if (stream["goose"]["appid"], stream["goose"]["destination_mac"].lower()) in used:
                    raise ValueError(f"Пара APPID и MAC уже используется: {stream['stream_id']}.")
            write_json(self.args.state / self.args.project / "devices" / f"{item}.json", config)

    def stream_catalog(self):
        nodes = self.request("nodes")
        self.enroll(nodes)
        streams = []
        for node in nodes:
            if node["node_type"] != "docker":
                continue
            try:
                config = self.device_config(node["name"], node["node_id"])
            except LookupError:
                continue
            streams.extend(config["publications"])
        template = json.loads(self.template_path.read_text(encoding="utf-8"))["publications"][0]
        return {"streams": sorted(streams, key=lambda stream: (stream["publisher"], stream["stream_id"])),
                "template": template}

    def configure_ovs(self, item, body):
        if item != self.args.ovs_node:
            raise LookupError("Коммутатор не привязан к мосту OVS.")
        self.identify("node", item)
        if set(body) != {"config", "revision"}:
            raise ValueError("Ожидается конфигурация OVS с текущей ревизией.")
        with self.ovs_lock:
            current = read_bridge(self.args.bridge)
            if body["revision"] != current.revision:
                raise ValueError("Параметры OVS изменились. Перечитайте состояние моста.")
            config = body["config"]
            errors = validate_ovs(config, current.config)
            if errors:
                raise ValueError("; ".join(errors))
            apply_bridge(current, config)
            updated = read_bridge(self.args.bridge)
            return {"initial": updated.config, "ovs_revision": updated.revision}

    def node_statuses(self, nodes):
        dynamic = read_devices(self.args.state, self.args.project)
        try:
            path = self.args.state / self.args.project / "runtime-status.json"
            health = json.loads(path.read_text(encoding="utf-8"))
            running = health["nodes"] if time.monotonic() - health["at"] < 25 else {}
        except (OSError, ValueError, KeyError):
            running = {}
        states = {}
        for node in nodes:
            item = node["node_id"]
            if node["node_type"] != "docker" or (item not in dynamic and node["name"] not in {"uso-01", "uso-02", "kc-01"}):
                continue
            status = "off"
            if node["status"] == "started":
                status = "running" if running.get(item) == node["properties"].get("container_id") and item in running else "starting"
            states[item] = status
        return states

    def dataset_command(self, item, stream, changes=None):
        node = self.identify("node", item)
        if node["status"] != "started":
            raise ValueError("Узел GNS3 остановлен.")
        config = self.device_config(node["name"], item)
        publication = next((pub for pub in config["publications"] if pub["stream_id"] == stream), None)
        if publication is None:
            raise LookupError("Устройство не публикует этот DataSet.")
        names = remote_run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"])
        container = discover_container(names, config["device"]["device_id"], self.args.project)
        logs = Path("/opt/goose-device/artifacts/logs") / config["experiment"]["experiment_id"] / node["name"]
        run = remote_run(["docker", "exec", "-i", container, "python3", "-", str(logs), "/proc"],
                         source=ACTIVE_RUN_CODE).strip()
        command = {"action": "get", "stream": stream}
        if changes is not None:
            if set(changes) != {"stream", "run", "revision", "values"}:
                raise ValueError("Ожидаются stream, run, revision и values.")
            if changes["run"] != run:
                return {"error": "Устройство перезапустилось. Загрузите текущие значения."}
            command.update(action="set", revision=changes["revision"], values=changes["values"], id=uuid4().hex)
        result = self.runtime_command(container, run, command)
        errors = {
            "revision_conflict": "DataSet уже изменился. Загрузите текущие значения.",
            "wrong_value_count": "Передайте значение каждого поля DataSet.",
            "invalid_value": "Одно или несколько значений несовместимы с типами полей.",
            "invalid_request": "Недопустимые параметры команды.",
            "cannot_replace_dataset": "Устройство не смогло применить значения.",
        }
        if "error" in result:
            return {"error": errors.get(result["error"], result["error"])}
        return dict(result, run=run, fields=[{"name": field["name"], "type": field["type"]}
                                            for field in publication["dataset"]])

    def runtime_command(self, container, run, command):
        source = (self.args.root / "tools/device_control_client.py").read_text(encoding="utf-8")
        raw = remote_run(["docker", "exec", "-i", container, "python3", "-c", source, run],
                         source=json.dumps(command, allow_nan=False))
        return json.loads(raw)

    def ovs_tap(self, endpoint, nodes):
        label = (endpoint.get("label") or {}).get("text")
        if label and re.fullmatch(r"tap-[a-zA-Z0-9_-]{1,11}", label):
            return label
        port_number = endpoint.get("port_number")
        if port_number is None and label:
            match = re.fullmatch(r"\d+/(\d+)", label)
            if match:
                port_number = int(match.group(1))
        if port_number is None:
            return None
        node_id = endpoint.get("node_id") or self.args.ovs_node
        switch = next((node for node in nodes if node["node_id"] == node_id and node["node_type"] == "cloud"), None)
        if switch is None:
            return None
        for port in switch.get("properties", {}).get("ports_mapping", []):
            if port.get("port_number") == port_number:
                return port.get("interface") or port.get("name")
        return None

    def tap_for(self, node, links):
        nodes = self.request("nodes")
        clouds = {item["node_id"] for item in nodes if item["node_type"] == "cloud"}
        for link in links:
            sides = {p["node_id"]: p for p in link["nodes"]}
            if node not in sides:
                continue
            for other, endpoint in sides.items():
                if other == node or other not in clouds:
                    continue
                tap = self.ovs_tap(endpoint, nodes)
                if tap:
                    return tap
        return None

    def map_telemetry(self):
        with self.map_lock:
            now = time.monotonic()
            if now < self.map_cached[0] + 1:
                return self.map_cached[1]
            all_nodes = self.request("nodes")
            self.enroll(all_nodes)
            nodes = {node["node_id"]: node["name"] for node in all_nodes}
            clouds = {node["node_id"] for node in all_nodes if node["node_type"] == "cloud"}
            links = []
            for link in self.request("links"):
                ovs_end = next((end for end in link["nodes"] if end["node_id"] in clouds), None)
                if ovs_end is None:
                    continue
                tap = self.ovs_tap(ovs_end, all_nodes)
                if not tap or not re.fullmatch(r"tap-[a-zA-Z0-9_-]{1,11}", tap):
                    continue
                device = next((end["node_id"] for end in link["nodes"] if end is not ovs_end), None)
                links.append((link["link_id"], tap, device))
            interfaces = {row["ifname"]: row for row in json.loads(remote_run(["ip", "-j", "-s", "link", "show"]))
                          if row.get("master") == "ovs-system" and "UP" in row.get("flags", [])}
            bridge_ports = set(remote_run(["sudo", "-n", "ovs-vsctl", "list-ports", self.args.bridge]).splitlines())
            taps = tuple(sorted({tap for _, tap, _ in links if tap in interfaces and tap in bridge_ports}))
            self.wire.refresh(taps)
            for tap in self.map_windows.keys() - set(taps):
                del self.map_windows[tap]
            rates = {}
            now = time.monotonic()
            linked_taps = {tap for _, tap, _ in links}
            for tap in self.tap_history.keys() - linked_taps:
                del self.tap_history[tap]
            for tap in linked_taps - set(taps):
                if tap in self.tap_history:
                    self.tap_history[tap].add(now)
            for tap in taps:
                interface = interfaces[tap]
                stats = interface.get("stats64") or interface["stats"]
                self.tap_history.setdefault(tap, TapHistory()).add(now, interface["ifindex"], stats)
                rates[tap] = self.map_windows.setdefault(tap, RateWindow(5)).add(
                    (now, interface["ifindex"], stats["rx"]["bytes"], stats["tx"]["bytes"]))

            statuses = self.node_statuses(all_nodes)
            result = {"nodes": statuses, "config_nodes": [
                {"id": node["node_id"], "name": node["name"],
                 "kind": "ovs" if node["node_id"] == self.args.ovs_node else "device"}
                for node in all_nodes if node["node_id"] == self.args.ovs_node or node["node_id"] in statuses
            ]}
            for link_id, tap, device in links:
                try:
                    config = self.device_config(nodes.get(device), device)
                    streams = {stream["stream_id"]: stream["goose"]["dataset_ref"]
                               for stream in config["publications"] + config["subscriptions"]}
                except LookupError:
                    streams = {}
                initial = {"show_rate": True, "streams": list(streams)}
                draft = self.draft("link", link_id, {"initial": initial})
                datasets = self.wire.current(tap)
                if draft["revision"]:
                    allowed = {streams.get(name) for name in draft["config"]["streams"]}
                    datasets = [item for item in datasets if item["dataset"] in allowed]
                result[link_id] = {"rates": rates.get(tap), "show_rate": draft["config"]["show_rate"],
                                   "show_datasets": not draft["revision"] or bool(draft["config"]["streams"]),
                                   "datasets": datasets}
            self.map_cached = (now, result)
            self.metric_links = [{"id": link, "tap": tap, "name": nodes.get(device) or tap}
                                 for link, tap, device in links]
            return result

    def metrics(self, link):
        self.map_telemetry()
        with self.map_lock:
            links = sorted(self.metric_links, key=lambda item: (item["name"], item["tap"]))
            item = next((item for item in links if item["id"] == link), links[0] if links else None)
            history = self.tap_history.get(item["tap"]) if item else None
            now = time.monotonic()
            return {"links": links, "link": item["id"] if item else None, "now": now,
                    "window_s": TapHistory.window, "samples": history.recent(now) if history else []}

    def live_device(self, name, tap, subscriptions, experiment, publications):
        opts = SimpleNamespace(device=name, tap=tap, container=None, run=None, project=self.args.project,
                               experiment=experiment, log_root="/opt/goose-device/artifacts/logs")
        try:
            report = sample(opts)
            key = (name, report["container"], report["run"])
            with self.lock:
                state = self.cache.get(key)
                if state is None:
                    log = Path(opts.log_root) / experiment / name / f"{report['run']}.log"
                    history = json.loads(remote_run(["docker", "exec", report["container"], "python3", "-c", READ_STATES, str(log)]))
                    state = Display()
                    update_data(state, opts, report, history)
                    self.cache[key] = state
                self.cache.move_to_end(key)
                while len(self.cache) > 64:
                    self.cache.popitem(last=False)
                update_data(state, opts, report, report["lines"])
                latest = {}
                for line in report["lines"]:
                    header, _, _ = line.partition(" detail=")
                    fields = dict(token.split("=", 1) for token in header.split() if "=" in token)
                    if fields.get("event") == "RX_FRAME_ACCEPTED" and fields.get("run") == report["run"]:
                        latest[fields.get("stream")] = fields
                result = []
                for stream in subscriptions:
                    name = stream["stream_id"]
                    timing = state.streams.get(name)
                    elapsed = report["now_ms"] - timing[0] if timing and timing[0] else None
                    status = "waiting" if timing is None else ("active" if elapsed is not None and 0 <= elapsed < timing[1] else "expired")
                    event = latest.get(name, {})
                    values = state.values.get(name, [])
                    result.append(dict(stream=name, status=status, age_ms=elapsed, tal_ms=timing[1] if timing and timing[1] else None,
                                       st=event.get("stNum"), sq=event.get("sqNum"),
                                       values=dict(zip((x["name"] for x in stream["dataset"]), values))))
            published = []
            try:
                for stream in publications:
                    output = self.runtime_command(report["container"], report["run"],
                                                  {"action": "get", "stream": stream["stream_id"]})
                    if "values" in output:
                        published.append({"stream": stream["stream_id"], "status": "active",
                                          "values": dict(zip((item["name"] for item in stream["dataset"]), output["values"]))})
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                pass
            return dict(available=True, run=report["run"], subscriptions=result, publications=published)
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
            return {"available": False, "reason": "Активный журнал устройства недоступен."}

    def current(self, group, item, live=True):
        element = self.identify(group, item)
        links = self.request("links") if group == "node" else [element]
        if group == "node" and item == self.args.ovs_node:
            bridge = self.args.bridge
            snapshot = read_bridge(bridge)
            ports = [dict(config, name=name) for name, config in sorted(snapshot.config["ports"].items())]
            return dict(kind="ovs", title=element["name"], status=element["status"], bridge=bridge,
                        ports=ports, initial=snapshot.config, ovs_revision=snapshot.revision)
        if group == "node":
            initial = self.device_config(element["name"], item)
            telemetry = (self.live_device(element["name"], self.tap_for(item, links), initial["subscriptions"],
                                         initial["experiment"]["experiment_id"], initial["publications"])
                         if live and element["status"] == "started" else None)
            gateway = self.gateway_status(item) if element["name"] == GATEWAY_DEVICE else None
            return dict(kind="device", title=element["name"], status=element["status"], initial=initial,
                        adapters=element["properties"]["adapters"], telemetry=telemetry, gateway=gateway)

        node_items = self.request("nodes")
        nodes = {node["node_id"]: node for node in node_items}
        clouds = {identifier for identifier, node in nodes.items() if node["node_type"] == "cloud"}
        ends = [{"name": nodes[p["node_id"]]["name"], "port": p["label"]["text"]} for p in element["nodes"]]
        cloud_end = next((p for p in element["nodes"] if p["node_id"] in clouds), None)
        tap = self.ovs_tap(cloud_end, node_items) if cloud_end else None
        streams = []
        if tap:
            device = next(side["node_id"] for side in element["nodes"] if side is not cloud_end)
            try:
                cfg = self.device_config(nodes[device]["name"], device)
                streams = [s["stream_id"] for s in cfg["publications"] + cfg["subscriptions"]]
            except LookupError:
                pass
        rates = None
        if tap and live:
            try:
                interface = json.loads(remote_run(["ip", "-j", "-s", "link", "show", "dev", tap]))[0]
                stats = interface.get("stats64") or interface["stats"]
                with self.lock:
                    rates = self.windows.setdefault(item, RateWindow(5)).add(
                        (time.monotonic(), interface["ifindex"], stats["rx"]["bytes"], stats["tx"]["bytes"]),
                    )
                if rates is not None:
                    rates = list(rates) if ends[1]["port"] == tap else list(reversed(rates))
            except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
                with self.lock:
                    self.windows.pop(item, None)
        return dict(kind="link", title=" ↔ ".join(n["name"] for n in ends), ends=ends, tap=tap,
                    capturing=element["capturing"], rates=rates, datasets=self.wire.current(tap),
                    initial={"show_rate": True, "streams": streams})

    def draft(self, group, item, current, body=None):
        path = self.args.state / self.args.project / f"{group}-{item}.json"
        with self.lock:
            stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"revision": 0, "config": current["initial"]}
            if body is None:
                return stored
            errors = validate_draft(current["kind"], body.get("config"), current["initial"])
            if errors or body.get("validate_only") is True:
                return {"errors": errors, "revision": stored["revision"]}
            if body.get("revision") != stored["revision"]:
                return {"errors": ["Черновик уже изменён. Загрузите актуальную версию."], "revision": stored["revision"]}
            updated = {"revision": stored["revision"] + 1, "config": body["config"]}
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
                json.dump(updated, f, ensure_ascii=False, indent=2, allow_nan=False)
            Path(f.name).replace(path)
            return dict(updated, errors=[])

    def gateway_node(self, item):
        node = self.identify("node", item)
        if node["name"] != GATEWAY_DEVICE:
            raise LookupError("Конвертер GOOSE → OPC UA доступен только для goose-04.")
        config = self.device_config(node["name"], item)
        if config["device"]["device_id"] != GATEWAY_DEVICE:
            raise ValueError("Профиль goose-04 изменился.")
        publication = next((row for row in config["publications"]
                            if row["stream_id"] == "goose-04.status"), None)
        if publication is None:
            raise ValueError("В профиле goose-04 нет потока goose-04.status.")
        goose = publication["goose"]
        expected = {"appid": 1100, "destination_mac": "01:0c:cd:01:00:12",
                    "gocb_ref": "goose-04/LLN0$GO$gcbStatus", "conf_rev": 1}
        if any(goose.get(key) != value for key, value in expected.items()):
            raise ValueError("Параметры потока goose-04 отличаются от настроек конвертера.")
        if [row["name"] for row in publication["dataset"]] != ["status_1", "status_2"]:
            raise ValueError("DataSet goose-04 отличается от настроек конвертера.")
        return node

    def gateway_status(self, item):
        self.gateway_node(item)
        return self.gateway.status()

    def gateway_command(self, item, body):
        self.gateway_node(item)
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            raise ValueError("Ожидается действие конвертера.")
        action = body["action"]
        if action == "upload_nodeset":
            if set(body) != {"action", "name", "content"}:
                raise ValueError("Для загрузки нужны name и content.")
            return self.gateway.upload_nodeset(body["name"], body["content"])
        if action == "remove_nodeset":
            if set(body) != {"action", "identifier"}:
                raise ValueError("Для удаления нужен identifier.")
            return self.gateway.remove_nodeset(body["identifier"])
        if action in {"start", "stop", "restart", "clear_nodesets"}:
            if set(body) != {"action"}:
                raise ValueError("Команда не принимает дополнительных параметров.")
            if action == "start":
                return self.gateway.start()
            if action == "stop":
                return self.gateway.stop()
            if action == "restart":
                self.gateway.stop()
                return self.gateway.start()
            return self.gateway.clear_nodesets()
        raise ValueError("Неизвестное действие конвертера.")


def handler(panel):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            origin = self.headers.get("Origin")
            if origin in panel.origins:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            origin = self.headers.get("Origin")
            if origin not in panel.origins:
                return self.reply(403, {"error": "Источник запроса запрещён."})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def process(self, save):
            origin = self.headers.get("Origin")
            if (origin or save) and origin not in panel.origins:
                return self.reply(403, {"error": "Источник запроса запрещён."})
            address = urlsplit(self.path)
            parts = address.path.strip("/").split("/")
            try:
                if not save and parts == ["panel", panel.args.project, "map"]:
                    return self.reply(200, panel.map_telemetry())
                if not save and parts == ["panel", panel.args.project, "metrics"]:
                    return self.reply(200, panel.metrics(parse_qs(address.query).get("link", [None])[0]))
                if not save and parts == ["panel", panel.args.project, "streams"]:
                    return self.reply(200, panel.stream_catalog())
                if save and parts == ["panel", panel.args.project, "devices"]:
                    return self.topology_action(panel.add_device)
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "topology":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.change_node(item, body))
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "ovs":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.configure_ovs(item, body), max_bytes=65536)
                if not save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "link"] and parts[4] == "pcap":
                    return self.download_pcap(str(UUID(parts[3])))
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "link"] and parts[4] == "capture":
                    return self.start_capture(str(UUID(parts[3])))
                if len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "dataset":
                    return self.dataset_command(str(UUID(parts[3])), save, address.query)
                if len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "gateway":
                    return self.gateway_endpoint(str(UUID(parts[3])), save)
                if len(parts) != 4 or parts[0] != "panel" or parts[1] != panel.args.project or parts[2] not in {"node", "link"}:
                    raise LookupError("Маршрут не найден.")
                group, item = parts[2], str(UUID(parts[3]))
                if save:
                    if self.headers.get_content_type() != "application/json":
                        return self.reply(415, {"error": "Требуется application/json."})
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1048576:
                        return self.reply(413, {"error": "Максимальный размер черновика 1 МиБ."})
                    body = json.loads(self.rfile.read(size), parse_constant=lambda token: float("nan"))
                    if not isinstance(body, dict):
                        raise ValueError("Ожидается JSON-объект.")
                    json.dumps(body, allow_nan=False)
                    result = panel.draft(group, item, panel.current(group, item, live=False), body)
                else:
                    result = panel.current(group, item)
                    result["draft"] = panel.draft(group, item, result)
                return self.reply(200, result)
            except LookupError as exc:
                return self.reply(404, {"error": str(exc)})
            except (ValueError, TypeError) as exc:
                return self.reply(400, {"error": str(exc)})
            except (OSError, subprocess.SubprocessError, KeyError):
                return self.reply(502, {"error": "Данные GNS3 или OVS сейчас недоступны."})

        def start_capture(self, item):
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "Требуется application/json."})
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 64 or json.loads(self.rfile.read(size)) != {}:
                return self.reply(400, {"error": "Для запуска захвата параметры не требуются."})
            try:
                result = panel.start_capture(item)
            except HTTPError as error:
                try:
                    body = error.read(1024).decode("utf-8", errors="replace")
                    detail = json.loads(body).get("message", body)
                except (ValueError, AttributeError):
                    detail = body
                return self.reply(502, {"error": f"GNS3 вернул HTTP {error.code}: {detail}"})
            return self.reply(200, result)

        def topology_action(self, action, max_bytes=2048):
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "Требуется application/json."})
            if not 0 < size <= max_bytes:
                return self.reply(413, {"error": "Недопустимый размер команды."})
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("Ожидается JSON-объект.")
            try:
                return self.reply(200, action(body))
            except HTTPError as error:
                raw = error.read(1024).decode("utf-8", errors="replace")
                try:
                    message = json.loads(raw).get("message", raw)
                except (ValueError, AttributeError):
                    message = raw
                return self.reply(409, {"error": message or f"GNS3 вернул HTTP {error.code}."})

        def dataset_command(self, item, save, query):
            changes = None
            if save:
                if self.headers.get_content_type() != "application/json":
                    return self.reply(415, {"error": "Требуется application/json."})
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192:
                    return self.reply(413, {"error": "Максимальный размер команды 8192 байта."})
                changes = json.loads(self.rfile.read(size))
                json.dumps(changes, allow_nan=False)
                if not isinstance(changes, dict):
                    raise ValueError("Ожидается JSON-объект.")
                stream = changes.get("stream")
            else:
                stream = parse_qs(query).get("stream", [None])[0]
            if not isinstance(stream, str) or not stream:
                raise ValueError("Укажите поток публикации.")
            try:
                result = panel.dataset_command(item, stream, changes)
            except subprocess.SubprocessError:
                return self.reply(503, {"error": "Устройство не ответило на команду. Проверьте режим управления и обновите значения."})
            return self.reply(409 if "error" in result else 200, result)

        def gateway_endpoint(self, item, save):
            body = None
            if save:
                if self.headers.get_content_type() != "application/json":
                    return self.reply(415, {"error": "Требуется application/json."})
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 12582912:
                    return self.reply(413, {"error": "Максимальный размер запроса 12 МиБ."})
                body = json.loads(self.rfile.read(size))
                json.dumps(body, allow_nan=False)
            result = panel.gateway_command(item, body) if save else panel.gateway_status(item)
            return self.reply(200, result)

        def download_pcap(self, item):
            link = panel.identify("link", item)
            if not link["capturing"] or not link["capture_file_path"]:
                return self.reply(409, {"error": "Сначала запустите захват GNS3 на линии."})
            project = drawing_request(f"{panel.args.gns3}/v2/projects/{panel.args.project}", "GET")
            captures = (Path(project["path"]) / "project-files" / "captures").resolve()
            path = Path(link["capture_file_path"]).resolve()
            if path.parent != captures or not path.is_file():
                return self.reply(404, {"error": "Файл захвата на клоне не найден."})
            with path.open("rb") as capture:
                remaining = os.fstat(capture.fileno()).st_size
                if remaining < 24:
                    return self.reply(409, {"error": "GNS3 ещё записывает заголовок захвата."})
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.tcpdump.pcap")
                self.send_header("Content-Disposition", f'attachment; filename="goose-{item[:8]}.pcap"')
                self.send_header("Content-Length", str(remaining))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    while remaining:
                        chunk = capture.read(min(remaining, 65536))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def do_GET(self):
            self.process(False)

        def do_POST(self):
            self.process(True)

        def log_request(self, code="-", size="-"):
            if str(code) not in {"200", "204"}:
                super().log_request(code, size)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--ovs-node", type=UUID, required=True)
    parser.add_argument("--autostart-config", type=Path)
    parser.add_argument("--bridge", default="br-goose-smoke")
    parser.add_argument("--gns3", default="http://127.0.0.1:80")
    parser.add_argument("--origin", default="http://127.0.0.1:3081")
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8089)
    args = parser.parse_args()
    args.project, args.ovs_node = str(args.project), str(args.ovs_node)
    with ThreadingHTTPServer((args.listen, args.port), handler(Panel(args))) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
