"""Install the configured GNS3 Web workers from a verified root-owned source tree on GOOSE Dev."""

import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import tempfile
from uuid import UUID


ROOT = Path("/opt/gns3-goose-redundancy")
CONFIG = Path("/opt/gns3-lab-panel/configs/redundancy-web.json")
PROJECTS = Path("/opt/gns3/projects")
UNIT = "gns3-goose-redundancy@.service"
PRP_NETWORK = "gns3-goose-prp-network.service"
UNITS = Path("/etc/systemd/system")
DEV = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")
PORTS = {"prp": 8091, "hsr": 8092}


def trusted(path, *, directory=False):
    """Source and installed code must be immutable to the worker user."""
    for parent in path.parents:
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise ValueError(f"Untrusted parent directory: {parent}")
    info = path.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"Expected a root-owned, non-writable {'directory' if directory else 'file'}: {path}")


def configured():
    trusted(CONFIG)
    profiles = json.loads(CONFIG.read_text(encoding="utf-8"))
    if not isinstance(profiles, dict) or set(profiles) - PORTS.keys() or not profiles:
        raise ValueError("Configure prp and/or hsr in redundancy-web.json first.")
    for kind, identifier in profiles.items():
        if str(UUID(identifier)) != identifier:
            raise ValueError(f"Invalid {kind} project UUID")
        path = PROJECTS / identifier / f"goose-{kind}-deployment.json"
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"Unexpected {kind} deployment path")
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if receipt.get("project_id") != identifier or receipt.get("name") != f"goose-{kind}-dev":
            raise ValueError(f"{kind} receipt does not identify the configured project")
        service = f"gns3-goose-redundancy@{kind}.service"
        if subprocess.run(["systemctl", "is-active", "--quiet", service]).returncode:
            with socket.socket() as sock:
                sock.settimeout(1)
                if sock.connect_ex(("127.0.0.1", PORTS[kind])) == 0:
                    raise ValueError(f"Port {PORTS[kind]} is in use outside {service}. Finish the existing session first.")
    return profiles


def install(source):
    trusted(source, directory=True)
    patterns = ("tools/*.py", "tools/hsr/*.py", "configs/*.json", "configs/scenarios/*",
                "configs/topologies/*.json", "configs/switches/*.json", "configs/switches/presets/*.json",
                "schemas/*.json", "deps/*", "assets/prp-panel/*", "assets/hsr-panel/*")
    paths = [file for pattern in patterns for file in sorted(source.glob(pattern))]
    paths.extend((source / "VERSION", source / "scripts" / UNIT, source / "scripts" / PRP_NETWORK))
    for required in ("tools/goose_prp_panel.py", "tools/restore_prp_network.py",
                     "tools/serve_redundancy_profile.py", "tools/hsr/goose-hsr-panel.py",
                     "tools/hsr/run-goose-hsr-gns3.py", "tools/hsr/deploy-goose-hsr-gns3.py",
                     "assets/prp-panel/index.html", "assets/prp-panel/app.js", "assets/prp-panel/app.css",
                     "assets/hsr-panel/index.html", "assets/hsr-panel/app.js", "deps/libiec61850.commit",
                     "configs/switches/cisco-ie-4010-4s24p.json", "configs/project-demo-3uso.json",
                     "configs/topologies/prp-1kc-3uso.json", "schemas/project.schema.json", "schemas/device.schema.json"):
        if source / required not in paths:
            raise ValueError(f"Required source file is missing: {required}")
    hashes = {}
    for file in paths:
        trusted(file)
        hashes[str(file.relative_to(source))] = sha256(file.read_bytes()).hexdigest()
    revision = sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()

    releases = ROOT / "releases"
    releases.mkdir(exist_ok=True, mode=0o755)
    trusted(releases, directory=True)
    target = releases / revision
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=releases) as directory:
            stage = Path(directory) / "release"
            stage.mkdir(mode=0o755)
            for name in hashes:
                dest = stage / name
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                shutil.copyfile(source / name, dest)
                dest.chmod(0o644)
            stage.rename(target)
    trusted(target, directory=True)
    for name, digest in hashes.items():
        file = target / name
        trusted(file)
        if sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Installed file differs from source: {name}")

    # Check runtime imports with the service interpreter and user before switching releases.
    probe = (
        "import runpy,sys; from pathlib import Path; tools=Path(sys.argv[1]); sys.path.insert(0,str(tools)); "
        "import goose_prp_panel, restore_prp_network; hsr=runpy.run_path(str(tools/'hsr/goose-hsr-panel.py')); "
        "hsr['load_runner']().load_deployer()"
    )
    subprocess.run(["runuser", "-u", "gns3", "--", "/usr/bin/python3", "-I", "-B", "-c", probe,
                    str(target / "tools")], check=True)
    current = ROOT / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError(f"Unexpected existing path: {current}")
    with tempfile.TemporaryDirectory(dir=ROOT) as directory:
        link = Path(directory) / "current"
        link.symlink_to(target)
        os.replace(link, current)
    trusted(UNITS, directory=True)
    for unit in (UNIT, PRP_NETWORK):
        with tempfile.NamedTemporaryFile(dir=UNITS, delete=False) as pending:
            pending.write((target / "scripts" / unit).read_bytes())
            pending.flush()
            os.fchmod(pending.fileno(), 0o644)
        os.replace(pending.name, UNITS / unit)
    return revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).absolute().parents[1])
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ValueError("Run as root on GNS3 VM GOOSE Dev.")
        observed = UUID(Path("/sys/class/dmi/id/product_uuid").read_text().strip())
        if DEV not in (observed, UUID(bytes_le=observed.bytes)):
            raise ValueError("This installer runs only on GNS3 VM GOOSE Dev.")
        os.umask(0o022)
        ROOT.mkdir(mode=0o755, exist_ok=True)
        trusted(ROOT, directory=True)
        with (ROOT / ".install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            profiles = configured()
            revision = install(args.source.absolute())
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            if "prp" in profiles:
                # The current project may already have active uBridge file descriptors.
                # Prepare before gns3.service on future boots, without disrupting live runs.
                subprocess.run(["systemctl", "enable", PRP_NETWORK], check=True)
            units = [f"gns3-goose-redundancy@{kind}.service" for kind in sorted(profiles)]
            subprocess.run(["systemctl", "enable", "--now", *units], check=True)
        print(f"Installed {revision}. Configured workers: {', '.join(sorted(profiles))}.")
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"GOOSE Lab worker installation: {error}\n")


if __name__ == "__main__":
    main()
