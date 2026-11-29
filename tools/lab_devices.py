"""Read the managed devices and status persisted for a GNS3 project."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import UUID


DEVICE_NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
DEVICE_CONF = "/run/gns3-goose-device.json"
SUPPORTED_IMAGES = {"goose-device:0.3.2-live.1", "goose-device:0.3.2-live.2"}


def read_devices(state, project):
    directory = state / project / "devices"
    devices = {}
    for path in directory.glob("*.json"):
        try:
            identifier = str(UUID(path.stem))
            config = json.loads(path.read_text(encoding="utf-8"))
            if DEVICE_NAME.fullmatch(config["device"]["device_id"]):
                devices[identifier] = (path, config)
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            continue
    return devices


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(data, output, ensure_ascii=False, allow_nan=False, indent=2)
            output.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def device_lock(state, project):
    import fcntl

    directory = state / project / "devices"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".registry.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def reserve_device(state, project, identifier, name, template, records):
    used = {stream["goose"]["appid"] for _, config in records.values()
            for stream in config["publications"]}
    appid = next((number for number in range(1100, 65536) if number not in used), None)
    if appid is None:
        raise ValueError("Нет свободных APPID.")
    config = json.loads(template.read_text(encoding="utf-8"))
    config["device"]["device_id"] = name
    config["subscriptions"] = []
    publication = config["publications"][0]
    publication.update(stream_id=f"{name}.status", publisher=name)
    publication["goose"].update(appid=appid, gocb_ref=f"{name}/LLN0$GO$gcbStatus",
                                dataset_ref=f"{name}/LLN0$Status", go_id=f"{name}.status")
    config["source_project_sha256"] = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    path = state / project / "devices" / f"{identifier}.json"
    write_json(path, config)
    return path, config


def enroll_native_devices(state, project, nodes, baseline, template, image=None):
    records = read_devices(state, project)
    images = SUPPORTED_IMAGES | ({image} if image else set())
    candidates = [node for node in nodes
                  if node["node_type"] == "docker"
                  and node["node_id"] not in baseline and node["node_id"] not in records
                  and node["properties"].get("image") in images
                  and DEVICE_NAME.fullmatch(node["name"])]
    if not candidates:
        return records
    with device_lock(state, project):
        records = read_devices(state, project)
        for node in candidates:
            identifier = str(UUID(node["node_id"]))
            if identifier not in records:
                records[identifier] = reserve_device(state, project, identifier, node["name"], template, records)
    return records
