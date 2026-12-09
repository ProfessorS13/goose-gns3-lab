"""Serve selection details and saved drafts for the GNS3 Web lab panel."""
import argparse
from collections import OrderedDict
from contextlib import contextmanager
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
import signal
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
from zipfile import BadZipFile

import background_node as bg
import live_background
import live_contract
from live_jobs import Jobs, STATIONARY_UNSUPPORTED, plan as live_plan
from capture_goose_taps import GOOSE_FILTER
from config_core import canonical_bytes, project_hash, validate
from lab_catalog import CatalogConflict, project_action, project_catalog, project_topology, redundancy_projects
from project_files import ProjectUploads, export_project
from gns3_redundancy_web import serve_redundancy
from generate_dataset import generate as generate_dataset, generate_batch
from gns3_autostart import DEVICE_BINARY, has_runtime, interface_flags, launch_runtime, stop_managed_runtime
from lab_delivery import Attachment, DeliveryWindows, expected_pairs, stream_signature
from lab_devices import DEVICE_CONF, DEVICE_NAME, device_lock, enroll_native_devices, read_devices, reserve_device, write_json
from lab_history import History, ScenarioHistory
from lab_qos import (apply_template_policies, change_qos_locked, cleanup as cleanup_qos, read_qos, require_verified,
                     restore_tc_policies)
from lab_metrics import MetricHistory, TapHistory
from nps_cascade_transit import ENDS as NPS_TRANSIT, direct_link, registry_ports, restore_configured, visual_ports
from lab_ovs import (TAP_NAME, apply_bridge, bridge_lock, ensure_tap, members, mirror_directions, ovs, read_bridge,
                     remove_tap, rows, validate_config as validate_ovs)
from live_link import drawing_request
from live_link_probe import ACTIVE_RUN_CODE, discover_container, remote_run, sample
from live_monitor import Display, subscription_snapshot, tal_status, update_data
from offline_review import SavedReview
from ovs_templates import read_template, remap_mirror, template_ports
import project_qos
import stand_console
from reconcile_goose_capture import clock_snapshot
from run_scenario import EVENT_WINDOW, load_scenario, scenario_script, script_document, validate_values
from scenario_lifecycle import ScenarioRuns, TERMINAL
from scenario_traffic import validate_traffic
from timed_scenario import DEFAULT_DEADLINES_US, runtime_config, validate_deadlines


TEMPLATE_LOCK = Lock()


def tap_readings():
    before = time.monotonic()
    raw = remote_run(["ip", "-j", "-s", "link", "show"])
    sampled_at = (before + time.monotonic()) / 2
    interfaces = {row["ifname"]: row for row in json.loads(raw)
                  if row.get("master") == "ovs-system" and "UP" in row.get("flags", ())}
    limits = {}
    if interfaces:
        try:
            result = subprocess.run(["tc", "-j", "-d", "class", "show"], capture_output=True,
                                    check=True, text=True, timeout=1)
            for row in json.loads(result.stdout):
                name = row.get("dev")
                if name not in interfaces or row.get("class") != "htb" or row.get("root") is not True:
                    continue
                rate, ceil = row.get("rate"), row.get("ceil")
                valid = (name not in limits and row.get("handle") == "1:1" and
                         type(rate) is int and type(ceil) is int and rate == ceil and rate > 0)
                limits[name] = 8 * rate if valid else None
        except (AttributeError, OSError, TypeError, ValueError, subprocess.SubprocessError):
            limits.clear()
    return sampled_at, interfaces, limits


class ScenarioConflict(ValueError):
    pass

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


def project_stream_profile(root, configs):
    """Prefer the source model identified by the registered runtime documents."""
    sources = {}
    published = []
    referenced = []
    for config in configs:
        key = (config["project_id"], config["source_project_sha256"])
        sources[key] = sources.get(key, 0) + 1
        published.extend(config["publications"])
        referenced.extend((*config["publications"], *config["subscriptions"]))

    candidates = []
    for path in sorted((root / "configs").glob("project*.json")):
        try:
            model = json.loads(path.read_bytes())
            identity = (model["project_id"], project_hash(model))
            if identity in sources and model["streams"]:
                candidates.append((sources[identity], path.name, model["streams"][0], identity[1]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if candidates:
        _, filename, template, digest = min(candidates, key=lambda match: (-match[0], match[1]))
        source = {"kind": "project-config", "name": filename, "sha256": digest}
    elif published:
        # A project may have been imported without its source document.
        template = min(published, key=lambda stream: (stream["publisher"], stream["stream_id"]))
        source = {"kind": "project-publication", "name": template["publisher"]}
    else:
        return None

    source["stream_id"] = template["stream_id"]
    goose = template["goose"]
    return {
        "source": source, "template": template,
        "address_pool": {
            "appid_first": goose["appid"], "appid_last": 65535, "mac_prefix": "01:0c:cd:01:00:",
            "mac_first": int(goose["destination_mac"][-2:], 16), "mac_last": 255, "step": 1,
        },
        "occupied": {
            "appids": sorted({s["goose"]["appid"] for s in referenced}),
            "macs": sorted({s["goose"]["destination_mac"].lower() for s in referenced}),
            "stream_ids": sorted({s["stream_id"] for s in referenced}),
            "gocb_refs": sorted({s["goose"]["gocb_ref"] for s in referenced}),
        },
    }


def preserve_runtime_values(before, edited, field=None):
    """Keep the saved representation of unchanged values across a browser JSON round trip."""
    if isinstance(edited, dict):
        before = before if isinstance(before, dict) else {}
        keys = [k for k in before if k in edited] + [k for k in edited if k not in before]
        result = {k: (edited[k] if k == "initial" and before.get("type") != edited.get("type")
                      else preserve_runtime_values(before.get(k), edited[k], k)) for k in keys}
        # A browser also sends a whole-valued new or edited FLOAT32 as a JSON integer.
        if (field == "signal" and edited["type"] == "FLOAT32" and type(edited["initial"]) is int
                and (before.get("type") != "FLOAT32" or before.get("initial") != edited["initial"])):
            result["initial"] = float(edited["initial"])
        return result
    if isinstance(edited, list):
        before = before if isinstance(before, list) else []
        if field in ("publications", "subscriptions", "dataset"):
            def identity(item):
                return item["name"] if field == "dataset" else (item["publisher"], item["stream_id"])
            prior = {identity(item): item for item in before}
            row_kind = "signal" if field == "dataset" else None
            return [preserve_runtime_values(prior.get(identity(item)), item, row_kind) for item in edited]
        return [preserve_runtime_values(before[i], item) if i < len(before) else item
                for i, item in enumerate(edited)]
    # JSON.stringify(5.0) emits 5. A changed signal type retains its supplied initial value above.
    if type(before) in (int, float) and type(edited) in (int, float) and before == edited:
        return before
    return edited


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


def json_member_positions(text, start):
    """Positions of the key, value, value end and following delimiter in a validated JSON object."""
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"[ \t\r\n]*")
    current = whitespace.match(text, start + 1).end()
    positions = {}
    while text[current] != "}":
        key, key_end = decoder.raw_decode(text, current)
        if key in positions:
            raise ValueError(f"Повтор ключа в реестре портов: {key}")
        colon = whitespace.match(text, key_end).end()
        value_start = whitespace.match(text, colon + 1).end()
        _, end = decoder.raw_decode(text, value_start)
        delimiter = whitespace.match(text, end).end()
        positions[key] = (current, value_start, end, delimiter)
        if text[delimiter] == "}":
            break
        current = whitespace.match(text, delimiter + 1).end()
    return positions


def write_port_entry(path, bridge, name, entry, *, reserve=False):
    """Edit a single port under ovs_edit. Preserve the bytes of other registry members."""
    try:
        # read_text with universal newlines would change historical CRLF bytes.
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        if not reserve:
            raise
        write_json(path, {"bridge":bridge, "ports":{name:entry}, "_remove_if_empty":True})
        return
    data = json.loads(text)
    if data.get("bridge") != bridge or not isinstance(data.get("ports"), dict):
        raise ValueError("Реестр портов не соответствует выбранному мосту.")
    ports = data["ports"]
    if reserve and name in ports:
        raise ValueError(f"{name}: имя уже зарезервировано в реестре этого моста.")
    if not reserve and name not in ports:
        raise ValueError(f"{name}: запись порта исчезла из реестра.")
    if not reserve and ports[name] == entry:
        return
    if (entry is None and len(ports) == 1 and data.get("_remove_if_empty") is True
            and set(data) == {"bridge", "ports", "_remove_if_empty"}):
        path.unlink()
        return
    outer = json_member_positions(text, len(text)-len(text.lstrip()))
    open_brace = outer["ports"][1]
    fields = json_member_positions(text, open_brace)
    if reserve:
        # Insert before the original whitespace. Removing this member and its comma
        # is the exact inverse even when the previous ports object was empty.
        key = json.dumps(name, ensure_ascii=False)
        encoded = json.dumps(entry, ensure_ascii=False, allow_nan=False)
        start = end = open_brace + 1
        replacement = key + ": " + encoded + ("," if fields else "")
    else:
        start, value_start, end, delimiter = fields[name]
        if entry is not None:
            start = value_start
            replacement = json.dumps(entry, ensure_ascii=False, allow_nan=False)
        else:
            replacement = ""
            if text[delimiter] == ",":
                end = delimiter + 1
            elif len(fields) > 1:
                start = list(fields.values())[-2][3]
    updated = (text[:start] + replacement + text[end:]).encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(updated)
            out.close()
            tmp.chmod(path.stat().st_mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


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
        self.switch_registry = self.args.state / self.args.project / "ovs-switches.json"
        self.switch_templates = self.args.state / "ovs-templates"
        self.switch_presets = self.args.root / "configs/switches/presets"
        self.scenario_dir = self.args.state / self.args.project / "scenarios"
        self.scenario_lock = Lock()
        self.metric_history = MetricHistory(self.args.state, self.args.project)
        self.port_load = stand_console.PortLoadSampler()
        self.scenario_runs = ScenarioRuns(self)

    def added_switches(self):
        try:
            return json.loads(self.switch_registry.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def switch_bridge(self, item):
        if item == self.args.ovs_node or any(port["node_id"] == item for port in self.extra_ports().values()):
            return self.args.bridge
        if switch := self.added_switches().get(item):
            return switch["bridge"]
        raise LookupError("Коммутатор не привязан к мосту OVS.")

    def port_registry_for(self, item):
        return (self.port_registry if item == self.args.ovs_node
                else self.port_registry.with_name(f"ovs-ports-{item}.json"))

    def extra_ports(self, item=None):
        path = self.port_registry_for(item or self.args.ovs_node)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        bridge = self.args.bridge if path == self.port_registry else self.added_switches().get(item, {}).get("bridge")
        if data.get("bridge") != bridge:
            return {}
        return registry_ports(self.args.project, data["ports"])

    def switch_nodes(self):
        return {self.args.ovs_node, *self.added_switches(), *(port["node_id"] for port in self.extra_ports().values())}

    def restore_ovs_ports(self):
        main_taps = set()
        for name, port in self.extra_ports().items():
            if port.get("deleting"):
                continue
            try:
                ensure_tap(self.args.bridge, name)
                main_taps.add(name)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                logging.warning("Не удалось восстановить TAP %s: %s", name, error)
        if main_taps:
            try:
                restore_tc_policies(self.args.bridge, main_taps)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                logging.warning("Не удалось восстановить очереди OVS %s: %s", self.args.bridge, error)
        for item, switch in self.added_switches().items():
            bridge = switch["bridge"]
            try:
                self.verify_switch_owner(item, bridge)
                taps = {name for name, port in self.extra_ports(item).items() if not port.get("deleting")}
                for name in sorted(taps):
                    ensure_tap(bridge, name)
                restore_tc_policies(bridge, taps)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                logging.warning("Не удалось восстановить OVS %s: %s", bridge, error)
        try:
            restore_configured(self.args.project)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            logging.warning("Не удалось восстановить межмостовой veth каскада: %s", error)

    def verify_switch_owner(self, item, bridge):
        info, = rows("Bridge", ("external_ids",), [bridge])
        if (info["external_ids"].get("goose-project"), info["external_ids"].get("goose-node")) != (
                self.args.project, item):
            raise ValueError("Мост OVS принадлежит другому проекту.")

    def scenario_bridges(self, nodes):
        on_map = {node["node_id"] for node in nodes if node["node_type"] == "cloud"}
        bridges = {self.args.bridge: self.args.ovs_node}
        for item, switch in sorted(self.added_switches().items()):
            if item in on_map:
                bridge = switch["bridge"]
                self.verify_switch_owner(item, bridge)
                if bridge in bridges:
                    raise ValueError(f"{bridge}: мост связан с несколькими коммутаторами проекта.")
                bridges[bridge] = item
        return bridges

    def kernel_link(self, nodes, bridges=None):
        link = direct_link(self.args.project)
        if not link:
            return None
        bridges = self.scenario_bridges(nodes) if bridges is None else bridges
        names = {node["node_id"]: node["name"] for node in nodes}
        ends = []
        for end in link["ends"]:
            node_id = bridges.get(end["bridge"])
            if node_id not in names:
                raise ValueError(f"{end['bridge']}: у моста нет узла на схеме проекта.")
            ends.append({**end, "node_id": node_id, "name": names[node_id]})
        return {**link, "ends": ends}

    def scenario_ports(self, nodes, bridges):
        node_bridges = {item: bridge for bridge, item in bridges.items()}
        node_bridges.update({port["node_id"]: self.args.bridge
                             for port in self.extra_ports().values() if not port.get("deleting")})
        snapshots = {bridge: read_bridge(bridge) for bridge in bridges}
        mappings = self.switch_mappings(nodes)
        kernel = self.kernel_link(nodes, bridges)
        direct_ports = {e["tap"]: e["bridge"] for e in kernel["ends"]} if kernel else {}
        for _, direct, bridge in NPS_TRANSIT:
            snapshot = snapshots.get(bridge)
            if (snapshot and direct in snapshot.ports and direct not in mappings.values()
                    and direct not in direct_ports):
                raise ValueError(f"{bridge}: прямой транзит OVS недоступен. Восстановите пару veth.")
        tap_bridges = {}
        for (item, _), tap in mappings.items():
            bridge = node_bridges.get(item)
            if bridge is None or tap not in snapshots[bridge].ports:
                continue
            if tap in tap_bridges:
                raise ValueError(f"{tap}: TAP связан с несколькими портами схемы.")
            tap_bridges[tap] = bridge
        for tap, bridge in direct_ports.items():
            if tap not in snapshots[bridge].ports or tap in tap_bridges:
                raise ValueError(f"{tap}: состав портов veth не соответствует схеме.")
            tap_bridges[tap] = bridge
        return snapshots, tap_bridges

    @contextmanager
    def ovs_edit(self, bridge):
        with self.scenario_runs.lock, self.topology_lock, self.ovs_lock:
            active = self.scenario_runs.status()
            if active and active["status"] not in TERMINAL:
                raise ValueError("Дождитесь завершения прогона перед изменением OVS.")
            with bridge_lock(bridge):
                yield

    def list_switch_templates(self):
        templates = {}
        identifiers = {path.stem for directory in (self.switch_presets, self.switch_templates)
                       for path in directory.glob("*.json") if path.is_file()}
        for identifier in sorted(identifiers):
            try:
                key = str(UUID(identifier))
                if key in templates:
                    continue
                data = read_template(self.switch_templates, key, presets=self.switch_presets)
                templates[key] = {"id": key, "name": data["name"], "count": len(data["ports"])}
            except (LookupError, ValueError, KeyError, TypeError) as error:
                logging.warning("Недоступный шаблон OVS %s: %s", identifier, error)
        return {"templates": sorted(templates.values(), key=lambda item: item["name"].casefold())}

    @staticmethod
    def switch_name(value):
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 48 or not value.strip().isprintable():
            raise ValueError("Введите имя длиной от 1 до 48 печатных символов.")
        return value.strip()

    def save_switch_template(self, item, body):
        if set(body) != {"name"}:
            raise ValueError("Укажите имя шаблона.")
        name = self.switch_name(body["name"])
        bridge = self.switch_bridge(item)
        with self.topology_lock, self.ovs_lock:
            node = self.identify("node", item)
            known = ({self.args.ovs_node, *(port["node_id"] for port in self.extra_ports().values())}
                     if bridge == self.args.bridge else {item})
            nodes = self.request("nodes")
            mappings = [port for entry in nodes if entry["node_id"] in known
                        for port in entry["properties"].get("ports_mapping", [])]
            if direct := self.kernel_link(nodes):
                for end in direct["ends"]:
                    if end["bridge"] == bridge:
                        mappings.append({"name":end["tap"], "interface":end["tap"], "type":"tap",
                                         "port_number":project_qos.extra_ordinal(mappings)})
            snapshot = read_bridge(bridge)
            if len(snapshot.mirrors) > int(snapshot.mirror is not None):
                raise ValueError("На мосту есть зеркало, созданное вне панели. Сохранение было бы неполным.")
            qos = read_qos(bridge, counters=True).public
            require_verified(qos)
            ports, mirror = template_ports(snapshot.config, qos["port_configs"], mappings,
                                           sources=qos.get("setting_sources"))
            identifier = str(uuid4())
            with TEMPLATE_LOCK:
                if any(item["name"].casefold() == name.casefold() for item in self.list_switch_templates()["templates"]):
                    raise ValueError("Шаблон с таким именем уже есть. Укажите новое имя.")
                write_json(self.switch_templates / f"{identifier}.json",
                           {"version": 1, "name": name, "ports": ports, "mirror": mirror})
            return {"id": identifier, "name": name, "count": len(ports), "source": node["name"]}

    def create_switch(self, body):
        if set(body) not in ({"name", "x", "y", "count"}, {"name", "x", "y", "template"}):
            raise ValueError("Выберите сохранённые параметры или укажите число портов.")
        name = re.sub(r"\s+", "-", self.switch_name(body["name"]))
        x, y = body["x"], body["y"]
        if any(type(value) is not int or abs(value) > 50000 for value in (x, y)):
            raise ValueError("Недопустимая позиция на карте.")
        if "template" in body:
            template = read_template(self.switch_templates, body["template"], presets=self.switch_presets)
            spec = template["ports"]
            mirror = template["mirror"]
            self.adapter_count(len(spec))
        else:
            count = self.adapter_count(body["count"])
            spec = [{"label": f"Порт {index + 1}", "settings": None, "qos": None} for index in range(count)]
            mirror = None
        with self.ovs_edit(self.args.bridge):
            nodes = self.request("nodes")
            if any(node["name"].casefold() == name.casefold() for node in nodes):
                raise ValueError("Имя уже используется на схеме.")
            original = next((node for node in nodes if node["node_id"] == self.args.ovs_node), None)
            if original is None:
                raise LookupError("Основной OVS проекта недоступен.")
            identifier = str(uuid4())
            prefix = identifier.replace("-", "")
            bridge = f"br-s{prefix[:10]}"
            taps = {index: f"tap-s{prefix[:8]}{index:02x}" for index in range(len(spec))}
            mappings = [{"name": row["label"], "interface": taps[index], "type": "tap", "port_number": index}
                        for index, row in enumerate(spec)]
            registry = self.added_switches()
            if (bridge in ovs("list-br").splitlines() or
                    any((Path("/sys/class/net") / tap).exists() for tap in taps.values())):
                raise ValueError("Не удалось зарезервировать уникальные интерфейсы. Повторите создание.")
            ovs("add-br", bridge, "--", "set", "Bridge", bridge,
                f"external_ids:goose-project={self.args.project}", f"external_ids:goose-node={identifier}")
            try:
                for tap in taps.values():
                    ensure_tap(bridge, tap)
                snapshot = read_bridge(bridge)
                desired = {"ports": {tap: ({"priority_tags": "never", **settings}
                                          if (settings := spec[index]["settings"]) else snapshot.config["ports"][tap])
                                     for index, tap in taps.items()},
                           "mirror": remap_mirror(mirror, taps)}
                if errors := validate_ovs(desired, snapshot.config):
                    raise ValueError(" ".join(errors))
                apply_bridge(snapshot, desired)
                if read_bridge(bridge).config != desired:
                    raise ValueError("OVS не подтвердил параметры нового коммутатора.")
                policies = {tap: {"port": tap, **spec[index]["qos"]}
                            for index, tap in taps.items() if spec[index]["qos"]}
                if policies:
                    apply_template_policies(bridge, policies, sources={
                        tap: spec[index]["qos_sources"] for index, tap in taps.items() if "qos_sources" in spec[index]})
                write_json(self.port_registry_for(identifier), {"bridge": bridge,
                           "ports": {tap: {"node_id": identifier} for tap in taps.values()}})
                registry[identifier] = {"bridge": bridge}
                write_json(self.switch_registry, registry)
            except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
                self.discard_new_switch(identifier, bridge, taps.values())
                self.port_registry_for(identifier).unlink(missing_ok=True)
                raise
            try:
                return self.controller("nodes", "POST", {
                    "node_id": identifier, "node_type": "cloud", "compute_id": original["compute_id"],
                    "name": name, "x": x, "y": y, "symbol": ":/symbols/classic/ethernet_switch.svg",
                    "properties": {"ports_mapping": mappings},
                })
            except HTTPError as error:
                if 400 <= error.code < 500:
                    self.discard_new_switch(identifier, bridge, taps.values())
                    del registry[identifier]
                    write_json(self.switch_registry, registry)
                    self.port_registry_for(identifier).unlink(missing_ok=True)
                raise

    def discard_new_switch(self, item, bridge, taps):
        try:
            self.verify_switch_owner(item, bridge)
            policies = read_qos(bridge).policies
            for tap in taps:
                remove_tap(bridge, tap)
            ovs("del-br", bridge)
            cleanup_qos(policies, policies)
        except (OSError, ValueError, subprocess.SubprocessError):
            logging.exception("Не удалось откатить создание нового моста %s", bridge)

    def add_ovs_port(self, item, body):
        bridge = self.switch_bridge(item)
        owner = self.args.ovs_node if bridge == self.args.bridge else item
        registry = self.port_registry_for(owner)
        name = body.get("name")
        if set(body) != {"name"} or not isinstance(name, str) or not TAP_NAME.fullmatch(name):
            raise ValueError("Укажите имя вида tap-monitor, до 15 символов.")
        with self.ovs_edit(bridge):
            existing = self.request("nodes")
            main = next((node for node in existing if node["node_id"] == owner), None)
            if not main:
                raise LookupError("Исходный коммутатор отсутствует в проекте.")
            saved = self.extra_ports(owner)
            port_mappings = main["properties"].get("ports_mapping", [])
            if name not in saved:
                used = read_bridge(bridge).ports
                if name in used or (Path("/sys/class/net") / name).exists() or any(
                    entry.get("interface") == name or (node["node_id"] == owner
                        and entry.get("name", "").casefold() == name.casefold()) for node in existing
                    for entry in node.get("properties", {}).get("ports_mapping", [])
                ):
                    raise ValueError(f"{name}: имя порта уже используется.")
                saved[name] = {"node_id": owner}
                write_port_entry(registry, bridge, name, saved[name], reserve=True)
            if saved[name].get("deleting"):
                raise ValueError(f"{name}: сначала завершите удаление порта.")
            identifier = saved[name]["node_id"]
            if identifier != owner:
                raise ValueError(f"{name}: порт уже привязан к отдельной точке подключения.")
            ensure_tap(bridge, name)
            if not any(entry["type"] == "tap" and entry["interface"] == name for entry in port_mappings):
                number = max((port["port_number"] for port in port_mappings), default=-1) + 1
                port = {"name": name, "interface": name, "type": "tap", "port_number": number}
                self.controller(f"nodes/{identifier}", "PUT",
                                {"properties": {"ports_mapping": [*port_mappings, port]}})
            return self.ovs_port_result(name, owner)

    def remove_ovs_port(self, item, body):
        bridge = self.switch_bridge(item)
        registry = self.port_registry_for(item)
        name = body.get("name")
        if set(body) != {"name"} or not isinstance(name, str) or not TAP_NAME.fullmatch(name):
            raise ValueError("Укажите имя порта TAP.")
        with self.ovs_edit(bridge):
            saved = self.extra_ports(item)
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
            snapshot = read_bridge(bridge)
            ovs_port = snapshot.ports.get(name)
            if ovs_port and read_qos(bridge).has_egress_policy(name):
                raise ValueError(f"{name}: сначала отключите выходной QoS порта.")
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
            write_port_entry(registry, bridge, name, saved[name])
            remove_tap(bridge, name)
            # The mapping was detached while the TAP still existed. A partial
            # compute update refreshes Cloud.interfaces without resending NIO mappings.
            cloud = self.controller(f"nodes/{item}", "PUT", {"properties": {"name": main["name"]}})
            interfaces = cloud.get("properties", {}).get("interfaces")
            if not isinstance(interfaces, list) or any(row["name"] == name for row in interfaces):
                raise ValueError(f"{name}: GNS3 не подтвердил удаление TAP из списка интерфейсов.")
            write_port_entry(registry, bridge, name, None)
            return self.ovs_port_result(name, item)

    def ovs_port_result(self, name, item):
        snapshot = read_bridge(self.switch_bridge(item))
        nodes = self.request("nodes")
        return {"name": name, "node_id": item, "initial": snapshot.config,
                "ovs_revision": snapshot.revision,
                "port_inventory": self.ovs_port_inventory(nodes, self.request("links"), snapshot.ports, item)}

    def rename_ovs_port(self, item, body):
        if item not in self.switch_nodes():
            raise LookupError("Коммутатор не привязан к мосту OVS.")
        tap, expected, label = (body.get(key) for key in ("name", "previous", "label"))
        if (set(body) != {"name", "previous", "label"} or not isinstance(tap, str)
                or not TAP_NAME.fullmatch(tap) or not isinstance(expected, str) or not isinstance(label, str)):
            raise ValueError("Укажите TAP, текущее и новое имя порта.")
        label = label.strip()
        if not 1 <= len(label) <= 48 or not label.isprintable():
            raise ValueError("Имя порта должно содержать от 1 до 48 печатных символов.")
        with self.ovs_edit(self.switch_bridge(item)):
            node = self.request(f"nodes/{item}")
            mappings = node["properties"].get("ports_mapping", [])
            matches = [port for port in mappings if port["type"] == "tap" and port["interface"] == tap]
            if len(matches) != 1:
                raise LookupError(f"{tap}: порт не привязан к выбранному элементу.")
            port = matches[0]
            if port["name"] != expected:
                raise ValueError("Имя порта уже изменилось. Перечитайте настройки OVS.")
            if any(other is not port and label.casefold() in (other["name"].casefold(), other["interface"].casefold())
                   for other in mappings):
                raise ValueError("Такое имя уже используется на этом коммутаторе.")
            if label != expected:
                mappings = [dict(entry, name=label) if entry is port else entry for entry in mappings]
                self.controller(f"nodes/{item}", "PUT", {"properties": {"ports_mapping": mappings}})
            return self.ovs_port_result(tap, item)

    def enroll(self, nodes):
        return enroll_native_devices(self.args.state, self.args.project, nodes, self.baseline,
                                     self.template_path, self.args.image)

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
        url = f"{self.args.gns3}/v2/projects/{self.args.project}/{suffix}".rstrip("/")
        # A bulk transition includes the shutdown/startup of every Docker node.
        timeout_s = 90 if method == "POST" and suffix in {"nodes/stop", "nodes/start"} else 30
        return drawing_request(url, method, data,
                               open_url=lambda request, timeout: urlopen(request, timeout=max(timeout, timeout_s)))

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
                    "properties": {"image": self.args.image, "adapters": adapters, "start_command": "/bin/bash"},
                })
            except HTTPError as error:
                if 400 <= error.code < 500:
                    path.unlink(missing_ok=True)
                raise

    def change_node(self, item, body, event=None):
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
                    item, node["name"], body["apply_config"], expected=body.get("preview_token"), event=event)}
            if set(body) != {"adapters"}:
                raise ValueError("Укажите действие или количество адаптеров.")
            count = self.adapter_count(body["adapters"])
            if node["status"] != "stopped":
                raise ValueError("Остановите узел GNS3 перед изменением числа адаптеров.")
            for link in self.request("links"):
                if any(end["node_id"] == item and end["adapter_number"] >= count for end in link["nodes"]):
                    raise ValueError("Сначала отсоедините линии от удаляемых адаптеров.")
            return self.controller(f"nodes/{item}", "PUT", {"properties": {"adapters": count}})

    def apply_device_draft(self, item, name, revision, *, preview=False, expected=None, event=None):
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
            config = preserve_runtime_values(initial, config)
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
            if event is not None:
                event["node"] = name
                event["changes"] = self.config_changes(targets)
            self.apply_configs(targets, records, event)
            return {"config": config, "updated_subscribers": len(targets) - 1}

    @staticmethod
    def config_changes(targets):
        changes = []
        for node, before, after in targets.values():
            for section in ("publications", "subscriptions"):
                old = {(stream["publisher"], stream["stream_id"]): stream for stream in before[section]}
                new = {(stream["publisher"], stream["stream_id"]): stream for stream in after[section]}
                for key in sorted(old.keys() | new.keys()):
                    previous, current = old.get(key), new.get(key)
                    if previous == current:
                        continue
                    properties = (previous.keys() | current.keys()) if previous and current else {"stream"}
                    for name in sorted(properties):
                        a = previous.get(name) if previous and current else previous
                        b = current.get(name) if previous and current else current
                        context = {"node": node["name"], "section": section, "stream": key[1], "publisher": key[0]}
                        if name == "goose":
                            for parameter in sorted(a.keys() | b.keys()):
                                if a.get(parameter) != b.get(parameter):
                                    changes.append({**context, "field": parameter,
                                                    "before": a.get(parameter), "after": b.get(parameter)})
                            continue
                        if a != b:
                            changes.append({**context, "field": name, "before": a, "after": b})
            for key in sorted((before.keys() & after.keys()) - {"publications", "subscriptions"}):
                if before[key] != after[key]:
                    changes.append({"node": node["name"], "field": key, "before": before[key], "after": after[key]})
        return changes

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

    def apply_configs(self, targets, records, event=None):
        binary = self.args.runtime_binary or self.args.root / "runtime/goose-device-live.2"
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
                if event is not None:
                    prior = event["_expected_runtimes"].get(identifier)
                    if not prior or prior["container"] != container:
                        raise ValueError(f"{node['name']}: начните отдельную запись для нового контейнера GOOSE.")
                    if prior["run"]:
                        observed = remote_run(["docker", "exec", "-i", container, "python3", "-",
                                               "/opt/goose-device/artifacts/logs", "/proc", node["name"]],
                                              source=ACTIVE_RUN_CODE).strip()
                        if observed != prior["run"] or runtime_config(prior) != old:
                            raise ValueError(f"{node['name']}: текущий запуск или конфигурация отличаются от снимка записи.")
                    elif has_runtime(container):
                        raise ValueError(f"{node['name']}: появился GOOSE-процесс вне записи.")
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
            versions = {}
            try:
                for identifier, (container, old_file, new_file) in pending.items():
                    node, old, new = targets[identifier]
                    if event is not None:
                        event["runtime_touched"] = True
                        if "transition_start_ns" not in event:
                            event["transition_start_ns"] = time.time_ns()
                    stop_managed_runtime(container)
                    touched.append(identifier)
                    run = self.start_configured_runtime(container, node["name"], new, new_file, binary)
                    if event is not None:
                        target = {"name": node["name"], "container": container, "run": run}
                        if run and runtime_config(target) != new:
                            raise ValueError(f"{node['name']}: запущенная конфигурация отличается от сохранённой.")
                        log = f"/opt/goose-device/artifacts/logs/{new['experiment']['experiment_id']}/{node['name']}/{run}.log"
                        versions[identifier] = {"target": target, "config": new, "log": log if run else None}
                for identifier, (_, old, new) in targets.items():
                    if new != old:
                        path = self.args.state / self.args.project / "devices" / f"{identifier}.json"
                        write_json(path, new)
                        persisted.append((identifier, path))
                if event is not None:
                    event["_runtime_updates"] = versions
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
                    return run
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.15)
        raise ValueError(f"{name}: запуск новой конфигурации не подтверждён.")

    def stream_catalog(self, *, include_nodes=False, include_profile=False):
        nodes = self.request("nodes")
        registered = self.enroll(nodes)
        streams = []
        configs = []
        for node in nodes:
            if node["node_type"] != "docker":
                continue
            try:
                config = self.device_config(node["name"], node["node_id"], registered=registered)
            except LookupError:
                continue
            configs.append(config)
            for stream in config["publications"]:
                streams.append(dict(stream, node_id=node["node_id"]) if include_nodes else stream)
        template = json.loads(self.template_path.read_text(encoding="utf-8"))["publications"][0]
        catalog = {"streams": sorted(streams, key=lambda stream: (stream["publisher"], stream["stream_id"])),
                   "template": template}
        if include_profile:
            catalog["project_profile"] = project_stream_profile(self.args.root, configs)
        return catalog

    def scenarios(self):
        scenarios = []
        for path in self.scenario_dir.glob("*.json"):
            item = json.loads(path.read_text(encoding="utf-8"))
            scenarios.append({"id": path.stem, "name": item["scenario"]["name"]})
        return {"scenarios": sorted(scenarios, key=lambda item: (item["name"].casefold(), item["id"])),
                "streams": self.stream_catalog(include_nodes=True)["streams"], "deadline_defaults": DEFAULT_DEADLINES_US,
                "window_defaults": dict(EVENT_WINDOW)}

    def scenario(self, identifier):
        try:
            result = json.loads((self.scenario_dir / f"{identifier}.json").read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise LookupError("Сценарий не найден.") from error
        if "script" not in result:
            result["script"] = scenario_script(result["scenario"])
        return result

    def scenario_revision(self, identifier, revision):
        stored = self.scenario(identifier)
        if type(revision) is not int or revision != stored["revision"]:
            raise ScenarioConflict("Сценарий изменился. Откройте актуальную версию.")
        return stored

    def checked_scenario(self, identifier, revision):
        stored = self.scenario_revision(identifier, revision)
        representation = {"source": stored["source"]} if "source" in stored else {"script": stored["script"]}
        return self.save_scenario({"name": stored["scenario"]["name"], "revision": revision, **representation},
                                  check=True)

    def artificial_delays(self, links=None, nodes=None):
        links = self.request("links") if links is None else links
        nodes = self.request("nodes") if nodes is None else nodes
        mappings = self.switch_mappings(nodes)
        taps = {tap for link in links if (tap := self.switch_end(link, mappings)[1])}
        if kernel := self.kernel_link(nodes):
            taps.update(end["tap"] for end in kernel["ends"])
        delays = [f"фильтр задержки на линии {link['link_id'][:8]}" for link in links
                  if any(link.get("filters", {}).get("delay", []))]
        qdiscs = json.loads(remote_run(["tc", "-j", "qdisc", "show"]))
        delays.extend(f"NetEm на {tap}" for tap in sorted({row.get("dev") for row in qdiscs
                                                         if row["kind"] == "netem"} & taps))
        return delays

    def prepare_experiment(self, scenario, pair, traffic):
        if pair is not None and (not isinstance(pair, dict) or set(pair) != {"publisher", "subscriber", "stream"}
                or any(not isinstance(value, str) or not value for value in pair.values())
                or pair["publisher"] == pair["subscriber"]):
            raise ValueError("Выберите поток GOOSE и отдельного подписчика.")
        nodes = self.request("nodes")
        registered = self.enroll(nodes)
        links = self.request("links")
        mappings = self.switch_mappings(nodes)
        bridges = self.scenario_bridges(nodes)
        snapshots, tap_bridges = self.scenario_ports(nodes, bridges)
        inventory = {port["name"]: port for bridge, item in bridges.items()
                     for port in self.ovs_port_inventory(nodes, links, snapshots[bridge].ports, item)
                     if tap_bridges.get(port["name"]) == bridge}
        all_qos = {bridge: read_qos(bridge, counters=True).public for bridge in bridges}
        qos_ports = {port: config for qos in all_qos.values() for port, config in qos["port_configs"].items()
                     if port in tap_bridges}
        mirror_outputs = {tap for tap, bridge in tap_bridges.items()
                          if any(snapshots[bridge].ports[tap]["_uuid"] in members(mirror["output_port"])
                                 for mirror in snapshots[bridge].mirrors)}
        checks = []

        def check(label, level, detail):
            checks.append({"label": label, "level": level, "detail": detail})

        for bridge, qos in all_qos.items():
            try:
                require_verified(qos)
            except ValueError as error:
                check("Выходной QoS", "error", f"{bridge}: {error}")

        devices = {node["name"]: node for node in nodes if node["node_type"] == "docker"}
        configs, paths = {}, {}
        foreground = {pair["publisher"], pair["subscriber"]} if pair else set()
        background = {traffic["source"], traffic["target"]} if traffic else set()
        is_nps = self.args.project in bg.PORTS
        participants = (foreground if pair else devices.keys() - ({bg.NAME} if is_nps else set())) | background
        for name in sorted(participants):
            node = devices.get(name)
            try:
                if node is None:
                    raise LookupError
                if is_nps and name == bg.NAME and name in background - foreground:
                    bg.verify_node(self.args.project, node)
                else:
                    configs[name] = self.device_config(name, node["node_id"], registered=registered)
            except ValueError as error:
                check(name, "error", str(error))
                continue
            except LookupError:
                check(name, "error" if name in foreground | background else "warn",
                      "Устройство отсутствует или не привязано к конфигурации GOOSE.")
                continue
            attached = []
            for link in links:
                if any(end["node_id"] == node["node_id"] for end in link["nodes"]):
                    _, tap = self.switch_end(link, mappings)
                    if tap:
                        attached.append((tap, link))
            if len(attached) != 1:
                check(name, "error", "Нужна одна Ethernet-линия к зарегистрированному мосту. Проверьте схему.")
                continue
            tap, link = attached[0]
            if tap not in tap_bridges:
                check(name, "error", f"{tap} не входит в зарегистрированный мост OVS этого проекта.")
                continue
            if inventory.get(tap, {}).get("host_status") != "up" or link.get("suspend"):
                check(name, "error", f"{tap} недоступен. Проверьте линию и состояние порта в инспекторе OVS.")
                continue
            bridge = tap_bridges[tap]
            if is_nps and name == bg.NAME and (bridge, tap) != bg.PORTS[self.args.project][1:]:
                check(name, "error", "Генератор фона подключён к другому выходу OVS.")
                continue
            paths[name] = {"tap": tap, "label": inventory[tap]["label"], "link": link["link_id"], "bridge": bridge,
                           "vlan": snapshots[bridge].config["ports"][tap],
                           "publications": len(configs.get(name, {}).get("publications", [])),
                           "subscriptions": len(configs.get(name, {}).get("subscriptions", []))}

        transit_nodes = {node["node_id"] for node in nodes if node["node_type"] in {"ethernet_hub", "ethernet_switch"}}
        transit = {}
        if kernel := self.kernel_link(nodes, bridges):
            far, near = kernel["ends"]
            if all(end["tap"] not in mirror_outputs for end in (far, near)):
                transit = {far["bridge"]: {near["bridge"]}, near["bridge"]: {far["bridge"]}}
        for link in links:
            if link.get("suspend") or link.get("link_type", "ethernet") != "ethernet" or len(link["nodes"]) != 2:
                continue
            ends = []
            for end in link["nodes"]:
                item = end["node_id"]
                tap = mappings.get((item, end["port_number"]))
                ends.append(tap_bridges[tap] if tap in tap_bridges and tap not in mirror_outputs
                            and inventory.get(tap, {}).get("host_status") == "up"
                            else item if item in transit_nodes else None)
            left, right = ends
            if left and right:
                transit.setdefault(left, set()).add(right)
                transit.setdefault(right, set()).add(left)

        def reachable(start, end):
            pending, seen = [start], set()
            while pending:
                vertex = pending.pop()
                if vertex == end:
                    return True
                if vertex not in seen:
                    seen.add(vertex)
                    pending.extend(transit.get(vertex, set()) - seen)
            return False

        def channel(src, dst, title):
            if src not in paths or dst not in paths:
                return
            first, last = paths[src], paths[dst]
            if first["tap"] == last["tap"]:
                check(title, "error", "Выберите устройства на разных портах OVS.")
            elif all(port["vlan"]["mode"] == "access" for port in (first, last)) and first["vlan"]["tag"] != last["vlan"]["tag"]:
                check(title, "error", "Порты состоят в разных access VLAN. Проверьте вкладку «Порты, VLAN и QoS».")
            elif any(port["tap"] in mirror_outputs for port in (first, last)):
                check(title, "error", "Один из портов выделен для зеркала. Проверьте вкладку «Зеркалирование».")
            elif not reachable(first["bridge"], last["bridge"]):
                check(title, "error", "Между мостами устройств нет доступной Ethernet-линии проекта.")
            elif first["bridge"] != last["bridge"]:
                check(title, "warn", f"{first['tap']} → {first['bridge']} … {last['bridge']} → {last['tap']}. "
                      "Связность схемы подтверждена. Пересылка VLAN и доставка проверяются захватом.")
            else:
                check(title, "ok", f"{first['tap']} → {first['bridge']} → {last['tap']}")

        if pair:
            publish, subscribe = pair["publisher"], pair["subscriber"]
            channel(publish, subscribe, "Путь GOOSE")
        else:
            check("Захват GOOSE", "ok" if paths else "error",
                  f"Устройств с привязкой к TAP: {len(paths)}. Записываются кадры всех потоков.")
        if pair and publish in configs and subscribe in configs:
            sent = next((row for row in configs[publish]["publications"] if row["stream_id"] == pair["stream"]), None)
            received = next((row for row in configs[subscribe]["subscriptions"]
                             if row["publisher"] == publish and row["stream_id"] == pair["stream"]), None)
            if (not sent or not received or stream_signature(sent) != stream_signature(received)
                    or [row["type"] for row in sent["dataset"]] != [row["type"] for row in received["dataset"]]):
                check("Подписка", "error", "Публикация и подписка не согласованы. Проверьте параметры GOOSE и типы полей в инспекторе устройств.")
            else:
                check("Подписка", "ok", f"{pair['stream']} · {publish} → {subscribe}")
                if sent["goose"]["vlan"]["enabled"]:
                    check("Тег GOOSE", "warn", "Проверьте прохождение VID/PCP в захвате. Проверка топологии не измеряет доставку.")
        if traffic:
            channel(traffic["source"], traffic["target"], "Путь фона")
            if pair and traffic["target"] != subscribe:
                check("Фоновая нагрузка", "warn", "Фон направлен к другому устройству и не нагружает измеряемый выход.")
            elif profile := qos_ports.get(paths.get(traffic["target"], {}).get("tap")):
                level = "warn" if traffic["rate_kbps"] <= profile["limit_kbps"] else "ok"
                check("Фоновая нагрузка", level, f"Задано {traffic['rate_kbps']} кбит/с при лимите {profile['limit_kbps']} кбит/с.")
        if pair and not any(step["node"] == publish and step["stream"] == pair["stream"]
                   for step in scenario["scenario"]["actions"]):
            check("Сценарий", "warn", "Сценарий не меняет выбранный DataSet. В отчёт попадёт его обычный обмен.")
        if not shutil.which("tshark") or not (self.args.root / "tools/capture_goose_taps.py").is_file():
            check("Захват", "error", "На Linux-ВМ недоступен захват TAP или TShark.")
        delays = self.artificial_delays(links, nodes)
        check("Добавленная задержка", "error" if delays else "ok",
              ", ".join(delays) if delays else "Фильтры задержки GNS3 и NetEm на TAP проекта не обнаружены.")
        try:
            clock = clock_snapshot({})
            if clock["mono_after_ns"] - clock["mono_before_ns"] > 1_000_000:
                check("Часы Linux", "warn", "Разброс чтения часов превышает 1 мс. Пригодность временной шкалы уточнит прогон.")
            else:
                check("Часы Linux", "ok", "Часы ВМ читаются. Прогон проверит сдвиги контейнеров и разрывы захвата.")
        except (OSError, ValueError):
            check("Часы Linux", "error", "Не удалось прочитать системную шкалу времени ВМ.")
        kernel_revisions = {bridge: {port: status.get("state_revision") for port, status in
                                    qos.get("port_status", {}).items()} for bridge, qos in all_qos.items()}
        revision = sha256(canonical_bytes({"configs": configs, "paths": paths, "pair": pair, "traffic": traffic,
                                           "ovs": {bridge: row.revision for bridge, row in snapshots.items()},
                                           "links": [{key: link.get(key) for key in ("link_id", "nodes", "suspend", "filters")}
                                                     for link in links], "taps": tap_bridges,
                                           "qos": {bridge: qos["revision"] for bridge, qos in all_qos.items()},
                                           "kernel_qos": kernel_revisions})).hexdigest()
        return {"ready": all(row["level"] != "error" for row in checks), "checks": checks, "paths": paths,
                "pair": pair, "traffic": traffic, "qos": all_qos[self.args.bridge]["config"],
                "qos_ports": qos_ports, "bridge": self.args.bridge, "bridges": list(bridges),
                "steps": len(scenario["scenario"]["actions"]), "revision": revision}

    def save_scenario(self, body, identifier=None, *, check=False):
        script = source_file = None
        if set(body) == {"name", "script", "revision"} and isinstance(body["script"], str):
            script = body["script"]
            document = json.dumps(script_document(body["name"], script), allow_nan=False)
        elif set(body) == {"name", "source", "revision"}:
            source_file = body["source"]
            if (not isinstance(source_file, dict) or set(source_file) != {"format", "content"}
                    or source_file["format"] not in ("goose", "json") or not isinstance(source_file["content"], str)):
                raise ValueError("Ожидается исходный файл сценария .goose или .json.")
            content = source_file["content"]
            if source_file["format"] == "goose":
                script = content.removeprefix("\ufeff")
                document = json.dumps(script_document(body["name"], script), allow_nan=False)
            else:
                document = content.encode("utf-8")
        elif set(body) == {"scenario", "revision"}:
            document = json.dumps(body["scenario"], allow_nan=False)
        else:
            raise ValueError("Ожидается текст скрипта или JSON сценария.")
        if type(body["revision"]) is not int:
            raise ValueError("Ожидаются сценарий и номер его ревизии.")
        name, actions = load_scenario(document, allow_names=True)
        if len(name.strip()) > 160:
            raise ValueError("Название сценария должно содержать не более 160 символов.")
        known = {}
        for publication in self.stream_catalog(include_nodes=True)["streams"]:
            for node in (publication["publisher"], publication["node_id"]):
                known.setdefault((node, publication["stream_id"]), []).append(publication)
        seen = set()
        normalized = []
        for index, action in enumerate(actions, 1):
            matches = known.get(action.target, [])
            if len(matches) != 1:
                raise ValueError(f"Шаг {index}. Публикация {action.node} / {action.stream} не найдена однозначно.")
            publication = matches[0]
            node = publication["publisher"]
            key = (action.at_ms, publication["node_id"], action.stream)
            if key in seen:
                raise ValueError(f"Шаг {index}. Публикация уже указана на этой отметке.")
            seen.add(key)
            validate_values(action, publication["dataset"], index)
            normalized.append({"at_ms": action.at_ms, "node": node,
                               "stream": action.stream, "values": action.values if isinstance(action.values, dict)
                               else list(action.values)})
        result = {"scenario": {"version": 1, "name": name.strip(), "actions": normalized}}
        supplied = json.loads(document)
        if "window" in supplied:
            result["scenario"]["window"] = supplied["window"]
        result["script"] = script if script is not None else scenario_script(result["scenario"])
        if source_file is not None:
            result["source"] = source_file
        if check:
            return result
        with self.scenario_lock:
            current = self.scenario(identifier)["revision"] if identifier else 0
            if body["revision"] != current:
                raise ScenarioConflict("Сценарий был изменён в другой вкладке. Откройте сохранённую версию заново.")
            identifier = identifier or str(uuid4())
            result.update(id=identifier, revision=current + 1)
            write_json(self.scenario_dir / f"{identifier}.json", result)
        return result

    def generate_publications(self, item, body):
        node = self.identify("node", item)
        device = self.device_config(node["name"], item)["device"]["device_id"]
        catalog = self.stream_catalog()
        streams = generate_batch(device, catalog["template"], catalog["streams"],
                                 body.get("draft"), body.get("groups"), mtu=body.get("mtu", 1500))
        return {"publications": streams}

    def configure_ovs(self, item, body):
        bridge = self.switch_bridge(item)
        self.identify("node", item)
        if set(body) not in ({"config", "revision"}, {"config", "revision", "preview"}):
            raise ValueError("Ожидается конфигурация OVS с текущей ревизией.")
        preview = body.get("preview") is True
        with self.ovs_lock if preview else self.ovs_edit(bridge):
            current = read_bridge(bridge)
            if body["revision"] != current.revision:
                raise ValueError("Параметры OVS изменились. Перечитайте состояние моста.")
            config = body["config"]
            errors = validate_ovs(config, current.config)
            if errors:
                raise ValueError("; ".join(errors))
            config = {**config, "ports": {port: {"priority_tags": current.config["ports"][port]["priority_tags"],
                                                **settings} for port, settings in config["ports"].items()}}
            target = mirror_directions(config["mirror"])
            if (target and target != current.config["mirror"] and
                    read_qos(bridge).has_egress_policy(target["output"])):
                raise ValueError("Сначала отключите выходной QoS порта назначения зеркала.")
            if preview:
                return {"initial": current.config, "desired": {**config, "mirror": mirror_directions(config["mirror"])}}
            apply_bridge(current, config)
            updated = read_bridge(bridge)
            if updated.config != {**config, "mirror": target}:
                raise ValueError("OVS не подтвердил параметры моста.")
            return {"initial": updated.config, "ovs_revision": updated.revision}

    def configure_qos(self, item, body=None):
        bridge = self.switch_bridge(item)
        if body is None:
            with self.ovs_lock:
                return read_qos(bridge, counters=True).public
        if (not {"config", "revision"} <= body.keys()
                or body.keys() - {"config", "revision", "port", "preview", "state_revision"}
                or ("port" in body and not isinstance(body["port"], str))
                or ("state_revision" in body and (not isinstance(body["state_revision"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", body["state_revision"])))
                or type(body.get("preview", False)) is not bool):
            raise ValueError("Ожидается профиль с текущей ревизией QoS.")
        preview = body.get("preview", False)
        with self.ovs_lock if preview else self.ovs_edit(bridge):
            return change_qos_locked(bridge, body["config"], body["revision"], port=body.get("port"), preview=preview,
                                     expected_state=body.get("state_revision"))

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

    def dataset_command(self, item, stream, changes=None, event=None):
        node = self.identify("node", item)
        if event is not None:
            event.update(node=node["name"], stream=stream)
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
            expected_run = changes["run"] if event is None else event["_expected_runtimes"].get(item, {}).get("run")
            if expected_run != run:
                return {"error": "Устройство перезапустилось. Загрузите текущие значения."}
            command.update(action="set", revision=changes["revision"], values=changes["values"], id=uuid4().hex)
        if event is not None:
            names = [field["name"] for field in publication["dataset"]]
            event.update(run=run, command_id=command["id"])
            initial = self.runtime_command(container, run, {"action": "get", "stream": stream})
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
        if event is not None:
            previous = initial.get("values", []) if initial.get("revision") == changes["revision"] else []
            event["changed_known"] = len(previous) == len(names)
            event["changes"] = [{"field": name, "before": previous[index] if event["changed_known"] else None,
                                 "after": value}
                                for index, (name, value) in enumerate(zip(names, result["values"]))
                                if not event["changed_known"] or previous[index] != value]
        return dict(result, run=run, fields=[{"name": field["name"], "type": field["type"]}
                                            for field in publication["dataset"]])

    def runtime_command(self, container, run, command):
        source = (self.args.root / "tools/device_control_client.py").read_text(encoding="utf-8")
        raw = remote_run(["docker", "exec", "-i", container, "python3", "-c", source, run],
                         source=json.dumps(command, allow_nan=False))
        return json.loads(raw)

    def switch_mappings(self, nodes):
        known = self.switch_nodes()
        aliases = visual_ports(self.args.project)
        return {(node["node_id"], entry["port_number"]): aliases.get(entry["interface"], entry["interface"])
                for node in nodes if node["node_id"] in known
                for entry in node["properties"].get("ports_mapping", [])
                if entry.get("type") == "tap"}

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

    def record_run_rates(self, stopped, links):
        links = [{"id": link["link_id"], "tap": link["tap"]} for link in links if link["tap"]]
        while links and not stopped.wait(2):
            try:
                with self.map_lock:
                    before = time.monotonic()
                    if before - self.map_cached[0] < 2:
                        continue
                    at, interfaces, limits = tap_readings()
                    result = {"traffic_links": links, "delivery": {}}
                    for link in links:
                        tap = link["tap"]
                        series = self.tap_history.setdefault(tap, TapHistory())
                        if row := interfaces.get(tap):
                            series.add(at, row["ifindex"], row.get("stats64") or row["stats"], limits.get(tap))
                        else:
                            series.add(at)
                        result[link["id"]] = {"sample": series.latest}
                    self.metric_history.store(result)
            except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, KeyError) as error:
                logging.warning("run metrics %s: %s", self.args.project, error)

    def map_telemetry(self):
        with self.map_lock:
            now = time.monotonic()
            if now < self.map_cached[0] + 1:
                return self.map_cached[1]
            all_nodes = self.request("nodes")
            registered = self.enroll(all_nodes)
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
            sampled_at, interfaces, limits = tap_readings()
            primary_ports = set(ovs("list-ports", self.args.bridge).splitlines())
            bridge_ports = set(primary_ports)
            for node, switch in self.added_switches().items():
                if node in nodes:
                    try:
                        bridge_ports.update(ovs("list-ports", switch["bridge"]).splitlines())
                    except (OSError, subprocess.SubprocessError):
                        continue
            taps = tuple(sorted({tap for _, tap, _ in links if tap in interfaces and tap in bridge_ports}))
            self.wire.refresh(taps)
            configs = {}
            for device in {device for _, _, device in links} & nodes.keys():
                try:
                    configs[device] = self.device_config(nodes[device], device, registered=registered)
                except LookupError:
                    continue
            now = time.monotonic()
            self.delivery.refresh(self.delivery_pairs(all_nodes, links, device_ports, configs, interfaces,
                                                      primary_ports.intersection(taps)), now)
            kernel = self.kernel_link(all_nodes)
            kernel_taps = [end["tap"] for end in kernel["ends"]] if kernel else []
            linked_taps = {tap for _, tap, _ in links}.union(kernel_taps)
            sampled_taps = set(taps).union(tap for tap in kernel_taps if tap in interfaces and tap in bridge_ports)
            for tap in self.tap_history.keys() - linked_taps:
                del self.tap_history[tap]
            for tap in linked_taps - sampled_taps:
                if tap in self.tap_history:
                    self.tap_history[tap].add(sampled_at)
            for tap in sampled_taps:
                interface = interfaces[tap]
                stats = interface.get("stats64") or interface["stats"]
                self.tap_history.setdefault(tap, TapHistory()).add(sampled_at, interface["ifindex"], stats, limits.get(tap))

            statuses = self.node_statuses(all_nodes)
            result = {"nodes": statuses, "kernel_links": [], "config_nodes": [
                {"id": node["node_id"], "name": node["name"],
                 "kind": "ovs" if node["node_id"] in switches else "device"}
                for node in all_nodes if node["node_id"] in switches or node["node_id"] in statuses
            ]}
            if kernel:
                # Each direction is the TX counter on the sending end of the veth.
                speeds = []
                tx_bytes = []
                for tap in kernel_taps:
                    history = self.tap_history.get(tap)
                    point = history.latest if history and history.latest else {}
                    speeds.append(point["speed"][1] if "speed" in point else None)
                    row = interfaces[tap] if tap in sampled_taps else {}
                    tx_bytes.append((row.get("stats64") or row.get("stats") or {}).get("tx", {}).get("bytes"))
                sample = {"at": sampled_at, "tx_bytes": tx_bytes, "speed": speeds}
                result["kernel_links"].append({**kernel, "sample": sample, "show_rate": True,
                                               "show_datasets": False, "datasets": []})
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
            try:
                self.metric_history.store(result)
            except (OSError, sqlite3.Error) as error:
                logging.warning("metrics history %s: %s", self.args.project, error)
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
            try:
                changes = self.metric_history.recent_changes()
            except sqlite3.Error:
                changes = []
            return {"links": links, "link": item["id"] if item else None, "now": now,
                    "wall_ms": time.time_ns() // 1_000_000,
                    "window_s": TapHistory.window, "samples": history.recent(now) if history else [],
                    "delivery": self.delivery.for_links(now, item["id"]) if item else [], "changes": changes}

    def live_device(self, name, tap, subscriptions, experiment, publications):
        opts = SimpleNamespace(device=name, tap=tap, container=None, run=None, project=self.args.project,
                               experiment=experiment, log_root="/opt/goose-device/artifacts/logs")
        try:
            report = sample(opts, read_records=subscription_snapshot)
            key = (name, report["container"], report["run"])
            with self.lock:
                cached = self.cache.get(key)
                if cached is None:
                    log = Path(opts.log_root) / experiment / name / f"{report['run']}.log"
                    state = Display()
                    observed_ms, lines = subscription_snapshot(report["container"], log, full=True)
                else:
                    state, prior_ms, prior_lines = cached
                    observed_ms, lines = report["lines"]
                    if observed_ms < prior_ms:
                        observed_ms, lines = prior_ms, prior_lines
                update_data(state, opts, report, lines)
                self.cache[key] = state, observed_ms, lines
                self.cache.move_to_end(key)
                while len(self.cache) > 64:
                    self.cache.popitem(last=False)
                latest = {}
                for line in lines:
                    header, _, _ = line.partition(" detail=")
                    fields = dict(token.split("=", 1) for token in header.split() if "=" in token)
                    if fields.get("event") == "RX_FRAME_ACCEPTED" and fields.get("run") == report["run"]:
                        latest[fields.get("stream")] = fields
                result = []
                for stream in subscriptions:
                    name = stream["stream_id"]
                    timing = state.streams.get(name)
                    status, elapsed = tal_status(timing, observed_ms)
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

    def ovs_port_inventory(self, all_nodes, links, bridge_ports, item=None):
        item = item or self.args.ovs_node
        if self.switch_bridge(item) == self.args.bridge:
            item = self.args.ovs_node
            known = {item, *(port["node_id"] for port in self.extra_ports().values())}
        else:
            known = {item}
        mappings = self.switch_mappings(node for node in all_nodes if node["node_id"] in known)
        nodes = {entry["node_id"]: entry for entry in all_nodes}
        labels = {mappings[key]: port["name"] for node in all_nodes
                  for port in node.get("properties", {}).get("ports_mapping", [])
                  if port.get("type") == "tap"
                  and (key := (node["node_id"], port["port_number"])) in mappings}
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
        if kernel := self.kernel_link(all_nodes):
            for end, other in (kernel["ends"], kernel["ends"][::-1]):
                if end["node_id"] == item and end["tap"] in bridge_ports:
                    labels[end["tap"]] = end["tap"]
                    peers[end["tap"]] = [{"name": other["name"], "interface": other["tap"],
                                          "status": nodes[other["node_id"]].get("status")}]
        host = {entry["ifname"]: entry for entry in json.loads(remote_run(["ip", "-j", "link", "show"]))}
        mapped = set(mappings.values())
        removable = {name for name, port in self.extra_ports(item).items() if port["node_id"] == item}
        return [
            {"name": name, "label": labels.get(name, name), "in_cloud": name in mapped, "in_bridge": name in bridge_ports,
             "host_status": ("up" if "UP" in host[name].get("flags", []) else "down") if name in host else "missing",
             "peers": peers.get(name, []), "removable": name in removable}
            for name in sorted(mapped | set(bridge_ports) | removable)
        ]

    def current(self, group, item, live=True):
        element = self.identify(group, item)
        links = self.request("links") if group == "node" else [element]
        if group == "node" and item in self.switch_nodes():
            bridge = self.switch_bridge(item)
            snapshot = read_bridge(bridge)
            ports = [dict(config, name=name) for name, config in sorted(snapshot.config["ports"].items())]
            return dict(kind="ovs", title=element["name"], status=element.get("status", "unknown"), bridge=bridge,
                        ports=ports, initial=snapshot.config, ovs_revision=snapshot.revision,
                        port_inventory=self.ovs_port_inventory(self.request("nodes"), links, snapshot.ports, item) if live else [])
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


def post_access(tail):
    """Classify panel POSTs independently of the query string. New settings routes default to LOCK_SH."""
    if tail in (["live-plan"], ["generate-dataset"], ["scenarios", "check"]):
        return "read"
    if len(tail) == 3 and tail[0] == "scenarios" and tail[2] == "prepare":
        return "read"
    if tail in (["live-runs"], ["scenario-runs", "manual"]) or (
            len(tail) == 3 and tail[0] == "scenarios" and tail[2] == "play"):
        return "run"
    if len(tail) == 3 and tail[0] in ("live-runs", "scenario-runs") and tail[2] == "stop":
        return "stop"
    if len(tail) == 3 and tail[0] == "node" and tail[2] == "dataset":
        return "dataset"
    return "settings"


def handler(args, contexts):
    panels = {panel.args.project: panel for panel in contexts}
    live_jobs = Jobs(panels)
    snapshots = stand_console.SnapshotCache()
    origin = args.origin
    saved_review = SavedReview()
    activation_lock = Lock()
    project_uploads = ProjectUploads()
    provisioning = args.root / "configs" / "web-provisioning.json"
    workers = redundancy_projects(args.root)

    def activate(project, body):
        if body:
            raise ValueError("Параметры подключения определяются настройками сервера.")
        with activation_lock:
            if project not in panels:
                command = ["sudo", "-n", "/usr/bin/python3", "-I", "-B",
                           str(args.root / "scripts" / "deploy_lab.py"), "--web-activate"]
                result = subprocess.run(command, input=project + "\n", text=True, capture_output=True, timeout=65)
                if result.returncode:
                    logging.error("Web provisioning failed for %s: %s", project, result.stderr.strip())
                    message = result.stderr.strip().splitlines()
                    raise ValueError(message[-1].removeprefix("DEPLOY_ERROR: ") if message
                                     else "Не удалось подготовить проект в GNS3.")
                path = args.root / "configs" / "projects.d" / f"{project}.json"
                context = project_context(args, project, json.loads(path.read_text(encoding="utf-8")))
                panels[project] = context
        return {"project": project}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if self.headers.get("Origin") == origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            if self.headers.get("Origin") != origin:
                return self.reply(403, {"error": "Источник запроса запрещён."})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def process(self, save):
            if serve_redundancy(self, args.root, origin, workers):
                return
            request_origin = self.headers.get("Origin")
            if (request_origin or save) and request_origin != origin:
                return self.reply(403, {"error": "Источник запроса запрещён."})
            address = urlsplit(self.path)
            parts = address.path.strip("/").split("/")
            if not save and parts in (["api", "live-contract"], ["panel", "api", "live-contract"]):
                return self.reply(200, live_contract.specification())
            if parts[:2] == ["panel", "projects"] and len(parts) > 2:
                return self.manage_project(parts[2:], save, parse_qs(address.query))
            if not save and (parts == ["panel", "projects"] or
                             len(parts) == 3 and parts[0] == "panel" and parts[2] == "topology"):
                try:
                    result = (project_catalog(args.gns3, panels, workers, provisioning.is_file(), state=args.state) if len(parts) == 2
                              else project_topology(args.gns3, parts[1]))
                    return self.reply(200, result)
                except HTTPError as error:
                    return self.reply(error.code, {"error": "Контроллер GNS3 не выдал запрошенные данные."})
                except ValueError:
                    return self.reply(400, {"error": "Некорректный идентификатор или ответ GNS3."})
                except OSError:
                    return self.reply(502, {"error": "Контроллер GNS3 недоступен."})
            panel = panels.get(parts[1]) if len(parts) >= 2 and parts[0] == "panel" else None
            if save and len(parts) == 3 and parts[0] == "panel" and parts[2] == "activate" and provisioning.is_file():
                try:
                    project = str(UUID(parts[1]))
                    return self.topology_action(lambda body: activate(project, body), max_bytes=64)
                except (ValueError, KeyError) as error:
                    return self.reply(400, {"error": str(error)})
                except (OSError, subprocess.SubprocessError):
                    return self.reply(502, {"error": "Не удалось подтвердить подключение. Проверьте состояние проекта."})
            if panel is None:
                if len(parts) == 3 and parts[0] == "panel" and parts[2] in {"live-plan", "live-runs", "live-preflight"}:
                    try:
                        UUID(parts[1])
                    except ValueError:
                        return self.reply(400, {"error": "Некорректный UUID проекта."})
                    if parts[1] not in bg.PORTS and (save or parts[2] == "live-preflight"):
                        return self.reply(409, {"error": STATIONARY_UNSUPPORTED, "ready": False,
                                                "stationary_supported": False})
                return self.reply(404, {"error": "Панель GOOSE не подключена к этому проекту.",
                                        "can_activate": provisioning.is_file()})
            self.panel = panel
            try:
                tail = parts[2:]
                if not save and tail == ["live-contract"]:
                    return self.reply(200, live_contract.specification())
                if panel.args.project in bg.PORTS:
                    if tail == ["background-profile"]:
                        if save:
                            def save_source(body):
                                with live_jobs.admission_check(panel):
                                    saved = live_background.save_profile(panel, body)
                                return dict(saved, runtime=live_background.runtime(panel), lock=live_jobs.lock_state(panel))
                            return self.topology_action(save_source)
                        return self.reply(200, {"profile":live_background.profile(panel),
                                                "runtime":live_background.runtime(panel),"lock":live_jobs.lock_state(panel)})
                if not save and tail == ["live-preflight"]:
                    return self.reply(200, live_jobs.preflight(panel))
                if save and tail == ["live-plan"]:
                    return self.topology_action(lambda body: live_plan(panel, body))
                if tail == ["live-runs"]:
                    if save:
                        return self.topology_action(lambda body: live_jobs.start(panel, body))
                    return self.reply(200, live_jobs.state(panel))
                if len(tail) == 3 and tail[0] == "live-runs":
                    ident = UUID(tail[1]).hex
                    if save and tail[2] == "stop":
                        return self.topology_action(lambda body: live_jobs.stop(ident), max_bytes=64)
                    if not save:
                        path = live_jobs.artifact(panel, ident, tail[2])
                        if tail[2] in ("report","json"):
                            return self.reply(200, json.loads(path.read_bytes()))
                        return self.download_artifact(path, path.name, path.stat().st_size)
                history_prefix = ["panel", panel.args.project, "history"]
                if not save and parts[:3] == history_prefix:
                    history = History(panel.args.state, panel.args.project)
                    if len(parts) == 3:
                        scenario_history = ScenarioHistory(panel.args.state, panel.args.project)
                        return self.reply(200, {"runs": history.list_runs(),
                                                "scenario_runs": scenario_history.list_runs()})
                    if len(parts) == 5:
                        return self.reply(200, history.details(*parts[3:]))
                    if len(parts) == 6:
                        path, name, size = history.artifact(parts[3], parts[4], int(parts[5]))
                        return self.download_artifact(path, name, size)
                    raise LookupError("Маршрут истории не найден.")
                if not save and parts == ["panel", panel.args.project, "map"]:
                    return self.reply(200, panel.map_telemetry())
                if not save and len(parts) == 3 and parts[2] in {"stand", "stand-counters", "console-lock"}:
                    if parts[2] == "stand":
                        return self.reply(200, stand_console.inventory(panel, TERMINAL, snapshots))
                    reader = stand_console.counters if parts[2] == "stand-counters" else stand_console.lock_status
                    return self.reply(200, reader(panel, TERMINAL))
                if not save and parts == ["panel", panel.args.project, "metrics"]:
                    return self.reply(200, panel.metrics(parse_qs(address.query).get("link", [None])[0]))
                if not save and parts == ["panel", panel.args.project, "metrics-history"]:
                    query = parse_qs(address.query, max_num_fields=2)
                    link = str(UUID(query.get("link", [""])[0]))
                    cursor = query.get("before", [None])[0]
                    if cursor is not None and not re.fullmatch(r"[0-9]{1,19}", cursor):
                        raise ValueError("Недопустимая граница истории.")
                    before = int(cursor) if cursor else None
                    if before is not None and not 0 < before <= time.monotonic_ns():
                        raise ValueError("Граница истории вне диапазона часов ВМ.")
                    return self.reply(200, panel.metric_history.read(link, before))
                if not save and parts == ["panel", panel.args.project, "streams"]:
                    return self.reply(200, panel.stream_catalog(include_profile=True))
                scenario_prefix = ["panel", panel.args.project, "scenarios"]
                if parts[:3] == scenario_prefix:
                    if len(parts) == 3:
                        if save:
                            return self.topology_action(panel.save_scenario, max_bytes=262144)
                        return self.reply(200, panel.scenarios())
                    if len(parts) == 4:
                        if save and parts[3] == "check":
                            return self.topology_action(lambda body: panel.save_scenario(body, check=True),
                                                        max_bytes=262144)
                        identifier = str(UUID(parts[3]))
                        if save:
                            return self.topology_action(lambda body: panel.save_scenario(body, identifier),
                                                        max_bytes=262144)
                        return self.reply(200, panel.scenario(identifier))
                    if save and len(parts) == 5 and parts[4] in {"prepare", "play"}:
                        identifier = str(UUID(parts[3]))
                        preview = parts[4] == "prepare"
                        def play(body):
                            if set(body) - {"revision", "traffic", "pair", "preparation_revision", "deadlines"} or "revision" not in body:
                                raise ValueError("Ожидаются ревизия сценария и параметры прогона.")
                            saved = panel.scenario_revision(identifier, body["revision"])
                            traffic = validate_traffic(body.get("traffic"), project=panel.args.project)
                            deadlines = validate_deadlines(body.get("deadlines"))
                            prepared = "pair" in body or "preparation_revision" in body
                            validated = None
                            def validate():
                                nonlocal validated
                                validated = panel.checked_scenario(identifier, body["revision"])
                                if not preview and not prepared and (delays := panel.artificial_delays()):
                                    raise ValueError("В проекте включена добавленная задержка: " + ", ".join(delays))
                                return validated
                            def prepare():
                                preparation = panel.prepare_experiment(validated, body.get("pair"), traffic)
                                preparation["deadlines"] = deadlines
                                preparation["revision"] = sha256(canonical_bytes(
                                    (preparation["revision"], deadlines))).hexdigest()
                                if not preview and not preparation["ready"]:
                                    detail = " ".join(row["detail"] for row in preparation["checks"] if row["level"] == "error")
                                    raise ValueError(detail)
                                if not preview and body.get("preparation_revision") != preparation["revision"]:
                                    raise ValueError("Состояние стенда изменилось. Повторите проверку перед запуском.")
                                return preparation
                            if preview:
                                validate()
                                return prepare()
                            return live_jobs.legacy_start(panel, lambda: panel.scenario_runs.begin(
                                saved, traffic, validate=validate, prepare=prepare if prepared else None, deadlines=deadlines))
                        return self.topology_action(play)
                    raise LookupError("Маршрут сценария не найден.")
                runs_prefix = ["panel", panel.args.project, "scenario-runs"]
                if parts[:3] == runs_prefix:
                    if save and parts[3:] == ["manual"]:
                        return self.topology_action(lambda body: live_jobs.legacy_start(
                            panel, lambda: panel.scenario_runs.begin_manual(body)), max_bytes=64)
                    if not save and len(parts) == 3:
                        return self.reply(200, {"run": panel.scenario_runs.status()})
                    if not save and len(parts) == 4:
                        return self.reply(200, ScenarioHistory(panel.args.state, panel.args.project).details(parts[3]))
                    if len(parts) == 5:
                        run = UUID(parts[3]).hex
                        if save and parts[4] == "stop":
                            return self.topology_action(lambda body: panel.scenario_runs.stop(run), max_bytes=64)
                        if not save and parts[4] == "manual-actions":
                            return self.reply(200, panel.scenario_runs.manual_actions(run))
                        if not save and parts[4] == "run.json":
                            try:
                                result = ScenarioHistory(panel.args.state, panel.args.project).engineering_run(run)
                            except (BadZipFile, KeyError) as exc:
                                raise ValueError("Архив прогона неполон или повреждён.") from exc
                            return self.reply(200, result)
                        if not save and parts[4] == "archive" and panel.scenario_runs.status(run).get("archive"):
                            path = panel.scenario_runs.root / f"{run}.zip"
                            return self.download_artifact(path, f"goose-run-{run}.zip", path.stat().st_size)
                        if not save and parts[4] == "compare":
                            query = {key: values[0] for key, values in
                                     parse_qs(address.query, max_num_fields=3).items()}
                            candidate = UUID(query.get("with", "")).hex
                            if run == candidate:
                                raise ValueError("Выберите два разных прогона.")
                            history = ScenarioHistory(panel.args.state, panel.args.project)
                            archives = []
                            for key in (run, candidate):
                                if not history.run(key).get("archive"):
                                    raise LookupError("Архив прогона отсутствует.")
                                archives.append((key, history.path / f"{key}.zip"))
                            try:
                                report = saved_review.compare(panel.args.project, archives, query)
                            except (BadZipFile, FileNotFoundError, KeyError) as error:
                                raise ValueError("Архив отсутствует, повреждён или неполон.") from error
                            return self.reply(200, report)
                    if not save and len(parts) == 6 and parts[4] == "review":
                        history = ScenarioHistory(panel.args.state, panel.args.project)
                        run = history.run(parts[3])
                        if not run.get("archive"):
                            raise LookupError("Архив этого прогона отсутствует.")
                        archive = history.path / (run["id"] + ".zip")
                        query = {key: vals[0] for key, vals in parse_qs(address.query, max_num_fields=12).items()}
                        try:
                            view = saved_review.render(archive, panel.args.project, run["id"],
                                                       {"overview": "/"}.get(parts[5], "/" + parts[5]), query)
                        except (BadZipFile, FileNotFoundError, KeyError) as error:
                            raise ValueError("Архив отсутствует, повреждён или неполон.") from error
                        return self.reply(200, view)
                    raise LookupError("Маршрут прогона не найден.")
                if save and (active := panel.scenario_runs.status()) and active["status"] not in TERMINAL:
                    manual_edit = (active.get("mode") == "manual" and active["status"] == "running"
                                   and len(parts) in (4, 5) and parts[2] == "node"
                                   and (len(parts) == 4 or parts[4] in {"dataset", "topology"}))
                    if not manual_edit:
                        return self.reply(409, {"error": "Настройки стенда доступны после завершения прогона."})
                if save and parts == ["panel", panel.args.project, "generate-dataset"]:
                    return self.topology_action(
                        lambda body: generate_dataset(body.get("stream"), body.get("counts"),
                                                      seed=body.get("seed"), mtu=body.get("mtu", 1500)),
                        max_bytes=65536,
                    )
                if save and parts == ["panel", panel.args.project, "devices"]:
                    return self.topology_action(panel.add_device)
                if parts == ["panel", panel.args.project, "switches"]:
                    if save:
                        return self.topology_action(panel.create_switch)
                    return self.reply(200, panel.list_switch_templates())
                if parts == ["panel", panel.args.project, "project-qos"]:
                    if save:
                        return self.topology_action(lambda body: project_qos.post(panel, body, TERMINAL), max_bytes=65536)
                    modes = parse_qs(address.query, keep_blank_values=True).get("mode", ["full"])
                    if len(modes) != 1:
                        raise ValueError("Укажите один режим чтения QoS.")
                    return self.reply(200, project_qos.read_view(panel, modes[0], snapshots))
                if save and parts == ["panel", panel.args.project, "common-qos"]:
                    return self.topology_action(lambda body: project_qos.post(panel, body, TERMINAL, common=True),
                                                max_bytes=65536)
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "switch-template":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.save_switch_template(item, body))
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "generate-publications":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.generate_publications(item, body), max_bytes=1048576)
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "topology":
                    item = str(UUID(parts[3]))
                    def change(body):
                        if "apply_config" in body or "preview_config" in body:
                            if "preview_config" in body:
                                return panel.change_node(item, body)
                            return panel.change_node(item, body)
                        if (current := panel.scenario_runs.status()) and current["status"] not in TERMINAL:
                            raise ScenarioConflict("Управление узлом доступно после завершения прогона.")
                        return panel.change_node(item, body)
                    return self.topology_action(change)
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "ovs":
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: panel.configure_ovs(item, body), max_bytes=65536)
                if len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] == "qos":
                    item = str(UUID(parts[3]))
                    if save:
                        return self.topology_action(lambda body: panel.configure_qos(item, body))
                    return self.reply(200, snapshots.read((panel.args.project, "qos", item),
                                                          lambda: panel.configure_qos(item)))
                port_actions = {"ovs-port": panel.add_ovs_port, "ovs-port-remove": panel.remove_ovs_port,
                                "ovs-port-rename": panel.rename_ovs_port}
                if save and len(parts) == 5 and parts[:3] == ["panel", panel.args.project, "node"] and parts[4] in port_actions:
                    item = str(UUID(parts[3]))
                    return self.topology_action(lambda body: port_actions[parts[4]](item, body))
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
            except project_qos.ProjectConflict as exc:
                return self.reply(409, exc.details)
            except ScenarioConflict as exc:
                return self.reply(409, {"error": str(exc)})
            except stand_console.ConsoleLocked as exc:
                return self.reply(409, {"error": str(exc)})
            except (ValueError, TypeError) as exc:
                return self.reply(400, {"error": str(exc)})
            except sqlite3.Error:
                return self.reply(503, {"error": "Хранилище истории сейчас недоступно."})
            except (OSError, subprocess.SubprocessError, KeyError):
                return self.reply(502, {"error": "Данные GNS3 или OVS сейчас недоступны."})

        def manage_project(self, tail, save, query):
            anchor = next(iter(panels.values()), None)
            try:
                if not save and tail == ["lock"]:
                    if anchor is None:
                        return self.reply(200, {"blocked": True, "status_known": False, "reason": "Нет настроенной панели."})
                    return self.reply(200, live_jobs.lock_state(anchor))
                if not save and len(tail) == 2 and tail[1] == "export":
                    formats = query.get("format", ["archive"])
                    if len(formats) != 1:
                        raise ValueError("Укажите один формат экспорта.")
                    with export_project(args.gns3, tail[0], formats[0]) as (stream, size, mime, filename):
                        self.send_response(200)
                        self.send_header("Content-Type", mime)
                        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                        self.send_header("Content-Length", str(size))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        try:
                            shutil.copyfileobj(stream, self.wfile)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                    return
                importing = tail == ["import"]
                if not save or not (importing or len(tail) == 2 and tail[1] in ("open", "close", "delete")):
                    return self.reply(404, {"error": "Операция менеджера проектов не найдена."})
                if anchor is None:
                    raise stand_console.ConsoleLocked("Состояние блокировки не определено.")
                with stand_console.shared_lease(), live_jobs.admission_check(anchor):
                    if importing:
                        return self.topology_action(lambda body: project_uploads.receive(args.gns3, body), max_bytes=1024**2)
                    result = self.topology_action(lambda body: project_action(args.gns3, tail[0], tail[1], body))
                    snapshots.forget_project(tail[0])
                    return result
            except (stand_console.ConsoleLocked, CatalogConflict) as exc:
                return self.reply(409, {"error": str(exc)})
            except HTTPError as exc:
                return self.reply(exc.code, {"error": f"Контроллер GNS3 вернул HTTP {exc.code}."})
            except LookupError:
                return self.reply(404, {"error": "Проект или файл не найден."})
            except (ValueError, TypeError) as exc:
                return self.reply(400, {"error": str(exc)})
            except (OSError, RuntimeError) as exc:
                return self.reply(502, {"error": str(exc)})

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
                result = self.panel.start_capture(item)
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
                if save:
                    @contextmanager
                    def authorize(active):
                        if (active and active.get("project") == self.panel.args.project and active.get("mode") == "manual"
                                and active.get("status") == "running" and isinstance(changes.get("run"), str)
                                and changes["run"] and changes["run"] == active.get("id")):
                            if self.panel.scenario_runs.cancelled.is_set():
                                raise stand_console.ConsoleLocked("Ручная запись завершает сбор.")
                            yield
                            return
                        with stand_console.shared_lease():
                            if active and active["status"] not in TERMINAL:
                                raise stand_console.ConsoleLocked("Команда не относится к текущей ручной записи.")
                            yield
                    result = self.panel.scenario_runs.manual_action(
                        "dataset", item, lambda event: self.panel.dataset_command(item, stream, changes, event),
                        authorize=authorize)
                else:
                    result = self.panel.dataset_command(item, stream)
            except subprocess.SubprocessError:
                return self.reply(503, {"error": "Устройство не ответило на команду. Проверьте режим управления и обновите значения."})
            return self.reply(409 if "error" in result else 200, result)

        def download_pcap(self, item):
            panel = self.panel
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
            address = urlsplit(self.path)
            parts = address.path.strip("/").split("/")
            if len(parts) < 3 or parts[0] != "panel" or self.headers.get("Origin") != origin:
                return self.process(True)
            project = parts[1]
            panel = panels.get(project)
            tail = parts[2:]
            if not panel and not (tail == ["activate"] and provisioning.is_file()):
                return self.process(True)
            if post_access(tail) != "settings":
                return self.process(True)
            try:
                with stand_console.shared_lease():
                    current = panel.scenario_runs.status() if panel else None
                    if current and current["status"] not in TERMINAL:
                        raise stand_console.ConsoleLocked("Активен сценарий испытаний.")
                    try:
                        return self.process(True)
                    finally:
                        snapshots.forget_project(project)
            except stand_console.ConsoleLocked as exc:
                return self.reply(409, {"error": str(exc)})

        def log_request(self, code="-", size="-"):
            if str(code) not in {"200", "204"}:
                super().log_request(code, size)

    Handler.live_jobs = live_jobs
    return Handler


def project_context(args, project, spec):
    return Panel(argparse.Namespace(**(vars(args) | {
        "project": project,
        "ovs_node": str(UUID(spec["ovs_node"])),
        "bridge": spec["bridge"],
        "autostart_config": Path(spec["autostart_config"]),
        "image": spec["image"],
        "runtime_binary": Path(spec["runtime_binary"]),
    })))


def project_contexts(args):
    profiles = {}
    if args.additional_projects:
        try:
            profiles.update(json.loads(args.additional_projects.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            logging.exception("Cannot read GOOSE project profiles from %s", args.additional_projects)
    for path in sorted((args.root / "configs" / "projects.d").glob("*.json")):
        try:
            profiles[str(UUID(path.stem))] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logging.exception("Cannot read GOOSE project profile %s", path)

    contexts = {args.project: Panel(args)} if args.project else {}
    bridges = {args.bridge: args.project} if args.project else {}
    for identifier, spec in profiles.items():
        try:
            project = str(UUID(identifier))
            bridge = spec["bridge"]
            if bridge in bridges and bridges[bridge] != project:
                raise ValueError(f"Bridge {bridge} belongs to {bridges[bridge]}")
            context = project_context(args, project, spec)
            if project in contexts:
                bridges.pop(contexts[project].args.bridge, None)
            bridges[bridge] = project
            contexts[project] = context
        except (OSError, ValueError, KeyError, TypeError):
            logging.exception("Cannot attach GOOSE project %s", identifier)
    return list(contexts.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--project", type=UUID, help="legacy default OVS profile")
    parser.add_argument("--ovs-node", type=UUID, help="OVS node of the legacy default profile")
    parser.add_argument("--autostart-config", type=Path)
    parser.add_argument("--image", default="goose-device:0.3.2-live.2")
    parser.add_argument("--runtime-binary", type=Path)
    parser.add_argument("--additional-projects", type=Path)
    parser.add_argument("--bridge", default="br-goose-smoke")
    parser.add_argument("--gns3", default="http://127.0.0.1:80")
    parser.add_argument("--origin", default="http://127.0.0.1:3081")
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8089)
    args = parser.parse_args()
    if bool(args.project) != bool(args.ovs_node):
        parser.error("--project and --ovs-node must be supplied together")
    if args.project:
        args.project, args.ovs_node = str(args.project), str(args.ovs_node)
    contexts = project_contexts(args)
    for context in contexts:
        context.restore_ovs_ports()
    request_handler = handler(args, contexts)
    with ThreadingHTTPServer((args.listen, args.port), request_handler) as server:
        # Keep the readback routes available while a worker restores the cascade.
        def finish():
            request_handler.live_jobs.shutdown()
            server.shutdown()
        def interrupt(signum, frame):
            Thread(target=finish, name="GOOSE panel shutdown", daemon=True).start()
        for sig in (signal.SIGINT,signal.SIGTERM):
            signal.signal(sig, interrupt)
        server.serve_forever()


if __name__ == "__main__":
    main()
