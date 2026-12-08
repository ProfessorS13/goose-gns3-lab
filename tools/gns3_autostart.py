"""Reconcile GOOSE applications with the lifecycle of selected GNS3 Docker nodes."""

import argparse
from contextlib import suppress
from hashlib import file_digest
import json
import logging
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from lab_devices import DEVICE_CONF, device_lock, enroll_native_devices, read_devices, write_json
from live_link_probe import remote_run


DEVICE_BINARY = "/usr/local/bin/goose-device-live.2"
CONTROL_DIRECTORY = "/run/goose-device-control"
HEALTH_INTERVAL = 12
RETRY_INTERVAL = 5
NETWORK_GRACE = 12
RECOVERY_INTERVAL = 60


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    project = str(UUID(config["project_id"]))
    nodes = {}
    for identifier, spec in config["nodes"].items():
        device, profile = spec["device"], spec["profile"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", device) or profile not in {"base", "multipub"}:
            raise ValueError(f"invalid device or profile for node {identifier}")
        nodes[str(UUID(identifier))] = device, f"/opt/goose-device/generated/{profile}/{device}.json", None
    return project, nodes


def active_nodes(base):
    try:
        with urlopen(base + "/nodes", timeout=4) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return []
        raise


def container_states(containers):
    if not containers:
        return {}
    template = "{{.Id}}\t{{.Name}}\t{{.State.Status}}\t{{.State.StartedAt}}"
    output = remote_run(["docker", "inspect", "--type", "container", "--format", template, *containers])
    result = {}
    for line in output.splitlines():
        identifier, name, status, started = line.split("\t")
        if status == "running":
            result[identifier] = (name.removeprefix("/"), started)
    return result


def has_runtime(container):
    for line in remote_run(["docker", "top", container, "-eo", "pid,args"]).splitlines()[1:]:
        _, _, command = line.strip().partition(" ")
        try:
            arguments = shlex.split(command)
        except ValueError:
            continue
        if (arguments and PurePosixPath(arguments[0]).name in {"goose-device", "goose-device-live.2"}
                and "--config" in arguments[1:]):
            return True
    return False


def interface_flags(container):
    output = remote_run(["docker", "exec", container, "ip", "-j", "link", "show"])
    return next((set(link["flags"]) for link in json.loads(output) if link["ifname"] == "eth0"), None)


def launch_runtime(container, config, source, binary):
    if source:
        remote_run(["docker", "cp", str(source), f"{container}:{config}"])
    remote_run(["docker", "exec", container, "test", "-r", config])
    with Path(binary).open("rb") as executable:
        expected = file_digest(executable, "sha256").hexdigest()
    installed = None
    try:
        remote_run(["docker", "exec", container, "test", "-x", DEVICE_BINARY])
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
    else:
        installed = remote_run(["docker", "exec", container, "sha256sum", "--", DEVICE_BINARY]).split()[0]
    if installed != expected:
        staged = f"{DEVICE_BINARY}.{uuid4().hex}.tmp"
        try:
            remote_run(["docker", "cp", str(binary), f"{container}:{staged}"])
            remote_run(["docker", "exec", container, "test", "-x", staged])
            copied = remote_run(["docker", "exec", container, "sha256sum", "--", staged]).split()[0]
            if copied != expected:
                raise ValueError("Контрольная сумма рантайма устройства после копирования отличается.")
            remote_run(["docker", "exec", container, "mv", "-fT", "--", staged, DEVICE_BINARY])
        except Exception:
            with suppress(OSError, subprocess.SubprocessError):
                remote_run(["docker", "exec", container, "rm", "-f", "--", staged])
            raise
    remote_run([
        "docker", "exec", "-d", "-e", "GOOSE_LIVE_RX=1", container,
        "flock", "-n", "-F", "/run/gns3-goose-runtime.lock", DEVICE_BINARY,
        "--config", config, "--control-dir", CONTROL_DIRECTORY,
    ])


STOP_MANAGED_RUNTIME = r"""from pathlib import Path
import os
import select
import signal
import sys

for path in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        with open(path, 'rb') as stream:
            args = stream.read().split(b'\x00')
        if len(args) != 6 or args[0] != os.fsencode(sys.argv[1]) or args[1] != b'--config' or args[3:] != [
            b'--control-dir', os.fsencode(sys.argv[2]), b''
        ]:
            continue
        process = os.pidfd_open(int(path.parent.name))
        try:
            if path.read_bytes().split(b'\x00') != args:
                continue
            signal.pidfd_send_signal(process, signal.SIGTERM)
            if not select.select([process], [], [], 2)[0]:
                sys.exit('GOOSE runtime did not stop')
        finally:
            os.close(process)
    except (FileNotFoundError, ProcessLookupError):
        continue
"""


def stop_managed_runtime(container):
    remote_run(["docker", "exec", "-i", container, "python3", "-", DEVICE_BINARY, CONTROL_DIRECTORY],
               source=STOP_MANAGED_RUNTIME)
    if has_runtime(container):
        raise ValueError("В контейнере уже работает другой процесс GOOSE. Проверьте консоль узла.")


def recover_network(base, identifier, container):
    url = base + "/nodes/" + identifier
    with urlopen(url, timeout=5) as response:
        current = json.load(response)
    if current["status"] != "started" or current["properties"].get("container_id") != container:
        return False
    with urlopen(url + "/links", timeout=5) as response:
        links = json.load(response)
    if not any(end["node_id"] == identifier and end["adapter_number"] == 0
               for link in links for end in link["nodes"]):
        return False
    if interface_flags(container) is not None:
        return False
    for action in ("stop", "start"):
        request = Request(url + "/" + action, data=b"{}", headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=30) as response:
            response.read()
    return True


def reconcile(base, project, nodes, available, binary, checks, missing, recoveries, running):
    targets = {}
    for node in available:
        identifier = node["node_id"]
        if identifier not in nodes or node["status"] != "started" or node["node_type"] != "docker":
            continue
        device, config, source = nodes[identifier]
        container = node["properties"].get("container_id")
        if node["name"] == device and isinstance(container, str) and re.fullmatch(r"[0-9a-f]{64}", container):
            targets[container] = identifier, device, config, source

    for container in checks.keys() - targets.keys():
        del checks[container]
        missing.pop(container, None)
        running.pop(container, None)
    states = container_states(targets)
    for container, (identifier, device, config, source) in targets.items():
        expected = f"GNS3.{device}.{project}"
        name, started = states.get(container, ("", ""))
        if name != expected:
            checks.pop(container, None)
            missing.pop(container, None)
            running.pop(container, None)
            continue
        now = time.monotonic()
        last_start, next_check = checks.get(container, ("", 0))
        if last_start == started and now < next_check:
            continue
        checks[container] = started, now + RETRY_INTERVAL
        running.pop(container, None)
        try:
            flags = interface_flags(container)
            if flags is None:
                absent_start, since = missing.get(container, (started, now))
                if absent_start != started:
                    since = now
                missing[container] = started, since
                if now - since >= NETWORK_GRACE and now >= recoveries.get(identifier, 0):
                    recoveries[identifier] = now + RECOVERY_INTERVAL
                    if recover_network(base, identifier, container):
                        logging.info("reconnected eth0 for %s after Docker restart", device)
                continue
            missing.pop(container, None)
            if has_runtime(container):
                checks[container] = started, now + HEALTH_INTERVAL
                running[container] = identifier
            elif {"UP", "LOWER_UP"} <= flags:
                launch_runtime(container, config, source, binary)
                logging.info("launched device=%s container=%s", device, container[:12])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            logging.warning("launch check failed for %s: %s", device, error)


def reconcile_devices(base, project, nodes, available, state, binary, checks, missing, recoveries, running):
    """Reconcile only the selected project's managed runtimes in one bounded pass."""
    with device_lock(state, project):
        records = read_devices(state, project)
        dynamic = {identifier: (config["device"]["device_id"], DEVICE_CONF, path)
                   for identifier, (path, config) in records.items()
                   if config["publications"] or config["subscriptions"]}
        baseline = {identifier: spec for identifier, spec in nodes.items() if identifier not in records}
        reconcile(base, project, baseline | dynamic, available, binary, checks, missing, recoveries, running)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--image")
    parser.add_argument("--state", type=Path, default=Path("/var/lib/gns3-lab-panel"))
    parser.add_argument("--gns3", default="http://127.0.0.1:80")
    args = parser.parse_args()
    project, nodes = load_config(args.config)
    if not args.binary.is_file():
        parser.error("runtime binary is missing")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    base = f"{args.gns3.rstrip('/')}/v2/projects/{project}"
    checks = {}
    missing = {}
    recoveries = {}
    running = {}
    last_error = None
    while True:
        try:
            available = active_nodes(base)
            template = args.config.parent.parent / "generated" / "base" / "uso-02.json"
            enroll_native_devices(args.state, project, available, nodes, template, args.image)
            reconcile_devices(base, project, nodes, available, args.state, args.binary,
                              checks, missing, recoveries, running)
            write_json(args.state / project / "runtime-status.json",
                       {"at": time.monotonic(), "nodes": {node: container for container, node in running.items()}})
            last_error = None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            if str(error) != last_error:
                logging.warning("GNS3 lifecycle check: %s", error)
                last_error = str(error)
        time.sleep(2)


if __name__ == "__main__":
    main()
