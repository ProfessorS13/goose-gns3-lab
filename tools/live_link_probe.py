"""Read a TAP and find the live device log on a GNS3 VM."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time


ACTIVE_RUN_CODE = '''from pathlib import Path
import re
import sys


def active_run(log_dirs, proc_dir):
    matches = []
    for log in (log for directory in log_dirs for log in directory.glob("dev-*-*.log")):
        name = re.fullmatch(r"dev-([1-9][0-9]*)-[0-9]+", log.stem)
        if not name:
            continue
        fds = proc_dir / name[1] / "fd"
        try:
            for fd in fds.iterdir():
                try:
                    if fd.readlink() == log:
                        matches.append(log.stem)
                        break
                except FileNotFoundError:
                    continue
        except FileNotFoundError:
            continue
    if len(matches) != 1:
        raise ValueError(f"Active device logs: {len(matches)}. Check the device process, profile and log root.")
    return matches[0]


try:
    root = Path(sys.argv[1]).resolve()
    directories = [root]
    if len(sys.argv) == 4:
        device = sys.argv[3]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", device):
            raise ValueError("Invalid GOOSE device name.")
        directories = [entry / device for entry in root.iterdir() if entry.is_dir()]
    print(active_run(directories, Path(sys.argv[2])))
except (OSError, ValueError) as exc:
    sys.exit(str(exc))
'''

def remote_run(command, *, source=None, timeout=6):
    result = subprocess.run(command, input=source, capture_output=True, encoding="utf-8", check=True, timeout=timeout)
    return result.stdout


def discover_container(rows, device, project):
    prefix = f"GNS3.{device}."
    pattern = re.escape(prefix + project) if project else (
        re.escape(prefix) + r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    )
    matches = []
    for row in rows.splitlines():
        container, _, name = row.partition(" ")
        if re.fullmatch(pattern, name) and re.fullmatch(r"[0-9a-fA-F]{12,64}", container):
            matches.append(container)
    if len(matches) != 1:
        raise ValueError(
            f"Running GNS3 containers for {device}: {len(matches)}. "
            "Check the target project or specify --container."
        )
    return matches[0]


def tail_records(container, log):
    text = remote_run(["docker", "exec", container, "tail", "-n", "512", "--", str(log)])
    return text.splitlines()


def sample(args, *, read_records=tail_records):
    counters = None
    if args.tap:
        interface = json.loads(remote_run(["ip", "-j", "-s", "link", "show", "dev", args.tap]))[0]
        sampled_ns = time.monotonic_ns()
        stats = interface.get("stats64") or interface["stats"]
        counters = [sampled_ns, interface["ifindex"], stats["rx"]["bytes"], stats["tx"]["bytes"]]
    log_dir = Path(args.log_root) / args.experiment / args.device
    container = args.container
    if not container:
        rows = remote_run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"])
        container = discover_container(rows, args.device, args.project)
    run = args.run
    if not run:
        run = remote_run(
            ["docker", "exec", "-i", container, "python3", "-", str(log_dir), "/proc"],
            source=ACTIVE_RUN_CODE,
        ).strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", run):
        raise ValueError("Invalid run from device")
    records = read_records(container, log_dir / f"{run}.log")
    return {
        "sample": counters,
        "now_ms": time.monotonic_ns() // 1_000_000,
        "container": container,
        "run": run,
        "lines": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tap")
    parser.add_argument("log_root")
    parser.add_argument("experiment")
    parser.add_argument("device")
    parser.add_argument("--container")
    parser.add_argument("--run")
    parser.add_argument("--project")
    args = parser.parse_args()
    try:
        print(json.dumps(sample(args)))
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, IndexError) as exc:
        sys.exit(str(getattr(exc, "stderr", None) or exc).strip())


if __name__ == "__main__":
    main()
