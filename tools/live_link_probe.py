"""Read a TAP and find the live device log on a GNS3 VM."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.request import urlopen


ACTIVE_RUN_CODE = '''from pathlib import Path
import re
import sys


def active_run(log_dir, proc_dir):
    matches = []
    for log in log_dir.glob("dev-*-*.log"):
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
        raise ValueError(f"Active logs in {log_dir}: {len(matches)}. Check the device process, profile and log root.")
    return matches[0]


try:
    print(active_run(Path(sys.argv[1]).resolve(), Path(sys.argv[2])))
except (OSError, ValueError) as exc:
    sys.exit(str(exc))
'''

def remote_run(command, *, source=None):
    result = subprocess.run(command, input=source, capture_output=True, encoding="utf-8", check=True, timeout=6)
    return result.stdout


def discover_container(rows, device, project):
    prefix = f"GNS3.{device}."
    pattern = re.escape(prefix + project) if project else (
        re.escape(prefix) + r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    )
    matches = []
    running = []
    for row in rows.splitlines():
        container, _, name = row.partition(" ")
        if not re.fullmatch(r"[0-9a-fA-F]{12,64}", container):
            continue
        running.append(container)
        if re.fullmatch(pattern, name):
            matches.append(container)
    if len(matches) == 1:
        return matches[0]
    if project:
        try:
            with urlopen(f"http://127.0.0.1/v2/projects/{project}/nodes", timeout=5) as response:
                nodes = json.load(response)
            identifiers = [node["properties"].get("container_id") for node in nodes
                           if node.get("name") == device and node.get("node_type") == "docker"]
            found = [item for item in identifiers
                     if isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) and item in running]
            if len(found) == 1:
                return found[0]
        except (OSError, ValueError, KeyError):
            pass
    raise ValueError(
        f"Running GNS3 containers for {device}: {len(matches)}. "
        "Check the target project or specify --container."
    )


def sample(args):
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
    records = remote_run(["docker", "exec", container, "tail", "-n", "512", "--", str(log_dir / f"{run}.log")])
    return {
        "sample": counters,
        "now_ms": time.monotonic_ns() // 1_000_000,
        "container": container,
        "run": run,
        "lines": records.splitlines(),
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
