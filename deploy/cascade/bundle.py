#!/usr/bin/env python3
"""Export the checked deployment payload from a Git commit without local files."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HERE = "deploy/cascade/"


def export(output, revision):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args])

    commit = git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
    payload = json.loads(git("show", commit + ":" + HERE + "payload.json"))["files"]
    release = json.loads(git("show", commit + ":RELEASE_MANIFEST.json"))
    hashes = {row["path"]: row["sha256"] for row in release["files"]}
    names = sorted(
        set(payload)
        | {
            "RELEASE_MANIFEST.json",
            HERE + "payload.json",
            HERE + "README.md",
            HERE + "runtime/README.md",
        }
    )
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        archive = Path(temp) / "cascade.tar.gz"
        git("archive", "--format=tar.gz", "-o", str(archive), commit, "--", *names)
        with tarfile.open(archive, "r:gz") as reader:
            found = {}
            for entry in reader:
                if entry.isdir():
                    continue
                if not entry.isfile() or entry.name not in names:
                    raise ValueError(f"Unexpected archive member: {entry.name}")
                found[entry.name] = sha256(reader.extractfile(entry).read()).hexdigest()
            if (
                sorted(found) != names
                or any(found[p] != h for p, h in payload.items())
                or any(
                    found[p] != hashes.get(p)
                    for p in names
                    if p != "RELEASE_MANIFEST.json"
                )
            ):
                raise ValueError(
                    "Archived Git blobs differ from the deployment manifest"
                )
        archive.replace(output)
    print(f"{sha256(output.read_bytes()).hexdigest()}  {output.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--revision", default="HEAD")
    args = parser.parse_args()
    export(args.output.resolve(), args.revision)
