#!/usr/bin/env python3
"""Build and pin the images and executables for the portable cascade."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PROJECT = "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d"
DEVICE_TAG = "goose-device:0.3.2-live.2"
BG_TAG = "goose-lab-background:step3"
BUILD_LABEL = "org.goose-lab.portable.runtime-inputs"
RUNTIME = Path("/opt/gns3-lab-panel/runtime")
PIN_DIR = Path("/etc/goose-lab")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inputs():
    manifest = json.loads((ROOT / "RELEASE_MANIFEST.json").read_bytes())
    manifest = {row["path"]: row["sha256"] for row in manifest["files"]}
    patterns = (
        "docker/Makefile.device",
        "deps/libiec61850.commit",
        "deps/libiec61850-linux-goose-rt.patch",
        "src/device/*.c",
        "src/device/*.h",
        "generated/base/*.json",
        "generated/multipub/*.json",
        "scripts/run-device",
        "scripts/runtime-*",
    )
    files = {}
    for pattern in patterns:
        rows = list(ROOT.glob(pattern))
        if not rows:
            raise ValueError(f"No build inputs match {pattern}")
        for path in rows:
            name = path.relative_to(ROOT).as_posix()
            if (
                path.is_symlink()
                or not path.is_file()
                or digest(path.read_bytes()) != manifest.get(name)
            ):
                raise ValueError(f"Unverified build input: {name}")
            files[name] = path
    files["Dockerfile"] = HERE / "Dockerfile"
    pin = json.loads((ROOT / "tools/goose_bg_build.json").read_bytes())
    bg = (HERE / "goose-bg-source").read_bytes()
    if (
        not amd64_elf(bg)
        or digest(bg) != pin["elf_sha256"]
        or digest((ROOT / "tools/goose_bg_source.c").read_bytes()) != pin["source_sha256"]
    ):
        raise ValueError("Background source or ELF differs from the release pin")
    recipe = {key: digest(path.read_bytes()) for key, path in files.items()}
    return files, digest(json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode()), bg


def amd64_elf(data):
    return data[:6] == b"\x7fELF\x02\x01" and data[18:20] == b"\x3e\x00"


def docker(*args):
    return subprocess.check_output(["docker", *map(str, args)], text=True).strip()


def image_for(tag):
    image = docker("image", "ls", "--no-trunc", "--quiet", "--filter", "reference=" + tag)
    if image and not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError(f"Ambiguous Docker tag: {tag}")
    return image or None


def validate_image(iid, fingerprint):
    (row,) = json.loads(docker("image", "inspect", iid))
    if (
        row["Id"] != iid
        or row["Architecture"] != "amd64"
        or row["Os"] != "linux"
        or (row["Config"].get("Labels") or {}).get(BUILD_LABEL) != fingerprint
    ):
        raise ValueError(f"Existing image does not belong to this recipe: {iid}")


def expected_image(work, files, fingerprint, existing):
    found = {value for value in existing.values() if value is not None}
    if len(found) > 1:
        raise ValueError("The two destination tags already refer to different images")
    if found:
        (image,) = found
    else:
        context = work / "context"
        for name, path in files.items():
            dest = context / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
        iid_file = work / "iid"
        subprocess.run(
            [
                "docker",
                "build",
                "--platform",
                "linux/amd64",
                "--iidfile",
                str(iid_file),
                "--label",
                f"{BUILD_LABEL}={fingerprint}",
                str(context),
            ],
            check=True,
        )
        image = iid_file.read_text().strip()
    validate_image(image, fingerprint)
    return image


@contextmanager
def extracted_device(image, work):
    container = docker("create", "--network", "none", image)
    try:
        path = work / "goose-device"
        docker("cp", container + ":/usr/local/bin/goose-device", path)
        data = path.read_bytes()
        if not amd64_elf(data):
            raise ValueError("Device executable is not a Linux/amd64 ELF")
        yield data
    finally:
        docker("rm", container)


def secure_directory(path):
    path.mkdir(mode=0o755, parents=True, exist_ok=True)
    for parent in (path, *path.parents):
        rec = parent.lstat()
        if not stat.S_ISDIR(rec.st_mode) or rec.st_uid or rec.st_mode & 0o022:
            raise ValueError(f"Untrusted installation directory: {parent}")


def validate_or_missing(path, data, mode):
    try:
        rec = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(rec.st_mode)
        or rec.st_uid
        or stat.S_IMODE(rec.st_mode) != mode
        or path.read_bytes() != data
    ):
        raise ValueError(
            f"Refusing to replace existing file with different content or permissions: {path}"
        )
    return True


def install_new(path, data, mode):
    if validate_or_missing(path, data, mode):
        return
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(data)
        temp.flush()
        os.fchmod(temp.fileno(), mode)
        os.fsync(temp.fileno())
        os.link(temp.name, path)


def check_cascade_configs(image):
    configs = HERE.parent / "state" / "panel" / "devices"
    paths = sorted(configs.glob("*.json"))
    if len(paths) != 4:
        raise ValueError(f"Expected the four cascade device configs under {configs}")
    check = 'for file in /cascade-configs/*.json; do goose-device --check-config "$file" || exit 1; done'
    docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--mount",
        f"type=bind,src={configs},dst=/cascade-configs,readonly",
        image,
        "sh",
        "-ec",
        check,
    )


def prepare(files, fingerprint, bg):
    if not sys.platform.startswith("linux"):
        raise ValueError("Run as root inside a dedicated Linux/amd64 GNS3 VM (or use --check)")
    import fcntl

    if os.geteuid() != 0 or platform.machine() not in ("x86_64", "amd64"):
        raise ValueError("Run as root inside a dedicated Linux/amd64 GNS3 VM")
    secure_directory(PIN_DIR)
    secure_directory(RUNTIME)
    lock = os.open(PIN_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(prefix="goose-runtime-") as tmp:
            work = Path(tmp)
            existing = {tag: image_for(tag) for tag in (DEVICE_TAG, BG_TAG)}
            image = expected_image(work, files, fingerprint, existing)
            check_cascade_configs(image)
            with extracted_device(image, work) as device:
                installs = [
                    (PIN_DIR / "background-image-id", (image + "\n").encode(), 0o644),
                    (RUNTIME / ("goose-device-" + PROJECT), device, 0o755),
                    (RUNTIME / "goose-bg-source", bg, 0o555),
                ]
                for path, data, mode in installs:
                    validate_or_missing(path, data, mode)
                for tag, previous in existing.items():
                    if image_for(tag) != previous:
                        raise ValueError(f"Image tag changed during installation: {tag}")
                    if previous is None:
                        docker("tag", image, tag)
                if any(image_for(tag) != image for tag in existing):
                    raise ValueError("Docker image tag readback failed")
                for path, data, mode in installs:
                    install_new(path, data, mode)
                return {
                    "image_id": image,
                    "tags": list(existing),
                    "device_elf_sha256": digest(device),
                    "background_elf_sha256": digest(bg),
                    "runtime_inputs_sha256": fingerprint,
                }
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="verify the packaged inputs without Docker or writes"
    )
    args = parser.parse_args()
    files, fingerprint, bg = inputs()
    result = {"runtime_inputs_sha256": fingerprint, "background_elf_sha256": digest(bg)}
    if not args.check:
        result = prepare(files, fingerprint, bg)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Runtime preparation failed: {error}")
