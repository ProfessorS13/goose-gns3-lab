#!/usr/bin/env python3
"""Install the lab on a dedicated Linux GNS3 2.2 VM."""
import argparse
import hashlib
import html
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID


SOURCE = Path(__file__).resolve().parents[1]
INSTALL = Path("/opt/gns3-lab-panel")
STATE = Path("/var/lib/gns3-lab-panel")
UNITS = Path("/etc/systemd/system")
POSITIONS = {"uso-01": (-380, -150), "uso-02": (-380, 150), "kc-01": (380, 0)}
TAP_NAME = re.compile(r"tap-[A-Za-z0-9_-]{1,11}")


def run(*command, capture=False):
    result = subprocess.run(command, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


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


def network(bridge, taps):
    run("ovs-vsctl", "--may-exist", "add-br", bridge)
    run("ip", "link", "set", bridge, "up")
    for tap in taps:
        if not (Path("/sys/class/net") / tap).exists():
            run("ip", "tuntap", "add", "dev", tap, "mode", "tap")
        ports = run("ovs-vsctl", "list-ports", bridge, capture=True).splitlines()
        if tap not in ports:
            if not Path(f"/sys/class/net/{tap}/tun_flags").is_file():
                raise ValueError(f"{tap} is not a TAP interface")
            run("ovs-vsctl", "--may-exist", "add-port", bridge, tap)
        run("ip", "link", "set", tap, "up")


def ensure_taps(args):
    if not args.ensure_taps:
        raise ValueError("Tap discovery requires a project UUID.")
    deadline = time.monotonic() + 30
    taps = []
    while True:
        nodes = api(args.gns3, f"projects/{args.ensure_taps}/nodes")
        taps = sorted({interface
                       for node in nodes if node["node_type"] == "cloud"
                       for port in node.get("properties", {}).get("ports_mapping", [])
                       for interface in [port.get("interface") or port.get("name")]
                       if interface and TAP_NAME.fullmatch(interface)})
        existing = [tap for tap in taps if (Path("/sys/class/net") / tap).exists()]
        if existing or time.monotonic() >= deadline:
            break
        time.sleep(1)
    if not existing:
        raise ValueError("GNS3 project has no TAP interfaces to bring up.")
    for tap in existing:
        run("ip", "link", "set", tap, "up")
    print("TAPS_UP=" + ",".join(existing), flush=True)


def gateway_network(bridge):
    run("ip", "link", "set", bridge, "up")

    def present():
        rows = json.loads(run("ip", "-j", "-4", "addr", "show", "dev", bridge, capture=True))
        return any(address.get("local") == "10.97.0.1"
                   for row in rows for address in row.get("addr_info", []))

    if not present():
        run("ip", "addr", "replace", "10.97.0.1/24", "dev", bridge)
    if not present():
        raise ValueError(f"Не удалось назначить 10.97.0.1/24 на {bridge}")


def create_topology(args, image):
    if any(p["name"] == args.create for p in api(args.gns3, "projects")):
        raise ValueError("Project name already exists. Use --project UUID to bind an existing project.")
    suffix = hashlib.sha256(args.create.encode()).hexdigest()[:8]
    bridge = args.bridge or f"br-g{suffix}"
    taps = [f"tap-{suffix}{index}" for index in range(len(POSITIONS))]
    if any((Path("/sys/class/net") / item).exists() for item in (bridge, *taps)):
        raise ValueError("Bootstrap interfaces already exist. Choose another project name.")
    network(bridge, taps)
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
    return project, bridge, switch["node_id"], []


def web_assets(web, panel_url):
    index = web / "index.html"
    content = index.read_text(encoding="utf-8")
    backup = INSTALL / "original-index.html"
    if not backup.exists():
        shutil.copyfile(index, backup)
    for file in ("panel.js", "panel.css"):
        shutil.copyfile(INSTALL / "assets/panel" / file, web / ("gns3-lab-" + file))
    version = hashlib.sha256((INSTALL / "assets/panel/panel.js").read_bytes()).hexdigest()[:10]
    content = re.sub(r'<link[^>]*href="/static/web-ui/gns3-lab-panel\.css[^"]*"[^>]*>', "", content)
    content = re.sub(r'<script[^>]*src="/static/web-ui/gns3-lab-panel\.js[^"]*"[^>]*></script>', "", content)
    asset_tags = (
        f'<link rel="stylesheet" href="/static/web-ui/gns3-lab-panel.css?v={version}">'
        f'<script defer src="/static/web-ui/gns3-lab-panel.js?v={version}" '
        f'data-panel-api="{html.escape(panel_url, quote=True)}"></script>'
    )
    index.write_text(content.replace("</body>", asset_tags + "</body>"), encoding="utf-8")


def override(unit, command, user, dependencies=""):
    folder = UNITS / (unit + ".d")
    folder.mkdir(exist_ok=True)
    (folder / "deployment.conf").write_text(
        dependencies + "[Service]\nExecStart=\nExecStart=" + shlex.join(map(str, command)) +
        f"\nUser={user}\n", encoding="utf-8")


def install_services(args, web, image, project, bridge, switch, taps):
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
    gateway_python = Path("/opt/goose-gateway-venv/bin/python")
    if not gateway_python.exists():
        run(sys.executable, "-m", "venv", gateway_python.parent)
    run(gateway_python, "-m", "pip", "install", "asyncua>=1.1.5", "scapy>=2.5.0")
    nodes = api(args.gns3, f"projects/{project}/nodes")
    config = INSTALL / "configs/deployment-autostart.json"
    config.write_text(json.dumps({"project_id": project, "nodes": {
        n["node_id"]: {"device": n["name"], "profile": "base"} for n in nodes
        if n["name"] in POSITIONS and n["node_type"] == "docker"
    }}, indent=2) + "\n", encoding="utf-8")
    panel_unit = "gns3-lab-panel.service"
    runtime_unit = "gns3-goose-autostart.service"
    if taps:
        service = "gns3-goose-network.service"
        command = shlex.join(map(str, [sys.executable, INSTALL / "scripts/deploy_lab.py", "--network", bridge, *taps]))
        (UNITS / service).write_text(
            "[Unit]\nDescription=Prepare isolated OVS and TAP for GOOSE\n"
            "Requires=openvswitch-switch.service\nAfter=openvswitch-switch.service\nBefore=gns3.service\n"
            f"\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart={command}\n"
            "\n[Install]\nWantedBy=gns3.service\n", encoding="utf-8")
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", "--now", service)
    gateway_unit = "gns3-opcua-network.service"
    gateway_command = shlex.join(map(str, [sys.executable, INSTALL / "scripts/deploy_lab.py",
                                           "--gateway-network", "--bridge", "br-opcua97d5"]))
    (UNITS / gateway_unit).write_text(
        "[Unit]\nDescription=Configure OPC UA address on goose-04 isolated bridge\n"
        "Requires=openvswitch-switch.service\nAfter=openvswitch-switch.service gns3.service\n"
        f"\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart={gateway_command}\n"
        "\n[Install]\nWantedBy=gns3.service\n", encoding="utf-8")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", gateway_unit)
    taps_unit = "gns3-goose-taps.service"
    taps_command = shlex.join(map(str, [python, INSTALL / "scripts/deploy_lab.py",
                                        "--ensure-taps", project, "--gns3", args.gns3]))
    (UNITS / taps_unit).write_text(
        "[Unit]\nDescription=Bring up all GNS3 Cloud TAP interfaces\n"
        "Requires=gns3.service openvswitch-switch.service\nAfter=gns3.service openvswitch-switch.service\n"
        f"\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart={taps_command}\n"
        "\n[Install]\nWantedBy=multi-user.target\n", encoding="utf-8")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", taps_unit)
    override(panel_unit, [python, INSTALL / "tools/lab_panel.py", "--root", INSTALL, "--state", STATE,
                          "--autostart-config", config,
                          "--project", project, "--ovs-node", switch, "--bridge", bridge, "--gns3", args.gns3,
                          "--origin", args.origin, "--listen", args.listen, "--port", args.port], args.user)
    override(runtime_unit, [python, INSTALL / "tools/gns3_autostart.py", "--config", config,
                            "--binary", INSTALL / "runtime/goose-device-live.2",
                            "--state", STATE, "--gns3", args.gns3], args.user)
    web_assets(web, args.panel_url)
    shutil.copyfile(INSTALL / "scripts" / panel_unit, UNITS / panel_unit)
    run("sh", INSTALL / "scripts/install-goose-autostart.sh", image)
    run("systemctl", "enable", panel_unit)
    run("systemctl", "restart", panel_unit)
    run("systemctl", "is-active", panel_unit, runtime_unit)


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
    target.add_argument("--network", nargs="+", help=argparse.SUPPRESS)
    target.add_argument("--gateway-network", action="store_true", help=argparse.SUPPRESS)
    target.add_argument("--ensure-taps", metavar="PROJECT", type=UUID, help=argparse.SUPPRESS)
    parser.add_argument("--ovs-node", type=UUID)
    parser.add_argument("--bridge")
    parser.add_argument("--gns3", type=root_url, default="http://127.0.0.1:80")
    parser.add_argument("--origin", type=root_url, default="http://127.0.0.1:3081")
    parser.add_argument("--panel-url", type=root_url, default="http://127.0.0.1:3082")
    parser.add_argument("--listen", type=ipaddress.IPv4Address, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8089)
    parser.add_argument("--user", default="gns3", help="existing service account")
    parser.add_argument("--web-root", type=Path, help="directory containing GNS3 Web index.html")
    parser.add_argument("--symbols-dir", type=Path, help="GNS3 custom symbols directory")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--check", action="store_true", help="check prerequisites without changing the VM")
    args = parser.parse_args()

    try:
        if os.geteuid() != 0:
            raise ValueError("Run with sudo on the GNS3 Linux VM.")
        if args.ensure_taps:
            ensure_taps(args)
            return
        if args.gateway_network:
            if not args.bridge or not re.fullmatch(r"[a-zA-Z0-9_-]{1,15}", args.bridge):
                raise ValueError("Gateway network mode requires a valid --bridge.")
            gateway_network(args.bridge)
            print("GATEWAY_NETWORK_OK", flush=True)
            return
        if args.network:
            network(args.network[0], args.network[1:])
            return
        if args.bridge and not re.fullmatch(r"[a-zA-Z0-9_-]{1,15}", args.bridge):
            raise ValueError("Invalid Linux bridge name.")
        if not 1 <= args.port <= 65535:
            raise ValueError("Invalid panel port.")
        if SOURCE == INSTALL:
            raise ValueError("Run from a fresh checkout separate from /opt/gns3-lab-panel.")
        run(sys.executable, SOURCE / "tools/verify_release.py")
        for command in ("docker", "ip", "ovs-vsctl", "dumpcap", "systemctl", "runuser", "sudo"):
            if not shutil.which(command):
                raise ValueError(f"Required command unavailable: {command}")
        run("systemctl", "is-active", "gns3.service", "docker.service", "openvswitch-switch.service")
        run("runuser", "-u", args.user, "--", "docker", "version", "--format", "{{.Server.Version}}")
        run("runuser", "-u", args.user, "--", "sudo", "-n", "ovs-vsctl", "list-br")
        run("runuser", "-u", args.user, "--", "sudo", "-n", "dumpcap", "-D", capture=True)
        api(args.gns3, "version")
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", args.user):
            raise ValueError("Invalid service account name.")
        home = Path(pwd.getpwnam(args.user).pw_dir)
        web = args.web_root
        if web is None:
            matches = sorted(home.glob(".venv/gns3server-venv/lib/python*/site-packages/gns3server/static/web-ui"))
            if len(matches) != 1:
                raise ValueError("Supply --web-root pointing to GNS3 Web index.html.")
            web = matches[0]
        if (web / "index.html").read_text(encoding="utf-8").count("</body>") != 1:
            raise ValueError("Unexpected GNS3 Web index.html")
        if args.project:
            topology = bind_topology(args)
        if args.check:
            print("DEPLOY_PREFLIGHT_OK")
            return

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
        install_services(args, web, image, *topology)
        project = topology[0]
        print(f"GNS3_WEB={args.origin}/static/web-ui/server/1/project/{project}")
        print(f"GOOSE_METRICS={args.panel_url}/panel/{project}/metrics")
        print("Open the project and start the GNS3 nodes to begin the exchange.")
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError, URLError) as error:
        parser.exit(1, f"DEPLOY_ERROR: {error}\n")


if __name__ == "__main__":
    main()
