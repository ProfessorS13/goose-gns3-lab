"""Serve selection details and saved drafts for the GNS3 Web lab panel."""
import argparse
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sqlite3
import tempfile
from threading import Lock, Thread, current_thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
from uuid import UUID, uuid4

from capture_goose_taps import GOOSE_FILTER
from config_core import canonical_bytes, validate
from generate_dataset import generate as generate_dataset
from gns3_autostart import DEVICE_BINARY, interface_flags, launch_runtime, stop_managed_runtime
from lab_delivery import Attachment, DeliveryWindows, expected_pairs
from lab_devices import DEVICE_CONF, DEVICE_NAME, device_lock, enroll_native_devices, read_devices, reserve_device, write_json
from lab_history import History
from lab_metrics import TapHistory
from lab_ovs import TAP_NAME, apply_bridge, ensure_tap, members, mirror_directions, read_bridge, remove_tap, validate_config as validate_ovs
from live_link import drawing_request
from live_link_probe import ACTIVE_RUN_CODE, discover_container, remote_run, sample
from live_monitor import Display, READ_STATES, update_data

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
        errors = validate(draft, allow_empty_device=True)
        if not errors and draft["device"]["device_id"] != current["device"]["device_id"]:
            errors.append("device_id должен совпадать с выбранным узлом.")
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
        self.cache = OrderedDict()
        self.lock = Lock()
        self.map_lock = Lock()
        self.tap_history = {}
        self.metric_links = []
        self.capture_lock = Lock()
        self.ovs_lock = Lock()
        self.topology_lock = Lock()
        self.map_cached = (0, {})
        self.wire = WireDatasets()
        self.delivery = DeliveryWindows(self.args.bridge, self.args.root / "tools/capture_goose_taps.py")
        bound = self.args.autostart_config or self.args.root / "configs/gns3-autostart.json"
        self.baseline = set(json.loads(bound.read_text(encoding="utf-8"))["nodes"])
        self.template_path = self.args.root / "generated/base/uso-02.json"
        self.port_registry = self.args.state / self.args.project / "ovs-ports.json"

    def extra_ports(self):
        try:
            data = json.loads(self.port_registry.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if data.get("bridge") != self.args.bridge:
            return {}
        return data["ports"]

    def switch_nodes(self):
        return {self.args.ovs_node, *(port["node_id"] for port in self.extra_ports().values())}

    def restore_ovs_ports(self):
        for name, port in self.extra_ports().items():
            if port.get("deleting"):
                continue
            try:
                ensure_tap(self.args.bridge, name)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                logging.warning("Не удалось восстановить TAP %s: %s", name, error)

    def add_ovs_port(self, item, body):
        if item not in self.switch_nodes():
            raise LookupError("Коммутатор не привязан к мосту OVS.")
        name = body.get("name")
        if set(body) != {"name"} or not isinstance(name, str) or not TAP_NAME.fullmatch(name):
            raise ValueError("Укажите имя вида tap-monitor, до 15 символов.")
        with self.topology_lock, self.ovs_lock:
            existing = self.request("nodes")
            main = next((node for node in existing if node["node_id"] == self.args.ovs_node), None)
            if not main:
                raise LookupError("Исходный коммутатор отсутствует в проекте.")
            saved = self.extra_ports()
            port_mappings = main["properties"].get("ports_mapping", [])
            if name not in saved:
                used = read_bridge(self.args.bridge).ports
                if name in used or (Path("/sys/class/net") / name).exists() or any(
                    entry.get("interface") == name for node in existing
                    for entry in node.get("properties", {}).get("ports_mapping", [])
                ):
                    raise ValueError(f"{name}: имя порта уже используется.")
                saved[name] = {"node_id": self.args.ovs_node}
                write_json(self.port_registry, {"bridge": self.args.bridge, "ports": saved})
            if saved[name].get("deleting"):
                raise ValueError(f"{name}: сначала завершите удаление порта.")
            identifier = saved[name]["node_id"]
            if identifier != self.args.ovs_node:
                raise ValueError(f"{name}: порт уже привязан к отдельной точке подключения.")
            ensure_tap(self.args.bridge, name)
            if not any(entry["type"] == "tap" and entry["interface"] == name for entry in port_mappings):
                number = max((port["port_number"] for port in port_mappings), default=-1) + 1
                port = {"name": name, "interface": name, "type": "tap", "port_number": number}
                self.controller(f"nodes/{identifier}", "PUT",
                                {"properties": {"ports_mapping": [*port_mappings, port]}})
            return self.ovs_port_result(name)

    def remove_ovs_port(self, item, body):
        if item != self.args.ovs_node:
            raise LookupError("Откройте настройки основного коммутатора OVS.")
        name = body.get("name")
        if set(body) != {"name"} or not isinstance(name, str) or not TAP_NAME.fullmatch(name):
            raise ValueError("Укажите имя порта TAP.")
        with self.topology_lock, self.ovs_lock:
            saved = self.extra_ports()
            if name not in saved or saved[name]["node_id"] != item:
                raise ValueError(f"{name}: удалить можно дополнительный порт этого коммутатора.")
            nodes = self.request("nodes")
            main = next((node for node in nodes if node["node_id"] == item), None)
            if main is None:
                raise LookupError("Коммутатор отсутствует в проекте.")
            mappings = main["properties"]["ports_mapping"]
            matches = [(node["node_id"], port) for node in nodes
                       for port in node.get("properties", {}).get("ports_mapping", [])
                       if port.get("type") == "tap" and port.get("interface") == name]
            if len(matches) > 1 or any(node_id != item for node_id, _ in matches):
                raise ValueError(f"{name}: TAP используется несколькими элементами схемы.")
            port = matches[0][1] if matches else None
            if port and any(endpoint["node_id"] == item and endpoint["port_number"] == port["port_number"]
                            for link in self.request("links") for endpoint in link["nodes"]):
                raise ValueError(f"{name}: сначала отсоедините линию от порта.")
            snapshot = read_bridge(self.args.bridge)
            ovs_port = snapshot.ports.get(name)
            mirror_fields = ("output_port", "select_src_port", "select_dst_port")
            if ovs_port and any(ovs_port["_uuid"] in members(mirror[field])
                                for mirror in snapshot.mirrors for field in mirror_fields):
                raise ValueError(f"{name}: сначала уберите порт из настроек зеркалирования.")
            if port:
                if len(mappings) == 1:
                    raise ValueError("У коммутатора должен остаться хотя бы один порт.")
                remaining = [entry for entry in mappings if entry != port]
                self.controller(f"nodes/{item}", "PUT", {"properties": {"ports_mapping": remaining}})
            # Preserve the reservation if host cleanup fails so the operation can be retried.
            saved[name]["deleting"] = True
            write_json(self.port_registry, {"bridge": self.args.bridge, "ports": saved})
            remove_tap(self.args.bridge, name)
            del saved[name]
            write_json(self.port_registry, {"bridge": self.args.bridge, "ports": saved})
            return self.ovs_port_result(name)

    def ovs_port_result(self, name):
        snapshot = read_bridge(self.args.bridge)
        nodes = self.request("nodes")
        return {"name": name, "node_id": self.args.ovs_node, "initial": snapshot.config,
                "ovs_revision": snapshot.revision,
                "port_inventory": self.ovs_port_inventory(nodes, self.request("links"), snapshot.ports)}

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

    def device_config(self, name, item=None, *, registered=None):
        if item:
            if registered is None:
                registered = read_devices(self.args.state, self.args.project)
            record = registered.get(item)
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
            if set(body) == {"preview_config"}:
                return self.apply_device_draft(item, node["name"], body["preview_config"], preview=True)
            if set(body) in ({"apply_config"}, {"apply_config", "preview_token"}):
                if "preview_token" in body and (not isinstance(body["preview_token"], str)
                                                or not re.fullmatch(r"[0-9a-f]{64}", body["preview_token"])):
                    raise ValueError("Повторите предварительный просмотр конфигурации.")
                return {**node, **self.apply_device_draft(
                    item, node["name"], body["apply_config"], expected=body.get("preview_token"))}
            if set(body) != {"adapters"}:
                raise ValueError("Укажите действие или количество адаптеров.")
            count = self.adapter_count(body["adapters"])
            if node["status"] != "stopped":
                raise ValueError("Остановите узел GNS3 перед изменением числа адаптеров.")
            for link in self.request("links"):
                if any(end["node_id"] == item and end["adapter_number"] >= count for end in link["nodes"]):
                    raise ValueError("Сначала отсоедините линии от удаляемых адаптеров.")
            return self.controller(f"nodes/{item}", "PUT", {"properties": {"adapters": count}})

    def apply_device_draft(self, item, name, revision, *, preview=False, expected=None):
        initial = self.device_config(name, item)
        draft = self.draft("node", item, {"initial": initial})
        if type(revision) is not int or revision < 1 or draft["revision"] != revision:
            raise ValueError("Сохраните актуальный черновик перед применением.")
        config = deepcopy(draft["config"])
        errors = validate_draft("device", config, initial)
        if errors:
            raise ValueError("; ".join(errors[:3]))
        if config["device"]["interface"] != "eth0":
            raise ValueError("GOOSE в этом проекте использует eth0.")
        nodes = self.request("nodes")
        with device_lock(self.args.state, self.args.project):
            records = read_devices(self.args.state, self.args.project)
            initial = self.device_config(name, item)
            old_publications = {stream["stream_id"]: stream for stream in initial["publications"]}
            publications = {stream["stream_id"]: stream for stream in config["publications"]}
            for sid, stream in publications.items():
                if sid not in old_publications:
                    continue
                old = old_publications[sid]
                stream["goose"]["conf_rev"] = max(stream["goose"]["conf_rev"], old["goose"]["conf_rev"])
                layout = [(field["name"], field["type"]) for field in stream["dataset"]]
                old_layout = [(field["name"], field["type"]) for field in old["dataset"]]
                if layout != old_layout and stream["goose"]["conf_rev"] <= old["goose"]["conf_rev"]:
                    if old["goose"]["conf_rev"] == 2**32 - 1:
                        raise ValueError(f"Достигнут предел confRev потока {sid}.")
                    stream["goose"]["conf_rev"] = old["goose"]["conf_rev"] + 1
            targets = {}
            peers = {}
            for node in nodes:
                if node["node_type"] != "docker":
                    continue
                identifier = node["node_id"]
                try:
                    other = self.device_config(node["name"], identifier)
                except LookupError:
                    continue
                if identifier == item:
                    targets[item] = node, other, config
                else:
                    peers[identifier] = node, other
            if item not in targets:
                raise LookupError("Устройство отсутствует в проекте.")
            peer_streams = [stream for _, other in peers.values() for stream in other["publications"]]
            catalog = {(stream["publisher"], stream["stream_id"]): stream for stream in peer_streams}
            registered = {other["device"]["device_id"] for _, other in peers.values()}
            previous_subscriptions = {(stream["publisher"], stream["stream_id"])
                                      for stream in initial["subscriptions"]}
            for offset, stream in enumerate(config["subscriptions"]):
                key = stream["publisher"], stream["stream_id"]
                if key in catalog:
                    config["subscriptions"][offset] = catalog[key]
                elif key[0] in registered and key not in previous_subscriptions:
                    raise ValueError(f"Поток {key[1]} удалён у издателя {key[0]}. Обновите черновик.")
            used = {(stream["goose"]["appid"], stream["goose"]["destination_mac"].lower()) for stream in peer_streams}
            stream_ids = {stream["stream_id"] for stream in peer_streams}
            for stream in config["publications"]:
                if stream["stream_id"] in stream_ids:
                    raise ValueError(f"ID потока уже используется: {stream['stream_id']}.")
                if (stream["goose"]["appid"], stream["goose"]["destination_mac"].lower()) in used:
                    raise ValueError(f"Пара APPID и MAC уже используется: {stream['stream_id']}.")
            changed = {sid for sid, old in old_publications.items() if publications.get(sid) != old}
            for identifier, (node, other) in peers.items():
                subscriptions = []
                for stream in other["subscriptions"]:
                    sid = stream["stream_id"]
                    if stream["publisher"] == name and sid in changed:
                        if sid in publications:
                            subscriptions.append(publications[sid])
                    else:
                        subscriptions.append(stream)
                if subscriptions != other["subscriptions"]:
                    targets[identifier] = node, other, {**other, "subscriptions": subscriptions}
            if preview or expected is not None:
                review = self.review_configs(targets, revision)
                if preview:
                    return review
                if expected != review["token"]:
                    raise ValueError("Состояние изменилось после просмотра. Проверьте изменения ещё раз.")
            self.apply_configs(targets, records)
            return {"config": config, "updated_subscribers": len(targets) - 1}

    @staticmethod
    def review_configs(targets, revision):
        affected = []
        fingerprint = []
        for identifier, (node, old, new) in targets.items():
            if old == new:
                continue
            errors = validate_draft("device", new, old)
            if errors:
                raise ValueError(f"{node['name']}: " + "; ".join(errors[:3]))
            status = node["status"]
            if status not in ("started", "stopped"):
                raise ValueError(f"{node['name']}: возобновите работу приостановленного узла.")
            fingerprint.append((identifier, status, node["properties"].get("container_id"), old, new))
            streams = []
            for direction in ("publications", "subscriptions"):
                previous = {stream["stream_id"]: stream for stream in old[direction]}
                next_streams = {stream["stream_id"]: stream for stream in new[direction]}
                for name in sorted(previous.keys() | next_streams.keys()):
                    before, after = previous.get(name), next_streams.get(name)
                    if before == after:
                        continue
                    changes = []
                    if before and after:
                        before_fields = {field["name"]: field for field in before["dataset"]}
                        after_fields = {field["name"]: field for field in after["dataset"]}
                        changes = sorted(key for key in before_fields.keys() | after_fields.keys()
                                         if before_fields.get(key) != after_fields.get(key))
                    streams.append({
                        "id": name, "direction": direction,
                        "before": {"fields": len(before["dataset"]), "conf_rev": before["goose"]["conf_rev"]} if before else None,
                        "after": {"fields": len(after["dataset"]), "conf_rev": after["goose"]["conf_rev"]} if after else None,
                        "fields_changed": changes,
                    })
            affected.append({
                "name": node["name"], "streams": streams,
                "other_settings": any(old[key] != new[key] for key in old.keys() - {"publications", "subscriptions"}),
                "runtime": ("later" if status == "stopped" else
                            "stop" if not (new["publications"] or new["subscriptions"]) else
                            "restart" if old["publications"] or old["subscriptions"] else "start"),
            })
        token = sha256(canonical_bytes((revision, sorted(fingerprint)))).hexdigest()
        return {"token": token, "devices": affected}

    def apply_configs(self, targets, records):
        binary = self.args.root / "runtime/goose-device-live.2"
        touched = []
        persisted = []
        with tempfile.TemporaryDirectory() as directory:
            pending = {}
            for identifier, (node, old, config) in targets.items():
                errors = validate_draft("device", config, old)
                if errors:
                    raise ValueError(f"{node['name']}: " + "; ".join(errors[:3]))
                if node["status"] not in ("started", "stopped"):
                    raise ValueError(f"{node['name']}: возобновите работу приостановленного узла.")
                if old == config or node["status"] == "stopped":
                    continue
                rows = remote_run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"])
                container = discover_container(rows, node["name"], self.args.project)
                if not {"UP", "LOWER_UP"} <= (interface_flags(container) or set()):
                    raise ValueError(f"{node['name']}: интерфейс eth0 ещё не готов.")
                old_file = Path(directory) / (identifier + "-old.json")
                new_file = Path(directory) / (identifier + "-new.json")
                write_json(old_file, old)
                write_json(new_file, config)
                if config["publications"] or config["subscriptions"]:
                    remote_run(["docker", "cp", str(new_file), f"{container}:{DEVICE_CONF}.pending"])
                    try:
                        remote_run(["docker", "exec", container, DEVICE_BINARY, "--check-config", DEVICE_CONF + ".pending"])
                    except subprocess.CalledProcessError as error:
                        raise ValueError(f"{node['name']}: {error.stderr.strip() or 'конфигурация отклонена'}") from error
                pending[identifier] = container, old_file, new_file
            try:
                for identifier, (container, old_file, new_file) in pending.items():
                    node, old, new = targets[identifier]
                    stop_managed_runtime(container)
                    touched.append(identifier)
                    self.start_configured_runtime(container, node["name"], new, new_file, binary)
                for identifier, (_, old, new) in targets.items():
                    if new != old:
                        path = self.args.state / self.args.project / "devices" / f"{identifier}.json"
                        write_json(path, new)
                        persisted.append((identifier, path))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failed = []
                for identifier, path in reversed(persisted):
                    try:
                        if identifier in records:
                            write_json(path, records[identifier][1])
                        else:
                            path.unlink(missing_ok=True)
                    except OSError:
                        failed.append(targets[identifier][0]["name"])
                for identifier in reversed(touched):
                    container, old_file, _ = pending[identifier]
                    node, old, _ = targets[identifier]
                    try:
                        stop_managed_runtime(container)
                        self.start_configured_runtime(container, node["name"], old, old_file, binary)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        failed.append(node["name"])
                suffix = " · Ошибка восстановления: " + ", ".join(failed) if failed else ""
                raise ValueError(f"Конфигурация не применена: {error}{suffix}") from error

    def start_configured_runtime(self, container, name, config, source, binary):
        if not (config["publications"] or config["subscriptions"]):
            return
        launch_runtime(container, DEVICE_CONF, source, binary)
        logs = Path("/opt/goose-device/artifacts/logs") / config["experiment"]["experiment_id"] / name
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                run = remote_run(["docker", "exec", "-i", container, "python3", "-", str(logs), "/proc"],
                                 source=ACTIVE_RUN_CODE).strip()
                lines = remote_run(["docker", "exec", container, "head", "-n", "16", str(logs / f"{run}.log")])
                if any(line.startswith("event=DEVICE_STARTED ") for line in lines.splitlines()):
                    return
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.15)
        raise ValueError(f"{name}: запуск новой конфигурации не подтверждён.")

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
        if item not in self.switch_nodes():
            raise LookupError("Коммутатор не привязан к мосту OVS.")
        self.identify("node", item)
        if set(body) not in ({"config", "revision"}, {"config", "revision", "preview"}):
            raise ValueError("Ожидается конфигурация OVS с текущей ревизией.")
        with self.ovs_lock:
            current = read_bridge(self.args.bridge)
            if body["revision"] != current.revision:
                raise ValueError("Параметры OVS изменились. Перечитайте состояние моста.")
            config = body["config"]
            errors = validate_ovs(config, current.config)
            if errors:
                raise ValueError("; ".join(errors))
            if body.get("preview") is True:
                return {"initial": current.config, "desired": {**config, "mirror": mirror_directions(config["mirror"])}}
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

    def switch_mappings(self, nodes):
        known = self.switch_nodes()
        return {(node["node_id"], entry["port_number"]): entry["interface"]
                for node in nodes if node["node_id"] in known
                for entry in node["properties"].get("ports_mapping", [])
                if entry["type"] == "tap"}

    @staticmethod
    def switch_end(link, mappings):
        switch = [end for end in link["nodes"] if (end["node_id"], end["port_number"]) in mappings]
        if len(switch) != 1:
            return None, None
        end = switch[0]
        return end, mappings[end["node_id"], end["port_number"]]

    def tap_for(self, node, links, mappings):
        for link in links:
            if any(end["node_id"] == node for end in link["nodes"]):
                _, tap = self.switch_end(link, mappings)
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
            switches = self.switch_nodes()
            mappings = self.switch_mappings(all_nodes)
            links = []
            device_ports = {}
            for link in self.request("links"):
                ovs_end, tap = self.switch_end(link, mappings)
                if not tap:
                    continue
                endpoint = next(end for end in link["nodes"] if end is not ovs_end)
                links.append((link["link_id"], tap, endpoint["node_id"]))
                device_ports[link["link_id"]] = endpoint
            interfaces = {row["ifname"]: row for row in json.loads(remote_run(["ip", "-j", "-s", "link", "show"]))
                          if row.get("master") == "ovs-system" and "UP" in row.get("flags", [])}
            bridge_ports = set(remote_run(["sudo", "-n", "ovs-vsctl", "list-ports", self.args.bridge]).splitlines())
            taps = tuple(sorted({tap for _, tap, _ in links if tap in interfaces and tap in bridge_ports}))
            self.wire.refresh(taps)
            configs = {}
            registered = read_devices(self.args.state, self.args.project)
            for device in {device for _, _, device in links} & nodes.keys():
                try:
                    configs[device] = self.device_config(nodes[device], device, registered=registered)
                except LookupError:
                    continue
            now = time.monotonic()
            self.delivery.refresh(self.delivery_pairs(all_nodes, links, device_ports, configs, interfaces, set(taps)), now)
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

            statuses = self.node_statuses(all_nodes)
            result = {"nodes": statuses, "config_nodes": [
                {"id": node["node_id"], "name": node["name"],
                 "kind": "ovs" if node["node_id"] in switches else "device"}
                for node in all_nodes if node["node_id"] in switches or node["node_id"] in statuses
            ]}
            for link_id, tap, device in links:
                config = configs.get(device)
                streams = {stream["stream_id"]: stream["goose"]["dataset_ref"]
                           for stream in config["publications"] + config["subscriptions"]} if config else {}
                initial = {"show_rate": True, "streams": list(streams)}
                draft = self.draft("link", link_id, {"initial": initial})
                datasets = self.wire.current(tap)
                if draft["revision"]:
                    allowed = {streams.get(name) for name in draft["config"]["streams"]}
                    datasets = [item for item in datasets if item["dataset"] in allowed]
                history = self.tap_history.get(tap)
                result[link_id] = {"sample": history.latest if history else None,
                                   "show_rate": draft["config"]["show_rate"],
                                   "show_datasets": not draft["revision"] or bool(draft["config"]["streams"]),
                                   "datasets": datasets}
            self.metric_links = [{"id": link, "tap": tap, "name": nodes.get(device) or tap}
                                 for link, tap, device in links]
            result["traffic_links"] = sorted(self.metric_links, key=lambda item: (item["name"], item["tap"]))
            result["delivery"] = self.delivery.for_links(now)
            self.map_cached = (now, result)
            return result

    @staticmethod
    def delivery_pairs(nodes, links, device_ports, configs, interfaces, available):
        by_id = {node["node_id"]: node for node in nodes}
        attached = {}
        active_configs = {}
        for link, tap, device in links:
            endpoint = device_ports[link]
            node = by_id.get(device)
            config = configs.get(device)
            if (tap not in available or config is None or node is None or node["status"] != "started"
                    or node["node_type"] != "docker" or endpoint["adapter_number"] != 0
                    or endpoint["port_number"] != 0 or config["device"]["interface"] != "eth0"):
                continue
            mac = next((port.get("mac_address") for port in node["ports"]
                        if port["adapter_number"] == 0 and port["port_number"] == 0), None)
            container = node["properties"].get("container_id")
            if not mac or not container:
                continue
            name = config["device"]["device_id"]
            attached[name] = Attachment(device, node["name"], link, tap, interfaces[tap]["ifindex"],
                                        mac.lower(), container, config["experiment"]["experiment_id"])
            active_configs[name] = config
        return expected_pairs(attached, active_configs)

    def metrics(self, link):
        self.map_telemetry()
        with self.map_lock:
            links = sorted(self.metric_links, key=lambda item: (item["name"], item["tap"]))
            item = next((item for item in links if item["id"] == link), links[0] if links else None)
            history = self.tap_history.get(item["tap"]) if item else None
            now = time.monotonic()
            return {"links": links, "link": item["id"] if item else None, "now": now,
                    "window_s": TapHistory.window, "samples": history.recent(now) if history else [],
                    "delivery": self.delivery.for_links(now, item["id"]) if item else []}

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

    def ovs_port_inventory(self, all_nodes, links, bridge_ports):
        mappings = self.switch_mappings(all_nodes)
        nodes = {entry["node_id"]: entry for entry in all_nodes}
        peers = {}
        for link in links:
            for end in link["nodes"]:
                key = end["node_id"], end["port_number"]
                if key not in mappings:
                    continue
                other = next((peer for peer in link["nodes"] if peer != end), None)
                if other:
                    peer = nodes.get(other["node_id"], {})
                    interface = next((port["name"] for port in peer.get("ports", [])
                                      if port["adapter_number"] == other["adapter_number"]
                                      and port["port_number"] == other["port_number"]), None)
                    peers.setdefault(mappings[key], []).append({
                        "name": peer.get("name", other["node_id"]),
                        "interface": interface or f"адаптер {other['adapter_number']}, порт {other['port_number']}",
                        "status": peer.get("status"),
                    })
        host = {entry["ifname"]: entry for entry in json.loads(remote_run(["ip", "-j", "link", "show"]))}
        mapped = set(mappings.values())
        removable = {name for name, port in self.extra_ports().items() if port["node_id"] == self.args.ovs_node}
        return [
            {"name": name, "in_cloud": name in mapped, "in_bridge": name in bridge_ports,
             "host_status": ("up" if "UP" in host[name].get("flags", []) else "down") if name in host else "missing",
             "peers": peers.get(name, []), "removable": name in removable}
            for name in sorted(mapped | set(bridge_ports) | removable)
        ]

    def current(self, group, item, live=True):
        element = self.identify(group, item)
        links = self.request("links") if group == "node" else [element]
        if group == "node" and item in self.switch_nodes():
            bridge = self.args.bridge
            snapshot = read_bridge(bridge)
            ports = [dict(config, name=name) for name, config in sorted(snapshot.config["ports"].items())]
            return dict(kind="ovs", title=element["name"], status=element["status"], bridge=bridge,
                        ports=ports, initial=snapshot.config, ovs_revision=snapshot.revision,
                        port_inventory=self.ovs_port_inventory(self.request("nodes"), links, snapshot.ports) if live else [])
        if group == "node":
            initial = self.device_config(element["name"], item)
            telemetry = (self.live_device(element["name"],
                                         self.tap_for(item, links, self.switch_mappings(self.request("nodes"))),
                                         initial["subscriptions"],
                                         initial["experiment"]["experiment_id"], initial["publications"])
                         if live and element["status"] == "started"
                         and (initial["publications"] or initial["subscriptions"]) else None)
            return dict(kind="device", title=element["name"], status=element["status"], initial=initial,
                        adapters=element["properties"]["adapters"], telemetry=telemetry)

        nodes = {node["node_id"]: node for node in self.request("nodes")}
        ends = [{"name": nodes[p["node_id"]]["name"], "port": p["label"]["text"]} for p in element["nodes"]]
        ovs_end, tap = self.switch_end(element, self.switch_mappings(nodes.values()))
        streams = []
        if tap:
            device = next(side["node_id"] for side in element["nodes"] if side is not ovs_end)
            try:
                cfg = self.device_config(nodes[device]["name"], device)
                streams = [s["stream_id"] for s in cfg["publications"] + cfg["subscriptions"]]
            except LookupError:
                pass
        current = self.map_telemetry().get(item) if tap and live else None
        rate = current["sample"].get("speed") if current and current["sample"] else None
        if rate is not None and element["nodes"][1] is not ovs_end:
            rate = rate[::-1]
        return dict(kind="link", title=" ↔ ".join(n["name"] for n in ends), ends=ends, tap=tap,
                    capturing=element["capturing"], speed_kbps=rate, datasets=self.wire.current(tap),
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


def handler(panel):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if self.headers.get("Origin") == panel.args.origin:
                self.send_header("Access-Control-Allow-Origin", panel.args.origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            if self.headers.get("Origin") != panel.args.origin:
                return self.reply(403, {"error": "Источник запроса запрещён."})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", panel.args.origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def process(self, save):
            origin = self.headers.get("Origin")
            if (origin or save) and origin != panel.args.origin:
                return self.reply(403, {"error": "Источник запроса запрещён."})
            address = urlsplit(self.path)
            parts = address.path.strip("/").split("/")
            try:
                history_prefix = ["panel", panel.args.project, "history"]
                if not save and parts[:3] == history_prefix:
                    history = History(panel.args.state, panel.args.project)
                    if len(parts) == 3:
                        return self.reply(200, {"runs": history.list_runs()})
                    if len(parts) == 5:
                        return self.reply(200, history.details(*parts[3:]))
                    if len(parts) == 6:
                        path, name, size = history.artifact(parts[3], parts[4], int(parts[5]))
                        return self.download_artifact(path, name, size)
                    raise LookupError("Маршрут истории не найден.")
                if not save and parts == ["panel", panel.args.project, "map"]:
                    return self.reply(200, panel.map_telemetry())
                if not save and parts == ["panel", panel.args.project, "metrics"]:
                    return self.reply(200, panel.metrics(parse_qs(address.query).get("link", [None])[0]))
                if not save and parts == ["panel", panel.args.project, "streams"]:
                    return self.reply(200, panel.stream_catalog())
                if save and parts == ["panel", panel.args.project, "generate-dataset"]:
                    return self.topology_action(
                        lambda body: generate_dataset(body.get("stream"), body.get("counts"),
                                                      seed=body.get("seed"), mtu=body.get("mtu", 1500)),
                        max_bytes=65536,
                    )
                if save and parts == ["panel", panel.args.project, "devices"]:
                    return self.topology_action(panel.add_device)
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "topology":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.change_node(item, body))
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "ovs":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.configure_ovs(item, body), max_bytes=65536)
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] in ("ovs-port", "ovs-port-remove"):
                    item = str(UUID(parts[3]))
                    action = panel.remove_ovs_port if parts[4] == "ovs-port-remove" else panel.add_ovs_port
                    return self.topology_action(lambda body: action(item, body))
                if not save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "link"] and parts[4] == "pcap":
                    return self.download_pcap(str(UUID(parts[3])))
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "link"] and parts[4] == "capture":
                    return self.start_capture(str(UUID(parts[3])))
                if len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "dataset":
                    return self.dataset_command(str(UUID(parts[3])), save, address.query)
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
            except sqlite3.Error:
                return self.reply(503, {"error": "Хранилище истории сейчас недоступно."})
            except (OSError, subprocess.SubprocessError, KeyError):
                return self.reply(502, {"error": "Данные GNS3 или OVS сейчас недоступны."})

        def download_artifact(self, path, name, size):
            try:
                source = path.open("rb")
            except FileNotFoundError as error:
                raise LookupError("Файл прогона недоступен.") from error
            with source:
                if os.fstat(source.fileno()).st_size != size:
                    raise LookupError("Размер сохранённого файла изменился.")
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                try:
                    shutil.copyfileobj(source, self.wfile, length=65536)
                except (BrokenPipeError, ConnectionResetError):
                    pass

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
    panel = Panel(args)
    panel.restore_ovs_ports()
    with ThreadingHTTPServer((args.listen, args.port), handler(panel)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
