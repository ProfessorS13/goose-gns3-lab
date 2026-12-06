"""Manage the UDP receive-buffer default on the audited GNS3 guest only."""
import argparse
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile


GUEST = "f8726c57-99fc-2f42-a55f-fa07ea5569bf"
ORIGINAL = 212992
REQUESTED = 2097152
SYSDIR = Path("/proc/sys/net/core")
PROFILE = Path("/etc/sysctl.d/90-goose-lab-udp-receive.conf")
CONTENT = (
    "# GOOSE Lab audit VM: GNS3 uBridge inherits SO_RCVBUF on socket creation.\n"
    f"net.core.rmem_default = {REQUESTED}\n"
).encode("ascii")


def managed_file():
    try:
        info = PROFILE.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or PROFILE.read_bytes() != CONTENT:
        raise ValueError(f"Unexpected existing profile: {PROFILE}")
    return True


def snapshot():
    return {"guest": Path("/sys/class/dmi/id/product_uuid").read_text().strip().lower(),
            "profile": str(PROFILE), "installed": managed_file(),
            "sysctl": {key: int((SYSDIR / key).read_text())
                       for key in ("rmem_default", "rmem_max", "wmem_default", "wmem_max")}}


def install_file():
    with NamedTemporaryFile(dir=PROFILE.parent, prefix=".goose-lab-", delete=False) as file:
        temp = Path(file.name)
    try:
        temp.write_bytes(CONTENT)
        temp.chmod(0o644)
        os.link(temp, PROFILE)  # Only install at a previously absent path.
    finally:
        temp.unlink()


def set_live(value):
    setting = SYSDIR / "rmem_default"
    setting.write_text(str(value) + "\n")
    if int(setting.read_text()) != value:
        raise RuntimeError("Kernel receive-buffer default readback failed")


def manage(action):
    before = snapshot()
    if before["guest"] != GUEST:
        raise ValueError("This profile is scoped to the audited VirtualBox guest")
    if action == "status":
        return before
    if os.geteuid() != 0:
        raise PermissionError("Root is required to manage the audit VM sysctl")
    original = before["sysctl"]["rmem_default"]
    installed = before["installed"]
    if original not in ({ORIGINAL, REQUESTED} if installed else {ORIGINAL}) or before["sysctl"]["rmem_max"] < REQUESTED:
        raise ValueError("Unexpected baseline or configured kernel receive-buffer maximum")
    if action == "apply":
        if not installed:
            install_file()
        try:
            set_live(REQUESTED)
        except BaseException:
            if not installed and managed_file():
                PROFILE.unlink()
            raise
    elif action == "restore":
        if installed:
            set_live(ORIGINAL)
            try:
                PROFILE.unlink()
            except BaseException:
                set_live(original)
                raise
    return {"action": action, "before": before, "after": snapshot()}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("status", "apply", "restore"))
    print(json.dumps(manage(cli.parse_args().action), indent=2))
