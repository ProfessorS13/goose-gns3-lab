#!/usr/bin/env python3
"""Install the single-project GOOSE panel and watcher on a dedicated GNS3 VM."""

import argparse
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


PROJECT = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
ROOT = Path("/opt/gns3-lab-panel")
STATE = Path("/var/lib/gns3-lab-panel")
NETWORK = f"gns3-goose-network-{PROJECT}.service"
WATCHER = f"gns3-goose-autostart-{PROJECT}.service"
PANEL = "gns3-lab-panel.service"
UNIT_DIR = Path("/etc/systemd/system")
TMPFILES = Path("/etc/tmpfiles.d/goose-cascade-measurement.conf")
TMP_RULE = "d /run/gns3-lab-polling 0755 root root -\nf /run/gns3-lab-polling/measurement.lock 0644 root root -\n"
HTTP = build_opener(ProxyHandler({}))


def run(*words):
    return subprocess.check_output(list(map(str, words)), text=True, timeout=100).strip()


def get(url, origin):
    req = Request(url, headers={"Host": urlsplit(origin).netloc, "Origin": origin})
    with HTTP.open(req, timeout=8) as response:
        return json.load(response)


def unit(description, command, requires):
    return (
        f"[Unit]\nDescription={description}\nAfter={requires}\nRequires={requires}\n\n"
        "[Service]\nType=simple\nUser=gns3\nGroup=gns3\nStateDirectory=gns3-lab-panel\n"
        "Environment=PYTHONUNBUFFERED=1\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n"
        f"ExecStart={command}\nRestart=on-failure\nRestartSec=3\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )


def ensure_compatible(path, content):
    if path.is_symlink() or path.exists() and (not path.is_file() or path.read_bytes() != content.encode()):
        raise ValueError(f"Existing configuration differs: {path}")


def publish_new(path, content):
    ensure_compatible(path, content)
    if path.exists():
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content.encode())
    try:
        temporary.chmod(0o644)
        os.link(temporary, path)
    finally:
        temporary.unlink()


def check_unit_slot(name):
    result = subprocess.run(
        ["systemctl", "show", name, "-p", "LoadState", "-p", "FragmentPath", "-p", "DropInPaths"],
        text=True,
        capture_output=True,
        timeout=15,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if fields.get("LoadState") not in {"loaded", "not-found"}:
        raise ValueError(f"Cannot verify {name}: {result.stderr.strip() or fields}")
    if fields.get("DropInPaths") or fields.get("FragmentPath") not in {"", str(UNIT_DIR / name)}:
        raise ValueError(f"Conflicting unit definition for {name}: {fields}")


def check_pollers():
    units = run("systemctl", "list-unit-files", "--type=service", "--no-legend")
    names = [line.split()[0] for line in units.splitlines() if line.split()]
    foreign = [
        name
        for name in names
        if name != WATCHER
        and (
            name.startswith("gns3-goose-autostart")
            or name in {"gns3-timing-autostart.service", "gns3-goose-monitor.service"}
        )
    ]
    if foreign:
        raise ValueError(f"Expected a dedicated guest. Existing polling services: {foreign}")


def sources_for_web(source, scratch):
    # The GNS3 interpreter is user-owned. Never execute it with root privileges.
    # Stage only readable inputs so a root-only source checkout also works.
    (scratch / "assets").mkdir()
    shutil.copytree(source / "assets/panel", scratch / "assets/panel")
    shutil.copyfile(source / "assets/offline-review.css", scratch / "assets/offline-review.css")
    names = (
        "scripts/install_gns3_web_assets.py",
        "scripts/install_gns3_web_ingress.py",
        "scripts/enable-gns3-tap-append.py",
        "tools/gns3_web_ingress.py",
    )
    for name in names:
        dest = scratch / name
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(source / name, dest)
    shutil.copyfile(Path(__file__).with_name("web_files.py"), scratch / "web_files.py")
    for path in scratch.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    scratch.chmod(0o755)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--install", action="store_true")
    parser.add_argument("--origin", default="http://127.0.0.1:24632")
    parser.add_argument("--gns3", default="http://127.0.0.1:80")
    parser.add_argument("--gns3-python", type=Path, default=Path("/home/gns3/.venv/gns3server-venv/bin/python"))
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[3])
    args = parser.parse_args()
    user = pwd.getpwnam("gns3")
    if os.geteuid() or user.pw_uid == 0:
        parser.error("Use sudo on the dedicated GNS3 VM; gns3 must be an unprivileged user")
    if (
        not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(args.gns3_python))
        or not re.fullmatch(r"http://127\.0\.0\.1(?::[0-9]{1,5})?", args.gns3)
        or not re.fullmatch(r"https?://[a-zA-Z0-9.\[\]:-]+", args.origin)
    ):
        parser.error("Expected a loopback guest API, a browser origin, and an absolute GNS3 interpreter path")
    service_user = run("systemctl", "show", "gns3.service", "-p", "User", "--value")
    if service_user != user.pw_name:
        raise ValueError(f"Expected gns3.service to run as gns3; got {service_user!r}")
    as_user = ("runuser", "-u", "gns3", "--")
    if str(args.gns3_python.parent / "gns3server") not in run(
        "systemctl", "show", "gns3.service", "-p", "ExecStart", "--value"
    ):
        raise ValueError("Selected Python virtualenv differs from the gns3.service executable")
    run(
        *as_user,
        "/usr/bin/python3",
        "-I",
        "-B",
        "-c",
        "from hashlib import file_digest; from ctypes import CDLL; "
        "from ctypes.util import find_library; CDLL(find_library('pcap') or 'libpcap.so.0.8')",
    )
    for cmd in (
        "docker",
        "tc",
        "ovs-vsctl",
        "ovs-ofctl",
        "ovs-appctl",
        "ip",
        "ethtool",
        "dumpcap",
        "tshark",
        "tcpdump",
        "systemd-tmpfiles",
    ):
        if not shutil.which(cmd):
            raise ValueError(f"Missing guest program: {cmd}")
    run(*as_user, "docker", "info", "--format", "{{.ServerVersion}}")
    run(*as_user, "sudo", "-n", "ovs-vsctl", "--timeout=5", "list-br")
    for words in (
        ("tc", "-s", "-j", "qdisc", "show", "dev", "tap-bg-cascade"),
        ("tc", "qdisc", "replace", "dev", "tap-bg-cascade", "root", "handle", "1:", "htb", "default", "1"),
        ("ethtool", "-K", "tap-bg-cascade", "gro", "off"),
        ("ovs-ofctl", "-O", "OpenFlow13", "--timeout=4", "dump-flows", "br-g0cb5c3a12e"),
        ("ip", "link", "set", "dev", "tap-bg-cascade", "up"),
        ("/usr/bin/python3", "-I", "-B", str(ROOT / "scripts/gns3_polling.py"), "lease"),
        (
            "/usr/bin/python3",
            "-I",
            "-B",
            str(ROOT / "tools/capture_goose_taps.py"),
            "br-g0cb5c3a12e",
            "tap-0cb5c3a12e0",
        ),
    ):
        run(*as_user, "sudo", "-n", "-l", *words)

    projects = get(args.gns3 + "/v2/projects", args.origin)
    if any(p["status"] != "closed" for p in projects):
        raise ValueError("Close GNS3 projects before installing services and loading controller extensions")
    check_pollers()
    binary = ROOT / "runtime" / f"goose-device-{PROJECT}"
    config = ROOT / "configs" / f"runtime-{PROJECT}.json"
    deps = f"gns3.service docker.service {NETWORK}"
    panel = unit(
        "GOOSE Lab operator panel",
        f"{args.gns3_python} -B {ROOT}/tools/lab_panel.py --root {ROOT} "
        f"--state {STATE} --gns3 {args.gns3} --origin {args.origin} --listen 127.0.0.1 --port 8089",
        deps,
    )
    watcher = unit(
        "GOOSE cascade device startup",
        f"/usr/bin/python3 -B {ROOT}/tools/gns3_autostart.py "
        f"--config {config} --binary {binary} --image goose-device:0.3.2-live.2 --state {STATE} "
        f"--gns3 {args.gns3}",
        deps,
    )
    settings = {UNIT_DIR / PANEL: panel, UNIT_DIR / WATCHER: watcher, TMPFILES: TMP_RULE}
    for path, content in settings.items():
        ensure_compatible(path, content)
    for name in (PANEL, WATCHER):
        check_unit_slot(name)
    if not (UNIT_DIR / PANEL).exists():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 8089))

    with tempfile.TemporaryDirectory() as work:
        scratch = Path(work)
        sources_for_web(args.source.resolve(), scratch)
        cmd = (*as_user, args.gns3_python, "-I", "-B", scratch / "web_files.py", scratch, args.origin)
        plan = json.loads(run(*cmd))
        if args.check:
            print("SERVICES_PREFLIGHT_OK", plan)
            return
        registered = json.loads((ROOT / "configs" / "projects.d" / f"{PROJECT}.json").read_bytes())
        if registered.get("runtime_binary") != str(binary) or registered.get("autostart_config") != str(config):
            raise ValueError("Cascade registry and watcher point to different runtime artifacts")
        for path in (
            binary,
            ROOT / "runtime/goose-bg-source",
            config,
            ROOT / "scripts/gns3_polling.py",
            ROOT / "tools/capture_goose_taps.py",
        ):
            for entry in (path, *path.parents):
                info = entry.lstat()
                if entry.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
                    raise ValueError(f"Not a protected root-owned path: {entry}")
        run(*as_user, "test", "-x", binary)
        run("systemctl", "is-active", NETWORK)
        run(
            *as_user,
            args.gns3_python,
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0,'/opt/gns3-lab-panel/tools'); import lab_panel",
        )
        for path, content in settings.items():
            publish_new(path, content)
        run("systemd-tmpfiles", "--create", TMPFILES)
        run(*cmd, "--install")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", PANEL, WATCHER)
    try:
        available = isinstance(get(args.gns3 + "/goose-lab/panel/projects", args.origin).get("projects"), list)
    except (HTTPError, URLError):
        available = False
    if plan["changed"] or not available:
        if any(p["status"] != "closed" for p in get(args.gns3 + "/v2/projects", args.origin)):
            raise ValueError("A GNS3 project opened during installation; reload deferred")
        run("systemctl", "restart", "gns3.service")
        run("systemctl", "start", PANEL, WATCHER)
    for attempt in range(40):
        try:
            if isinstance(get(args.gns3 + "/goose-lab/panel/projects", args.origin).get("projects"), list):
                run("systemctl", "is-active", PANEL, WATCHER)
                print("CASCADE_SERVICES_READY")
                return
        except (HTTPError, URLError, TimeoutError):
            pass
        time.sleep(0.5)
    raise ValueError("GNS3 reverse proxy or panel is unavailable; inspect the systemd journals")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"CASCADE_SERVICES_ERROR: {error}")
