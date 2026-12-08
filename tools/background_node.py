"""Identity of the dedicated background-source adapter on the two NPS lab topologies."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import UUID, uuid4, uuid5


STAR = "70513301-9584-4153-8d63-efad9f24c7f8"
CASCADE = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
NAME = "bg-01"
IMAGE = "goose-lab-background:step3"
REFERENCE_IMAGE_ID = "sha256:baf1bbea8fb4e3bca4aa36a9f3f9ba015c99ba198f40098c179bc0b4c217a457"


def installed_image_id(directory=Path("/etc/goose-lab")):
    """Pin the image built for this installation; retain the reference VM's original pin."""
    try:
        parent = directory.lstat()
    except FileNotFoundError:
        return REFERENCE_IMAGE_ID
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022:
        raise ValueError(f"Untrusted image pin directory: {directory}")
    path = directory / "background-image-id"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return REFERENCE_IMAGE_ID
    with os.fdopen(descriptor, "rb") as pin:
        record = os.fstat(pin.fileno())
        if not stat.S_ISREG(record.st_mode) or record.st_uid != 0 or record.st_mode & 0o022:
            raise ValueError(f"Untrusted background image pin: {path}")
        data = pin.read(74)
    if not re.fullmatch(rb"sha256:[0-9a-f]{64}\n?", data):
        raise ValueError(f"Invalid background image pin: {path}")
    return data.decode("ascii").strip()


IMAGE_ID = installed_image_id()
IDLE = "/bin/sleep infinity"
PORTS = {
    STAR: ("OVS", "br-g868d722a", "tap-bg-star"),
    CASCADE: ("OVS-far", "br-s5e9197f58d", "tap-bg-cascade"),
}


def node_id(project):
    return str(uuid5(UUID(project), "goose-lab/background/" + NAME))


def mac_address(project):
    identifier = node_id(project)
    return f"02:42:{identifier[2:4]}:{identifier[4:6]}:{identifier[6:8]}:00"


def verify_node(project, node):
    p = node.get("properties", {})
    if (node.get("node_id") != node_id(project) or node.get("name") != NAME or node.get("node_type") != "docker"
            or node.get("compute_id") != "local" or p.get("image") != IMAGE or p.get("adapters") != 1
            or p.get("mac_address", "").lower() != mac_address(project) or p.get("start_command") != IDLE):
        raise ValueError(f"{NAME}: GNS3 identity, image or interface differs from the lab manifest")
    return node


def running_container(project, node):
    verify_node(project, node)
    if node.get("status") != "started" or not (cid := node["properties"].get("container_id")):
        raise ValueError(f"{NAME}: background container is stopped")
    container, = json.loads(subprocess.check_output(["docker", "inspect", cid], text=True, timeout=15))
    if (container["Id"] != cid or container["Name"] != f"/GNS3.{NAME}.{project}"
            or container["Image"] != IMAGE_ID or not container["State"]["Running"]):
        raise ValueError(f"{NAME}: background container identity changed")
    return cid


def source_qdisc(project, node, action="status"):
    """Manage only eth0 of this project-owned Docker node. restore verifies its original kernel default."""
    cid = running_container(project, node)
    if action not in {"status", "ensure", "restore"}:
        raise ValueError("Unknown source qdisc action")
    command = ["docker", "exec", "-i", cid, "python3", "-I", "-B", "-", action, project,
               node_id(project), cid, mac_address(project)]
    program = Path(__file__).with_name("background_tbf.py").read_bytes()
    return json.loads(subprocess.check_output(command, input=program, timeout=20))


def verified_binary(root: Path, artifact=None) -> tuple[bytes, str]:
    """Read the background ELF and authenticate its bytes against the release receipt."""
    receipt = json.loads((root / "tools" / "goose_bg_build.json").read_bytes())
    path = artifact if artifact is not None else root / "runtime" / "goose-bg-source"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular background binary at {path}")
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    expected = receipt["elf_sha256"]
    if actual != expected:
        raise ValueError(f"Background binary SHA256 differs from release receipt: {actual} (expected {expected})")
    return data, expected


def ensure_binary(project, node):
    """Stage the release ELF and restore the isolated source shaper after container recreation."""
    root = Path(__file__).resolve().parents[1]
    _, expected = verified_binary(root)
    cid = running_container(project, node)

    def run(*cmd):
        return subprocess.check_output(cmd, text=True, timeout=15).strip()

    target = "/usr/local/bin/goose-bg-source"
    test = subprocess.run(["docker", "exec", cid, "test", "-x", target], timeout=15)
    if test.returncode not in (0, 1):
        test.check_returncode()
    if test.returncode or run("docker", "exec", cid, "sha256sum", target).split()[0] != expected:
        path = root / "runtime" / "goose-bg-source"
        temp = target + "." + uuid4().hex
        try:
            run("docker", "cp", str(path), cid + ":" + temp)
            if run("docker", "exec", cid, "sha256sum", temp).split()[0] != expected:
                raise ValueError("Staged background binary SHA256 differs from release receipt")
            run("docker", "exec", cid, "chmod", "0555", temp)
            run("docker", "exec", cid, "mv", "-f", temp, target)
            if run("docker", "exec", cid, "sha256sum", target).split()[0] != expected:
                raise ValueError("Installed background binary SHA256 differs from release receipt")
        finally:
            run("docker", "exec", cid, "rm", "-f", temp)
    source_qdisc(project, node, "ensure")
    return target, expected
