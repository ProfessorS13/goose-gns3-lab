#!/usr/bin/env python3
"""Install the stock background source from a verified release on the lab VM."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

SOURCE = Path(__file__).resolve().parents[1]
INSTALL = Path("/opt/gns3-lab-panel")
sys.path.insert(0, str(SOURCE / "tools"))
from background_node import verified_binary


def install(source, destination, artifact=None):
    data, expected = verified_binary(source, artifact)
    runtime = destination / "runtime"
    if destination.is_symlink() or runtime.is_symlink():
        raise ValueError(f"Unexpected runtime directory: {runtime}")
    runtime.mkdir(parents=True, exist_ok=True)
    target = runtime / "goose-bg-source"
    directory = os.open(runtime, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Unexpected installation target: {target}")
        old = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
        changed = old != expected or stat.S_IMODE(target.stat().st_mode) != 0o555
        if changed:
            with tempfile.TemporaryDirectory(dir=runtime, prefix=".bg-install-") as tmp:
                staged, backup = Path(tmp) / "new", Path(tmp) / "previous"
                with staged.open("xb") as file:
                    file.write(data)
                    file.flush()
                    os.fchmod(file.fileno(), 0o555)
                    os.fsync(file.fileno())
                if hashlib.sha256(staged.read_bytes()).hexdigest() != expected:
                    raise ValueError("Staged background source SHA-256 mismatch")
                if old is not None:
                    os.link(target, backup)
                os.replace(staged, target)
                try:
                    actual = hashlib.sha256(target.read_bytes()).hexdigest()
                    if actual != expected:
                        raise ValueError("Installed background source SHA-256 mismatch")
                    os.fsync(directory)
                except BaseException:
                    if old is None:
                        target.unlink()
                    else:
                        os.replace(backup, target)
                    os.fsync(directory)
                    raise
        else:
            actual = old
        return {"path":str(target), "previous_sha256":old, "expected_sha256":expected,
                "installed_sha256":actual, "changed":changed}
    finally:
        os.close(directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, help="Prebuilt ELF (default: runtime/goose-bg-source in the release)")
    args = parser.parse_args()
    try:
        print(json.dumps(install(SOURCE, INSTALL, args.artifact), indent=2))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"BACKGROUND_INSTALL_ERROR: {error}\n")
