#!/usr/bin/env python3
"""Install and start the saved GOOSE cascade in a dedicated GNS3 appliance."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEST = Path("/opt/gns3-lab-panel")
STATE = HERE / "state"
PROJECT = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
NAME = "goose-nps-cascade-dev"
NETWORK = f"gns3-goose-network-{PROJECT}.service"
MARKER = DEST / ".portable-install.json"
HTTP = build_opener(ProxyHandler({}))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def checked_files():
    files = json.loads((HERE / "payload.json").read_bytes())["files"]
    release = {
        row["path"]: row["sha256"]
        for row in json.loads((ROOT / "RELEASE_MANIFEST.json").read_bytes())["files"]
    }
    if release.get("deploy/cascade/payload.json") != digest(HERE / "payload.json"):
        raise ValueError("Deployment payload differs from the release manifest")
    for name, expected in files.items():
        path = PurePosixPath(name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or (ROOT / path).is_symlink()
            or digest(ROOT / path) != expected
            or release.get(name) != expected
        ):
            raise ValueError(f"Payload SHA-256 mismatch: {name}")
    saved = json.loads((STATE / "manifest.json").read_bytes())
    for name, expected in saved["files"].items():
        if files.get("deploy/cascade/state/" + name) != expected:
            raise ValueError(f"State manifest mismatch: {name}")
    # Verify both the reference ELF and the inputs for the device build.
    run(sys.executable, "-B", HERE / "runtime/prepare.py", "--check")
    print(
        f"CASCADE_FILES_OK {len(files)} files, {len(saved['files'])} state entries",
        flush=True,
    )
    return files


def run(*words):
    subprocess.run(list(map(str, words)), check=True)


def api(args, path, *, post=False):
    headers = {"Host": urlsplit(args.origin).netloc, "Origin": args.origin}
    request = Request(
        args.gns3 + "/v2/" + path, headers=headers, data=b"" if post else None
    )
    with HTTP.open(request, timeout=60) as response:
        body = response.read()
        return json.loads(body) if body else None


def start(args):
    projects = api(args, "projects")
    foreign = [
        p["name"]
        for p in projects
        if p["project_id"] != PROJECT and p["status"] != "closed"
    ]
    if foreign:
        raise ValueError(
            f"Close the other projects before starting the cascade: {foreign}"
        )
    (target,) = [
        p for p in projects if p["project_id"] == PROJECT and p["name"] == NAME
    ]
    route = f"projects/{PROJECT}"
    existing = [] if target["status"] == "closed" else api(args, route + "/nodes")
    owned = {
        n["properties"].get("container_id")
        for n in existing
        if n["node_type"] == "docker"
    }
    active = set(
        subprocess.check_output(
            ["docker", "ps", "-q", "--no-trunc"], text=True
        ).splitlines()
    )
    if active - owned:
        raise ValueError(
            "A running Docker container belongs to another project or service"
        )
    run(
        "systemctl",
        "start",
        NETWORK,
        "gns3-lab-panel.service",
        f"gns3-goose-autostart-{PROJECT}.service",
    )
    if target["status"] == "closed":
        api(args, route + "/open", post=True)
    nodes = api(args, route + "/nodes")
    expected = json.loads((STATE / f"project/{NAME}.gns3").read_bytes())["topology"][
        "nodes"
    ]
    if {(n["node_id"], n["name"], n["node_type"]) for n in nodes} != {
        (n["node_id"], n["name"], n["node_type"]) for n in expected
    }:
        raise ValueError("GNS3 node inventory differs from the saved topology")
    for node in sorted(
        nodes, key=lambda n: (n["name"] in ("kc-01", "bg-01"), n["name"])
    ):
        if node["node_type"] == "docker" and node["status"] != "started":
            api(args, route + "/nodes/" + node["node_id"] + "/start", post=True)
    run(
        sys.executable,
        "-B",
        HERE / "verify.py",
        "--origin",
        args.origin,
        "--gns3",
        args.gns3,
        "--wait",
        "120",
    )


def service_args(args):
    return [
        "--gns3",
        args.gns3,
        "--origin",
        args.origin,
        "--gns3-python",
        args.gns3_python,
    ]


def guest_file(source, dest):
    # The controller owns its project/state directories. Drop privileges before
    # accessing those paths, including on an interrupted installation.
    prefix = ["runuser", "-u", "gns3", "--"]
    run(*prefix, "mkdir", "-p", dest.parent)
    found = subprocess.run([*prefix, "test", "-e", dest]).returncode == 0
    if found:
        run(*prefix, "cmp", "-s", source, dest)
    else:
        run(*prefix, "install", "-m", "0644", source, dest)


def protected_text(path, data):
    if path.is_symlink() or path.exists() and path.read_text() != data:
        raise ValueError(f"Existing system configuration differs: {path}")
    if not path.exists():
        with path.open("x", encoding="utf-8") as file:
            file.write(data)


def host_config():
    conf = Path("/etc/sysctl.d/98-goose-cascade.conf")
    sysctl = json.loads((STATE / "network.json").read_bytes())["sysctl"]
    protected_text(conf, "".join(f"{key} = {value}\n" for key, value in sysctl.items()))
    run("sysctl", "-p", conf)
    path = Path("/etc/systemd/system") / NETWORK
    protected_text(
        path,
        "[Unit]\nDescription=Restore GOOSE cascade TAP, veth and OVS queues\n"
        "Requires=openvswitch-switch.service\nAfter=openvswitch-switch.service systemd-sysctl.service\n"
        "Before=gns3.service\n[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        f"ExecStart=/usr/bin/python3 -B {DEST}/deploy/cascade/network.py\n"
        "[Install]\nWantedBy=multi-user.target\n",
    )
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", NETWORK)


def save_phase(settings, phase):
    temp = MARKER.with_suffix(".tmp")
    temp.write_text(json.dumps({**settings, "phase": phase}) + "\n")
    temp.replace(MARKER)


def install(args, files):
    import fcntl
    import pwd

    if os.geteuid() or platform.machine() != "x86_64":
        raise ValueError("Use sudo inside a Linux/amd64 GNS3 appliance")
    with Path("/run/lock/goose-cascade-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        guest = pwd.getpwnam("gns3")
        settings = {
            "payload": digest(HERE / "payload.json"),
            "origin": args.origin,
            "gns3": args.gns3,
            "projects": str(args.projects_dir),
            "gns3_python": str(args.gns3_python),
        }
        project_dir = args.projects_dir / NAME
        state_dir = Path("/var/lib/gns3-lab-panel") / PROJECT
        phase = None
        if DEST.exists():
            if not MARKER.is_file() or MARKER.is_symlink() or DEST.is_symlink():
                raise ValueError(f"Unmanaged installation at {DEST}. Use a fresh VM.")
            record = json.loads(MARKER.read_bytes())
            phase = record.pop("phase")
            if record != settings:
                raise ValueError(
                    "Installation inputs differ from the original invocation"
                )
        elif args.start:
            raise ValueError("The cascade has not been installed")
        if phase in ("installed", "ready"):
            start(args)
            save_phase(settings, "ready")
            return
        if args.start:
            raise ValueError("Installation is incomplete. Resume with --install.")
        projects = api(args, "projects")
        if any(p["status"] != "closed" for p in projects):
            raise ValueError("Close open GNS3 projects before installation")
        if phase is None and (
            not args.projects_dir.is_dir()
            or project_dir.exists()
            or state_dir.exists()
            or any(p["project_id"] == PROJECT or p["name"] == NAME for p in projects)
        ):
            raise ValueError(
                "Expected an existing projects directory and an unused cascade project / state"
            )
        if subprocess.check_output(["docker", "ps", "-q"]).strip():
            raise ValueError("A running Docker container occupies this appliance")
        run(
            sys.executable,
            "-B",
            HERE / "services/install_services.py",
            "--check",
            *service_args(args),
        )
        if phase is None:
            DEST.mkdir(mode=0o755)
            save_phase(settings, "preparing")
        for name in [*files, "deploy/cascade/payload.json", "RELEASE_MANIFEST.json"]:
            src, dst = ROOT / name, DEST / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists() and digest(src) != digest(dst):
                raise ValueError(f"Installed source differs: {dst}")
            if not dst.exists():
                mode = (
                    0o755
                    if name.startswith("scripts/") and src.read_bytes()[:2] == b"#!"
                    else 0o644
                )
                with tempfile.NamedTemporaryFile(dir=dst.parent) as temp:
                    with src.open("rb") as source:
                        shutil.copyfileobj(source, temp)
                    temp.flush()
                    os.fchmod(temp.fileno(), mode)
                    os.fsync(temp.fileno())
                    os.link(temp.name, dst)
        installed = DEST / "deploy/cascade"
        seed = installed / "state"
        for src in (seed / "configs").rglob("*.json"):
            dst = DEST / "configs" / src.relative_to(seed / "configs")
            dst.parent.mkdir(parents=True, exist_ok=True)
            protected_text(dst, src.read_text())
        run(sys.executable, "-B", installed / "runtime/prepare.py")
        host_config()
        if not state_dir.parent.exists():
            run(
                "install",
                "-d",
                "-m",
                "0755",
                "-o",
                "gns3",
                "-g",
                "gns3",
                state_dir.parent,
            )
        for src in (seed / "panel").rglob("*.json"):
            guest_file(src, state_dir / src.relative_to(seed / "panel"))
        guest_file(seed / f"project/{NAME}.gns3", project_dir / f"{NAME}.gns3")
        guest_file(
            DEST / "assets/symbols/goose-plc.svg",
            Path(guest.pw_dir) / "GNS3/symbols/goose-plc.svg",
        )
        run(
            sys.executable,
            "-B",
            installed / "services/install_services.py",
            "--install",
            *service_args(args),
        )
        if not any(p["project_id"] == PROJECT for p in api(args, "projects")):
            run("systemctl", "restart", "gns3.service")
            for attempt in range(45):
                try:
                    if any(p["project_id"] == PROJECT for p in api(args, "projects")):
                        break
                except OSError:
                    pass
                time.sleep(1)
            else:
                raise ValueError(f"Project not discovered by GNS3 in {project_dir}")
        save_phase(settings, "installed")
        start(args)
        save_phase(settings, "ready")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("check-files", "install", "start"):
        mode.add_argument("--" + name, action="store_true")
    parser.add_argument("--origin", default="http://127.0.0.1:24632")
    parser.add_argument("--gns3", default="http://127.0.0.1:80")
    parser.add_argument(
        "--gns3-python",
        type=Path,
        default=Path("/home/gns3/.venv/gns3server-venv/bin/python"),
    )
    parser.add_argument("--projects-dir", type=Path, default=Path("/opt/gns3/projects"))
    args = parser.parse_args()
    files = checked_files()
    if not args.check_files:
        install(args, files)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"CASCADE_INSTALL_ERROR: {error}")
