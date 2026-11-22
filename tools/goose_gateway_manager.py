"""Manage the goose-04 GOOSE to OPC UA gateway from the lab panel."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from threading import RLock
from uuid import uuid4
from xml.etree import ElementTree


DEVICE = "goose-04"
OPCUA_BRIDGE = "br-opcua97d5"
OPCUA_ADDRESS = "10.97.0.1/24"
OPCUA_ENDPOINT = "opc.tcp://10.97.0.1:4840/goose-gateway/"
CAPTURE_DESCRIPTION = "goose-04 · APPID 1100 · goose-04/LLN0$GO$gcbStatus"
MAX_NODESET_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
IDENTIFIER = re.compile(r"[0-9a-f]{32}")
DOCTYPE = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


class GatewayManager:
    def __init__(self, root, state, project, capture_iface):
        self.root = Path(root)
        self.state = Path(state) / project / "gateway" / DEVICE
        self.capture_iface = capture_iface
        self.nodesets_dir = self.state / "nodesets"
        self.metadata_path = self.state / "nodesets.json"
        self.config_path = self.state / "gateway.json"
        self.pid_path = self.state / "gateway.pid"
        self.log_path = self.state / "gateway.log"
        self.runtime = self.root / "gateway_runtime"
        self.lock = RLock()

    def ip(self, *arguments):
        command = ["ip", *arguments]
        if os.geteuid() != 0:
            command = ["sudo", "-n", *command]
        return subprocess.run(command, check=True, text=True, capture_output=True).stdout.strip()

    def bridge_address(self):
        try:
            rows = json.loads(self.ip("-j", "-4", "addr", "show", "dev", OPCUA_BRIDGE))
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        return any(address.get("local") == "10.97.0.1"
                   for row in rows for address in row.get("addr_info", []))

    def ensure_network(self):
        self.ip("link", "set", OPCUA_BRIDGE, "up")
        if not self.bridge_address():
            self.ip("addr", "replace", OPCUA_ADDRESS, "dev", OPCUA_BRIDGE)
        if not self.bridge_address():
            raise ValueError("Не удалось назначить 10.97.0.1/24 на " + OPCUA_BRIDGE)

    def python(self):
        configured = os.environ.get("GOOSE_GATEWAY_PYTHON")
        candidates = [configured, "/opt/goose-gateway-venv/bin/python", sys.executable]
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return str(candidate)
        raise ValueError("Не найден Python для OPC UA шлюза.")

    def read_metadata(self):
        try:
            rows = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict) and IDENTIFIER.fullmatch(str(row.get("id", "")))]

    def write_metadata(self, rows):
        atomic_json(self.metadata_path, rows)

    def pid(self):
        try:
            value = int(self.pid_path.read_text(encoding="utf-8").strip())
            return value if value > 1 else None
        except (OSError, ValueError):
            return None

    def is_running(self):
        value = self.pid()
        if value is None:
            return False
        try:
            os.kill(value, 0)
            command = Path(f"/proc/{value}/cmdline").read_bytes().replace(b"\0", b" ")
        except (OSError, ProcessLookupError):
            return False
        return str(self.config_path).encode() in command and b"run_gateway.py" in command

    def log_tail(self):
        try:
            with self.log_path.open("rb") as source:
                source.seek(max(0, source.seek(0, 2) - 8000))
                return source.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def status(self):
        try:
            python_ready = Path(self.python()).is_file()
        except ValueError:
            python_ready = False
        available = (self.runtime / "run_gateway.py").is_file() and python_ready
        return {
            "device": DEVICE,
            "available": available,
            "running": self.is_running(),
            "pid": self.pid() if self.is_running() else None,
            "endpoint": OPCUA_ENDPOINT,
            "capture_iface": self.capture_iface,
            "subscription": CAPTURE_DESCRIPTION,
            "bridge": OPCUA_BRIDGE,
            "bridge_address": "10.97.0.1" if self.bridge_address() else None,
            "nodesets": [{key: value for key, value in row.items() if key in
                          ("id", "name", "bytes", "uploaded_at", "nodes")}
                         for row in self.read_metadata()],
            "log": self.log_tail()[-6000:],
        }

    def validate_nodeset(self, name, content):
        if not isinstance(name, str) or not name or len(name) > 180:
            raise ValueError("Некорректное имя файла NodeSet2.")
        if Path(name).name != name or any(ord(char) < 32 for char in name):
            raise ValueError("Имя файла не должно содержать путь.")
        if not name.lower().endswith(".xml"):
            raise ValueError("NodeSet2 должен быть XML-файлом с расширением .xml.")
        if not isinstance(content, str):
            raise ValueError("Ожидается base64-содержимое NodeSet2.")
        try:
            raw = base64.b64decode(content, validate=True)
        except (ValueError, TypeError):
            raise ValueError("Не удалось декодировать содержимое NodeSet2.") from None
        if not raw or len(raw) > MAX_NODESET_BYTES:
            raise ValueError("Размер одного NodeSet2 должен быть от 1 байта до 8 МиБ.")
        if DOCTYPE.search(raw):
            raise ValueError("NodeSet2 с DOCTYPE или ENTITY не принимается.")
        try:
            root = ElementTree.fromstring(raw)
        except ElementTree.ParseError as error:
            raise ValueError("Некорректный XML NodeSet2: " + str(error)) from None
        if root.tag.rsplit("}", 1)[-1] != "UANodeSet":
            raise ValueError("Корневой элемент NodeSet2 должен быть UANodeSet.")
        return raw, len(root.findall("*"))

    def upload_nodeset(self, name, content):
        raw, nodes = self.validate_nodeset(name, content)
        with self.lock:
            rows = self.read_metadata()
            total = sum(int(row.get("bytes", 0)) for row in rows) + len(raw)
            if total > MAX_TOTAL_BYTES:
                raise ValueError("Суммарный размер NodeSet2 превышает 32 МиБ.")
            identifier = uuid4().hex
            self.nodesets_dir.mkdir(parents=True, exist_ok=True)
            (self.nodesets_dir / (identifier + ".xml")).write_bytes(raw)
            rows.append({"id": identifier, "name": name, "bytes": len(raw),
                         "uploaded_at": utc_now(), "nodes": nodes})
            self.write_metadata(rows)
            self.apply_restart()
        return self.status()

    def remove_nodeset(self, identifier):
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
            raise ValueError("Некорректный идентификатор NodeSet2.")
        with self.lock:
            rows = self.read_metadata()
            row = next((item for item in rows if item["id"] == identifier), None)
            if row is None:
                raise LookupError("NodeSet2 не найден.")
            rows.remove(row)
            self.write_metadata(rows)
            (self.nodesets_dir / (identifier + ".xml")).unlink(missing_ok=True)
            self.apply_restart()
        return self.status()

    def clear_nodesets(self):
        with self.lock:
            rows = self.read_metadata()
            self.write_metadata([])
            for row in rows:
                (self.nodesets_dir / (row["id"] + ".xml")).unlink(missing_ok=True)
            self.apply_restart()
        return self.status()

    def configuration(self):
        nodesets = [str(self.nodesets_dir / (row["id"] + ".xml")) for row in self.read_metadata()]
        missing = [path for path in nodesets if not Path(path).is_file()]
        if missing:
            self.write_metadata([row for row in self.read_metadata()
                                 if (self.nodesets_dir / (row["id"] + ".xml")).is_file()])
            nodesets = [str(self.nodesets_dir / (row["id"] + ".xml")) for row in self.read_metadata()]
        return {
            "format": "goose-gateway",
            "version": 1,
            "capture": {"iface": self.capture_iface, "use_bpf": True},
            "opcua": {
                "endpoint": OPCUA_ENDPOINT,
                "server_name": "GOOSE-OPC UA Gateway · goose-04",
                "application_uri": "urn:goose-suite:gateway:goose-04",
                "namespace_uri": "urn:goose-suite:goose",
                "root_folder": "GOOSE",
                "security_policies": ["None"],
                "certificate": "pki/server_cert.der",
                "private_key": "pki/server_key.pem",
                "allow_anonymous": True,
                "users": [],
                "nodeset_files": nodesets,
            },
            "supervision": {"ttl_margin_ms": 0},
            "auto_discover": False,
            "subscriptions": [{
                "name": "goose-04_status",
                "appid": 1100,
                "dst_mac": "01:0C:CD:01:00:12",
                "gocb_ref": "goose-04/LLN0$GO$gcbStatus",
                "conf_rev": 1,
                "description": CAPTURE_DESCRIPTION,
                "dataset": [
                    {"name": "status_1", "type": "BOOLEAN"},
                    {"name": "status_2", "type": "BOOLEAN"},
                ],
            }],
        }

    def start(self):
        with self.lock:
            if self.is_running():
                return self.status()
            if not (self.runtime / "run_gateway.py").is_file():
                raise ValueError("Runtime OPC UA шлюза не установлен.")
            python = self.python()
            dependencies = subprocess.run([python, "-c", "import asyncua, scapy"],
                                          capture_output=True, text=True)
            if dependencies.returncode:
                raise ValueError("В venv шлюза нет asyncua или scapy: " +
                                 dependencies.stderr.strip()[-300:])
            self.ensure_network()
            atomic_json(self.config_path, self.configuration())
            self.state.mkdir(parents=True, exist_ok=True)
            log = self.log_path.open("wb")
            try:
                process = subprocess.Popen(
                    [python, "-u", str(self.runtime / "run_gateway.py"), "--config", str(self.config_path),
                     "--log-level", "INFO", "--status-period", "5"],
                    cwd=self.runtime, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True)
            finally:
                log.close()
            self.pid_path.write_text(str(process.pid) + "\n", encoding="utf-8")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise ValueError("Шлюз завершился при запуске: " + self.log_tail()[-500:])
                if "OPC UA сервер запущен" in self.log_tail():
                    break
                time.sleep(0.1)
            if not self.is_running():
                raise ValueError("Шлюз не подтвердил запуск: " + self.log_tail()[-500:])
        return self.status()

    def stop(self):
        with self.lock:
            value = self.pid()
            if value is None:
                self.pid_path.unlink(missing_ok=True)
                return self.status()
            if not self.is_running():
                self.pid_path.unlink(missing_ok=True)
                return self.status()
            os.kill(value, signal.SIGTERM)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                try:
                    os.kill(value, 0)
                except (OSError, ProcessLookupError):
                    break
                time.sleep(0.1)
            else:
                os.kill(value, signal.SIGKILL)
            self.pid_path.unlink(missing_ok=True)
        return self.status()

    def apply_restart(self):
        if self.is_running():
            active = self.pid()
            if active is not None:
                os.kill(active, signal.SIGTERM)
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    try:
                        os.kill(active, 0)
                    except (OSError, ProcessLookupError):
                        break
                    time.sleep(0.1)
                else:
                    os.kill(active, signal.SIGKILL)
            self.pid_path.unlink(missing_ok=True)
            self.start()
