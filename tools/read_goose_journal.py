"""Read complete appended records from GOOSE run logs inside one container."""
import json
import os
from pathlib import Path
import re
import select
import sys
import time


EVENTS = (b"event=RX_FRAME_ACCEPTED ", b"event=SUBSCRIPTION_ACTIVATED ",
          b"event=SUBSCRIPTION_EXPIRED ", b"event=SUBSCRIPTION_RECOVERED ")
MAX_READ = 512 * 1024
RUN_FILE = re.compile(r"dev-[1-9][0-9]*-[0-9]+\.log")


def files_in(folder):
    files = {}
    for path in folder.iterdir():
        if not RUN_FILE.fullmatch(path.name) or path.is_symlink():
            continue
        stat = path.stat()
        if path.is_file():
            files[path] = (stat.st_ino, stat.st_size)
    return files


def read_appended(files, cursors):
    records = []
    if not cursors.keys() <= files.keys():
        raise ValueError("journal removed")
    for path, (inode, size) in files.items():
        previous_inode, offset = cursors.get(path, (inode, 0))
        if previous_inode != inode or offset > size or size - offset > MAX_READ:
            raise ValueError("journal replaced or unread range too large")
        if offset == size:
            continue
        with path.open("rb") as file:
            if os.fstat(file.fileno()).st_ino != inode:
                raise ValueError("journal replaced during reading")
            file.seek(offset)
            data = file.read(size - offset)
        if len(data) != size - offset:
            raise ValueError("journal shrank during reading")
        end = data.rfind(b"\n") + 1
        cursors[path] = inode, offset + end
        for line in data[:end].split(b"\n"):
            if line.startswith(EVENTS):
                records.append(line.partition(b" detail=")[0].decode("utf8"))
    return records


def main():
    experiment, device = sys.argv[1:]
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", value)
           for value in (experiment, device)):
        raise ValueError("invalid journal identity")
    folder = Path("/opt/goose-device/artifacts/logs") / experiment / device
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    offsets = [line.split() for line in Path("/proc/self/timens_offsets").read_text().splitlines()]
    _, seconds, nanos = next(row for row in offsets if row[0] == "monotonic")
    emit({"boot": boot, "offset_ns": int(seconds) * 10**9 + int(nanos)})
    cursors = None
    while True:
        checked = time.monotonic_ns()
        try:
            files = files_in(folder)
            if cursors is None:
                cursors = files.copy()
            records = read_appended(files, cursors)
            emit({"status": "ok", "checked_ns": checked, "records": records})
        except (OSError, ValueError):
            cursors = None
            emit({"status": "unavailable", "checked_ns": checked})
        if select.select([sys.stdin], [], [], .75)[0] and not sys.stdin.readline():
            break


def emit(value):
    print(json.dumps(value, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
