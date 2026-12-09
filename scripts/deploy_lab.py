#!/usr/bin/env python3
"""Install the lab on a dedicated Linux GNS3 2.2 VM."""
import argparse
from ctypes.util import find_library
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid5


SOURCE = Path(__file__).resolve().parents[1]
INSTALL = Path("/opt/gns3-lab-panel")
STATE = Path("/var/lib/gns3-lab-panel")
UNITS = Path("/etc/systemd/system")
TAP_MAC_RULE = Path("/etc/systemd/network/10-gns3-tap-mac.link")
POSITIONS = {"uso-01": (-380, -150), "uso-02": (-380, 150), "kc-01": (380, 0)}


def run(*command, capture=False):
    result = subprocess.run(command, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def install_tap_mac_rule():
    from install_gns3_web_ingress import atomic_write

    content = b"[Match]\nOriginalName=tap-gns3-e*\n\n[Link]\nMACAddressPolicy=none\n"
    TAP_MAC_RULE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(TAP_MAC_RULE, content)
    info = TAP_MAC_RULE.stat()
    if (info.st_uid, info.st_gid) != (0, 0):
        os.chown(TAP_MAC_RULE, 0, 0)
    if stat.S_IMODE(info.st_mode) != 0o644:
        TAP_MAC_RULE.chmod(0o644)
    # Also recover from interruption between writing the file and reloading udev.
    # Reload only affects future device events; do not trigger rules on existing links.
    run("udevadm", "control", "--reload")


def api(base, path, data=None):
    request = Request(base + "/v2/" + path,
                      data=None if data is None else json.dumps(data).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=40) as response:
            content = response.read()
            return json.loads(content) if content else None
    except HTTPError as error:
        raise ValueError(f"GNS3 {path}: HTTP {error.code}: {error.read(1200).decode(errors='replace')}") from error


def managed_taps(project, bridge):
    path = STATE / str(project) / "ovs-ports.json"
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if registry["bridge"] != bridge:
        raise ValueError(f"{path}: TAP registry is for another bridge.")
    return registry["ports"]


def network(bridge, taps, owner="gns3"):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", bridge):
        raise ValueError("Invalid Linux bridge name.")
    if any(not re.fullmatch(r"tap-[a-z0-9][a-z0-9_-]{0,10}", tap) for tap in taps):
        raise ValueError("Expected valid TAP names.")
    uid = str(pwd.getpwnam(owner).pw_uid)
    run("ovs-vsctl", "--timeout=5", "--may-exist", "add-br", bridge)
    run("ip", "link", "set", "dev", bridge, "up")
    ports = set(run("ovs-vsctl", "--timeout=5", "list-ports", bridge, capture=True).splitlines())
    for tap in dict.fromkeys(taps):
        iface = Path("/sys/class/net") / tap
        if not iface.exists():
            run("ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", uid)
        elif not (iface / "tun_flags").is_file() or int((iface / "tun_flags").read_text(), 0) & 3 != 2:
            raise ValueError(f"{tap} is not a TAP interface.")
        if tap not in ports:
            if (iface / "master").exists():
                raise ValueError(f"{tap} belongs to another bridge.")
            run("ovs-vsctl", "--timeout=5", "--may-exist", "add-port", bridge, tap)
        run("ip", "link", "set", "dev", tap, "up")


def install_network_service(project, bridge, taps, user):
    service = f"gns3-goose-network-{project}.service"
    command = shlex.join(map(str, [sys.executable, INSTALL / "scripts/deploy_lab.py", "--network", bridge, *taps,
                                   "--network-project", project, "--user", user]))
    (UNITS / service).write_text(
        "[Unit]\nDescription=Prepare isolated OVS and TAP for GOOSE\n"
        "Requires=openvswitch-switch.service\nAfter=openvswitch-switch.service\nBefore=gns3.service\n"
        f"\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart={command}\n"
        "\n[Install]\nWantedBy=gns3.service\n", encoding="utf-8")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", service)
    run("systemctl", "restart", service)


def create_topology(args, image):
    if any(p["name"] == args.create for p in api(args.gns3, "projects")):
        raise ValueError("Project name already exists. Use --project UUID to bind an existing project.")
    suffix = hashlib.sha256(args.create.encode()).hexdigest()[:8]
    bridge = args.bridge or f"br-g{suffix}"
    taps = [f"tap-{suffix}{index}" for index in range(len(POSITIONS))]
    if any((Path("/sys/class/net") / item).exists() for item in (bridge, *taps)):
        raise ValueError("Bootstrap interfaces already exist. Choose another project name.")
    network(bridge, taps, args.user)
    project = api(args.gns3, "projects", {"name": args.create})["project_id"]
    print(f"GNS3_PROJECT={project}", flush=True)
    prefix = f"projects/{project}/"
    switch = api(args.gns3, prefix + "nodes", {
        "name": "OVS", "node_type": "cloud", "compute_id": "local", "x": 0, "y": 0,
        "symbol": ":/symbols/classic/ethernet_switch.svg",
        "properties": {"ports_mapping": [
            {"name": tap, "interface": tap, "type": "tap", "port_number": index}
            for index, tap in enumerate(taps)
        ]},
    })["node_id"]
    for port, (name, (x, y)) in enumerate(POSITIONS.items()):
        node = api(args.gns3, prefix + "nodes", {
            "name": name, "node_type": "docker", "compute_id": "local", "x": x, "y": y,
            "console_type": "telnet", "symbol": "goose-plc.svg",
            "properties": {"image": image, "adapters": 1, "start_command": "/bin/bash"},
        })["node_id"]
        api(args.gns3, prefix + "links", {"nodes": [
            {"node_id": node, "adapter_number": 0, "port_number": 0},
            {"node_id": switch, "adapter_number": 0, "port_number": port},
        ]})
    return project, bridge, switch, taps


def bind_topology(args):
    project = str(args.project)
    nodes = api(args.gns3, f"projects/{project}/nodes")
    switches = [n for n in nodes if n["node_type"] == "cloud" and
                (n["node_id"] == str(args.ovs_node) if args.ovs_node else n["name"] == "OVS")]
    if len(switches) != 1:
        raise ValueError("Select a single Cloud representing OVS with --ovs-node UUID.")
    switch = switches[0]
    taps = [p["interface"] for p in switch["properties"]["ports_mapping"] if p["type"] == "tap"]
    bridge = args.bridge or "br-goose-smoke"
    members = run("ovs-vsctl", "list-ports", bridge, capture=True).splitlines()
    if not taps or not set(taps) <= set(members):
        raise ValueError(f"Configure the TAP ports of Cloud on Linux bridge {bridge} first.")
    dynamic = managed_taps(project, bridge)
    return project, bridge, switch["node_id"], [tap for tap in taps if tap not in dynamic]


def install_web_extension(web, args):
    scripts = INSTALL / "scripts"
    result = run(args.gns3_python, scripts / "install_gns3_web_ingress.py", "--origin", args.origin,
                 "--port", str(args.port), capture=True)
    print(result, flush=True)
    run(sys.executable, scripts / "install_gns3_web_assets.py", "--web-root", web, "--root", INSTALL)


def web_environment(args):
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", args.user):
        raise ValueError("Invalid service account name.")
    home = Path(pwd.getpwnam(args.user).pw_dir)
    if args.gns3_python is None:
        args.gns3_python = home / ".venv/gns3server-venv/bin/python"
    args.gns3_python = args.gns3_python.absolute()
    packages = Path(run("runuser", "-u", args.user, "--", args.gns3_python, "-I", "-B", "-c",
                        "from importlib.metadata import version; import pathlib, gns3server.web; "
                        "assert version('gns3-server') == '2.2.61', 'GOOSE Web requires GNS3 2.2.61'; "
                        "print(pathlib.Path(gns3server.web.__file__).resolve().parent)", capture=True))
    web = args.web_root or packages.parent / "static/web-ui"
    if (web / "index.html").read_text(encoding="utf-8").count("</body>") != 1:
        raise ValueError("Unexpected GNS3 Web index.html")
    return home, web.resolve(), packages


def panel_command(args, python):
    return [python, INSTALL / "tools/lab_panel.py", "--root", INSTALL, "--state", STATE, "--gns3", args.gns3,
            "--origin", args.origin, "--listen", args.listen, "--port", args.port]


def install_panel_unit(args, python):
    unit = "gns3-lab-panel.service"
    if not (UNITS / unit).exists():
        override(unit, panel_command(args, python), args.user)
        shutil.copyfile(INSTALL / "scripts" / unit, UNITS / unit)
    return unit


def web_catalog_status(args):
    request = Request(args.gns3 + "/goose-lab/panel/projects", headers={"Host": urlsplit(args.origin).netloc})
    try:
        with urlopen(request, timeout=3) as response:
            return "ready" if isinstance(json.load(response).get("projects"), list) else "unavailable"
    except HTTPError as error:
        return "missing" if error.code == 404 else "unavailable"
    except (OSError, ValueError, AttributeError):
        return "unavailable"


def web_application(args, web, package):
    from install_gns3_web_assets import STAND_COMPONENTS, install as install_assets
    from install_gns3_web_ingress import atomic_write, installation_files

    if str(args.listen) != "127.0.0.1":
        raise ValueError("GNS3 Web forwards the API to --listen 127.0.0.1.")
    unit = "gns3-lab-panel.service"
    marker = INSTALL / "web-app-installation.json"
    if INSTALL.is_symlink() or marker.is_symlink():
        raise ValueError(f"Unexpected installation location: {INSTALL}")
    settings = {"format": 1, "origin": args.origin, "gns3": args.gns3, "user": args.user,
                "port": args.port, "python": str(args.gns3_python), "web": str(web)}
    if marker.is_file():
        if json.loads(marker.read_text(encoding="utf-8")) != settings:
            raise ValueError("The installed GNS3 Web service uses different settings. Use its original arguments.")
        system_unit = UNITS / unit
        overrides = UNITS / (unit + ".d")
        if system_unit.exists():
            override_path = overrides / "deployment.conf"
            if (system_unit.is_symlink() or system_unit.read_bytes() != (SOURCE / "scripts" / unit).read_bytes()
                    or not override_path.is_file() or override_path.is_symlink()
                    or override_path.read_text(encoding="utf-8") != override_settings(panel_command(args, args.gns3_python), args.user)
                    or set(overrides.glob("*.conf")) != {override_path}):
                raise ValueError("The GNS3 panel systemd definition differs from its web-only installation.")
    else:
        previous = subprocess.run(["systemctl", "show", unit, "--property=LoadState", "--value"],
                                  capture_output=True, text=True)
        if (previous.returncode not in (0, 4) or previous.stdout.strip() != "not-found"
                or (UNITS / (unit + ".d")).exists() or (INSTALL.is_dir() and any(INSTALL.iterdir()))):
            raise ValueError("An existing lab installation owns the panel. Use its project deployment or migration procedure.")
    if (any((INSTALL / "configs/projects.d").glob("*.json"))
            or (INSTALL / "configs/web-provisioning.json").exists()):
        raise ValueError("This installation now manages OVS projects. Use its project deployment procedure.")

    files = installation_files(package, SOURCE / "tools/gns3_web_ingress.py", args.origin, args.port)
    pending = any(not path.is_file() or path.read_bytes() != data for path, data, _mode in files[1:])
    projects = api(args.gns3, "projects")
    if (pending or web_catalog_status(args) == "missing") and any(row["status"] != "closed" for row in projects):
        raise ValueError("Close the open GNS3 projects before activating new Web routes. GNS3 was not restarted.")

    manifest = json.loads((SOURCE / "RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
    assets = ("assets/panel/", "assets/prp-panel/", "assets/hsr-panel/", "assets/series-review/")
    paths = [row for row in manifest["files"] if row["path"].startswith((*assets, "schemas/", "configs/switches/"))
             or row["path"] in ("assets/offline-review.css", "deps/libiec61850.commit", "scripts/" + unit)
             or Path(row["path"]).parent == Path("tools") and row["path"].endswith(".py")]
    required = {"assets/panel/application.js", "assets/panel/application.css", "tools/lab_catalog.py",
                "tools/gns3_redundancy_web.py", "tools/lab_panel.py", "tools/stand_console.py", "scripts/" + unit}
    required.update(f"assets/panel/{part}{suffix}" for suffix, parts in STAND_COMPONENTS.items() for part in parts)
    missing = required.difference(row["path"] for row in paths)
    if missing:
        raise ValueError(f"Web release manifest is incomplete: {', '.join(sorted(missing))}")
    for row in paths:
        target = INSTALL / row["path"]
        if (marker.exists() and target.is_file() and not row["path"].startswith("assets/")
                and hashlib.sha256(target.read_bytes()).hexdigest() != row["sha256"]):
            raise ValueError(f"Different installed backend file {target}. Upgrade the service during maintenance.")
    run("runuser", "-u", args.user, "--", args.gns3_python, "-I", "-B", "-c", "from jsonschema import Draft202012Validator")
    if args.check:
        print("DEPLOY_PREFLIGHT_OK web-app")
        return

    install_tap_mac_rule()
    INSTALL.mkdir(parents=True, exist_ok=True)
    write_profile(marker, settings)
    for row in paths:
        target = INSTALL / row["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, (SOURCE / row["path"]).read_bytes())
    run("runuser", "-u", args.user, "--", args.gns3_python, "-I", "-B", "-c",
        "import sys; sys.path.insert(0,sys.argv[1]); import lab_panel", str(INSTALL / "tools"))
    for path, data, mode in files:
        atomic_write(path, data, mode)
    install_assets(web, INSTALL)
    install_panel_unit(args, args.gns3_python)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", unit)
    if pending or web_catalog_status(args) == "missing":
        if any(row["status"] != "closed" for row in api(args.gns3, "projects")):
            raise ValueError("Web files installed. A project was opened. Activate the routes when projects are closed.")
        run("systemctl", "restart", "gns3.service")
        run("systemctl", "start", unit)
    for _ in range(20):
        if web_catalog_status(args) == "ready":
            print(f"GNS3_WEB={args.origin}/static/web-ui/bundled")
            return
        time.sleep(0.5)
    raise ValueError("The public GOOSE Lab project catalogue did not respond. Check the GNS3 and panel services.")


def override_settings(command, user, dependencies=""):
    return dependencies + "[Service]\nExecStart=\nExecStart=" + shlex.join(map(str, command)) + f"\nUser={user}\n"


def override(unit, command, user, dependencies=""):
    folder = UNITS / (unit + ".d")
    folder.mkdir(exist_ok=True)
    (folder / "deployment.conf").write_text(override_settings(command, user, dependencies), encoding="utf-8")


def install_project_runtime(project, config, image, user, gns3):
    service = f"gns3-goose-autostart-{project}.service"
    network_unit = f"gns3-goose-network-{project}.service"
    binary = INSTALL / "runtime" / f"goose-device-{project}"
    binary.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        staged = Path(temporary) / "goose-device"
        container = run("docker", "create", "--network", "none", image, capture=True)
        try:
            run("docker", "cp", f"{container}:/usr/local/bin/goose-device", staged)
            if not staged.is_file() or not staged.stat().st_size:
                raise ValueError(f"Runtime executable missing from {image}")
            run("install", "-m", "0755", staged, binary)
        finally:
            run("docker", "rm", container)
    (UNITS / service).write_text(
        "[Unit]\nDescription=GOOSE runtime for project " + project + "\n"
        f"After=gns3.service docker.service {network_unit}\n"
        f"Requires=gns3.service docker.service {network_unit}\n\n"
        "[Service]\nType=simple\nStateDirectory=gns3-lab-panel\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\nRestart=on-failure\nRestartSec=3\n\n"
        "[Install]\nWantedBy=multi-user.target\n", encoding="utf-8")
    override(service, [sys.executable, INSTALL / "tools/gns3_autostart.py", "--config", config,
                       "--binary", binary, "--image", image, "--state", STATE, "--gns3", gns3], user)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", service)
    run("systemctl", "restart", service)
    run("systemctl", "is-active", service)
    return binary


def write_profile(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o644)
    temporary.replace(path)


def check_legacy_binding(project):
    if not (UNITS / "gns3-goose-autostart.service").exists():
        return
    if (INSTALL / "configs" / "projects.d" / f"{project}.json").exists():
        return
    for path in (INSTALL / "configs").glob("*autostart.json"):
        if json.loads(path.read_text(encoding="utf-8")).get("project_id") == project:
            raise ValueError(
                f"Project {project} already uses a legacy autostart. Keep its existing binding "
                "or migrate that service before installing another one for the same project."
            )


def register_project(args, image, project, bridge, switch, taps):
    nodes = api(args.gns3, f"projects/{project}/nodes")
    config = INSTALL / "configs" / f"runtime-{project}.json"
    write_profile(config, {"project_id": project, "nodes": {
        n["node_id"]: {"device": n["name"], "profile": "base"} for n in nodes
        if n["name"] in POSITIONS and n["node_type"] == "docker"
    }})
    install_network_service(project, bridge, taps, args.user)
    binary = install_project_runtime(project, config, image, args.user, args.gns3)
    write_profile(INSTALL / "configs" / "projects.d" / f"{project}.json", {
        "ovs_node": switch, "bridge": bridge, "image": image,
        "autostart_config": str(config), "runtime_binary": str(binary),
    })
    return config, binary


def enable_web_project(project):
    from fcntl import LOCK_EX, flock
    config_dir = INSTALL / "configs"
    settings = argparse.Namespace(**json.loads((config_dir / "web-provisioning.json").read_text(encoding="utf-8")))
    profile = config_dir / "projects.d" / f"{project}.json"
    switch = str(uuid5(UUID(project), "goose-lab-ovs"))
    suffix = UUID(project).hex[:10]
    bridge = f"br-g{suffix}"
    taps = [f"tap-{suffix}{index}" for index in range(3)]
    with (config_dir / ".web-provisioning.lock").open("a") as lock:
        flock(lock, LOCK_EX)
        if profile.exists():
            return
        nodes = api(settings.gns3, f"projects/{project}/nodes")
        if nodes and not (len(nodes) == 1 and nodes[0]["node_id"] == switch
                          and nodes[0]["node_type"] == "cloud"):
            raise ValueError("Подключение из Web поддерживается для пустой схемы.")
        for other in profile.parent.glob("*.json"):
            if json.loads(other.read_text(encoding="utf-8")).get("bridge") == bridge:
                raise ValueError("Мост OVS уже занят другим проектом.")
        run("docker", "image", "inspect", "--format", "{{.Id}}", settings.image, capture=True)
        network(bridge, taps, settings.user)
        if not nodes:
            created = api(settings.gns3, f"projects/{project}/nodes", {
                "node_id": switch, "name": "OVS", "node_type": "cloud", "compute_id": "local",
                "x": 0, "y": 0, "symbol": ":/symbols/classic/ethernet_switch.svg",
                "properties": {"ports_mapping": [
                    {"name": tap, "interface": tap, "type": "tap", "port_number": index}
                    for index, tap in enumerate(taps)
                ]},
            })
            if created["node_id"] != switch:
                raise ValueError("GNS3 did not preserve the assigned OVS node UUID.")
        register_project(settings, settings.image, project, bridge, switch, taps)


def install_web_provisioning(user, gns3, image):
    helper = INSTALL / "scripts" / "deploy_lab.py"
    for path in (helper, helper.parent, INSTALL, INSTALL / "configs"):
        stat = path.lstat()
        if path.is_symlink() or stat.st_uid != 0 or stat.st_mode & 0o022:
            raise ValueError(f"Web provisioning requires a root-owned, protected path: {path}")
    write_profile(INSTALL / "configs" / "web-provisioning.json", {"user": user, "gns3": gns3, "image": image})
    rule = f"{user} ALL=(root) NOPASSWD: /usr/bin/python3 -I -B {helper} --web-activate\n"
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "gns3-goose-web"
        path.write_text(rule, encoding="ascii")
        run("visudo", "-cf", path)
        run("install", "-m", "0440", path, "/etc/sudoers.d/gns3-goose-web")


def install_services(args, web, image, project, bridge, switch, taps, *, background=False):
    check_legacy_binding(project)
    if background:
        from install_background_binary import install
        print(json.dumps(install(SOURCE, INSTALL)))
    for row in json.loads((SOURCE / "RELEASE_MANIFEST.json").read_text())["files"]:
        source, target = SOURCE / row["path"], INSTALL / row["path"]
        if source.resolve() != target.resolve():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    shutil.copyfile(SOURCE / "RELEASE_MANIFEST.json", INSTALL / "RELEASE_MANIFEST.json")
    python = INSTALL / "venv/bin/python"
    if not python.exists():
        run(sys.executable, "-m", "venv", INSTALL / "venv")
    run(python, "-m", "pip", "install", "-r", INSTALL / "requirements.txt")
    register_project(args, image, project, bridge, switch, taps)
    install_web_provisioning(args.user, args.gns3, image)
    panel_unit = install_panel_unit(args, python)
    install_web_extension(web, args)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", panel_unit)
    run("systemctl", "restart", panel_unit)
    run("systemctl", "is-active", panel_unit)


def root_url(value):
    url = urlsplit(value)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username or
            url.path or url.query or url.fragment or not re.fullmatch(r"[a-zA-Z0-9.:\[\]-]+", url.netloc)):
        raise argparse.ArgumentTypeError("Use an HTTP(S) origin without credentials or path.")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--create", metavar="NAME", help="create a new isolated three-device topology")
    target.add_argument("--project", type=UUID, help="bind an existing OVS topology")
    target.add_argument("--web-app", action="store_true", help="install the GNS3 Web application without an OVS project")
    target.add_argument("--network", nargs="+", help=argparse.SUPPRESS)
    target.add_argument("--web-activate", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--network-project", type=UUID, help=argparse.SUPPRESS)
    parser.add_argument("--ovs-node", type=UUID)
    parser.add_argument("--bridge")
    parser.add_argument("--gns3", type=root_url, default="http://127.0.0.1:80")
    parser.add_argument("--origin", type=root_url, default="http://127.0.0.1:3081")
    parser.add_argument("--panel-url", type=root_url, default="http://127.0.0.1:3082")
    parser.add_argument("--listen", type=ipaddress.IPv4Address, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8089)
    parser.add_argument("--user", default="gns3", help="existing service account")
    parser.add_argument("--web-root", type=Path, help="directory containing GNS3 Web index.html")
    parser.add_argument("--gns3-python", type=Path, help="Python interpreter of the GNS3 server")
    parser.add_argument("--symbols-dir", type=Path, help="GNS3 custom symbols directory")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--check", action="store_true", help="check prerequisites without changing the VM")
    args = parser.parse_args()

    try:
        if os.geteuid() != 0:
            raise ValueError("Run with sudo on the GNS3 Linux VM.")
        if args.web_activate:
            if SOURCE != INSTALL:
                raise ValueError("Web activation must run from the installed, root-owned copy.")
            project = str(UUID(sys.stdin.readline(80).strip()))
            enable_web_project(project)
            return
        if args.network:
            bridge, *taps = args.network
            if args.network_project:
                taps.extend(tap for tap, entry in managed_taps(args.network_project, bridge).items()
                            if not entry.get("deleting"))
                sys.path.insert(0, str(SOURCE / "tools"))
                from nps_cascade_transit import ENDS, PROJECT
                if args.network_project == PROJECT:
                    result = run("runuser", "-u", args.user, "--", sys.executable,
                                 SOURCE / "tools/nps_cascade_transit.py", "restore-direct",
                                 "--project", PROJECT, capture=True)
                    if json.loads(result)["mode"] == "direct_veth":
                        retired = {old for old, _, _ in ENDS}
                        taps = [tap for tap in taps if tap not in retired]
            network(bridge, taps, args.user)
            if args.network_project and taps:
                run("runuser", "-u", args.user, "--", sys.executable, SOURCE / "tools/ovs_tc.py", "restore",
                    "--bridge", bridge, "--managed-taps", *taps)
            return
        if args.bridge and not re.fullmatch(r"[a-zA-Z0-9_-]{1,15}", args.bridge):
            raise ValueError("Invalid Linux bridge name.")
        if not 1 <= args.port <= 65535:
            raise ValueError("Invalid panel port.")
        if SOURCE == INSTALL:
            raise ValueError("Run from a fresh checkout separate from /opt/gns3-lab-panel.")
        if not shutil.which("udevadm"):
            raise ValueError("Required command unavailable: udevadm")
        run(sys.executable, "-B", SOURCE / "tools/verify_release.py")
        if args.web_app:
            if args.bridge or args.ovs_node or args.skip_build or args.symbols_dir or args.network_project:
                raise ValueError("Project, device and network options are not used with --web-app.")
            run("systemctl", "is-active", "gns3.service")
            _, web, package = web_environment(args)
            web_application(args, web, package)
            return
        for command in ("docker", "ip", "tc", "ethtool", "ovs-vsctl", "dumpcap", "tshark", "systemctl", "runuser", "sudo"):
            if not shutil.which(command):
                raise ValueError(f"Required command unavailable: {command}")
        if not find_library("pcap"):
            raise ValueError("Linux libpcap is required for continuous GOOSE metrics.")
        run("systemctl", "is-active", "gns3.service", "docker.service", "openvswitch-switch.service")
        run("runuser", "-u", args.user, "--", "docker", "version", "--format", "{{.Server.Version}}")
        run("runuser", "-u", args.user, "--", "sudo", "-n", "ovs-vsctl", "list-br")
        run("runuser", "-u", args.user, "--", "sudo", "-n", "dumpcap", "-D", capture=True)
        api(args.gns3, "version")
        home, web, _ = web_environment(args)
        background = False
        if args.project:
            topology = bind_topology(args)
            sys.path.insert(0, str(SOURCE / "tools"))
            from background_node import PORTS, verified_binary
            background = str(args.project) in PORTS
            if background:
                verified_binary(SOURCE)
        if args.check:
            print("DEPLOY_PREFLIGHT_OK")
            return

        install_tap_mac_rule()
        image = "goose-device:" + (SOURCE / "VERSION").read_text().strip()
        if not args.skip_build:
            run("docker", "build", "-t", image, SOURCE)
        print("GOOSE_IMAGE_ID=" + run("docker", "image", "inspect", "--format", "{{.Id}}", image, capture=True))
        symbols = args.symbols_dir or home / "GNS3/symbols"
        if not symbols.is_dir():
            run("runuser", "-u", args.user, "--", "mkdir", "-p", symbols)
        run("install", "-m", "0644", "-o", args.user, SOURCE / "assets/symbols/goose-plc.svg",
            symbols / "goose-plc.svg")
        if args.create:
            topology = create_topology(args, image)
        install_services(args, web, image, *topology, background=background)
        project = topology[0]
        print(f"GNS3_WEB={args.origin}/static/web-ui/server/1/project/{project}")
        print(f"GOOSE_METRICS={args.origin}/goose-lab/panel/{project}/metrics")
        print("Open the project and start the GNS3 nodes to begin the exchange.")
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError, URLError) as error:
        parser.exit(1, f"DEPLOY_ERROR: {error}\n")


if __name__ == "__main__":
    main()
