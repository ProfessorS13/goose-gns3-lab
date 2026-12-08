"""Read the active device process, configuration and log through its container's /proc."""

import hashlib
import json
import os
from pathlib import Path
import sys
import time


def device():
    matches = []
    for path in Path("/proc").glob("[0-9]*"):
        try:
            binary = os.readlink(path / "exe")
            args = (path / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if Path(binary).name.startswith("goose-device") and "--config" in args:
            matches.append((path, args))
    if len(matches) != 1:
        raise ValueError(f"Expected one running GOOSE device, found {len(matches)}")
    proc, args = matches[0]
    config = Path(args[args.index("--config") + 1]).read_bytes()
    logs = []
    for fd in (proc / "fd").iterdir():
        try:
            name = os.readlink(fd)
        except FileNotFoundError:
            continue
        if name.endswith(".log"):
            logs.append(name)
    (log,) = logs
    return {
        "pid": proc.name,
        "config": json.loads(config),
        "runtime_sha256": hashlib.sha256(config).hexdigest(),
        "device_elf_sha256": hashlib.sha256((proc / "exe").read_bytes()).hexdigest(),
        "log": log,
    }


def sample(path, offset):
    """Report observed records only; retain incomplete trailing lines for the next poll."""
    latest, mismatch_times = {}, {}
    with Path(path).open("rb") as f:
        size = f.seek(0, 2)
        if offset < 0:
            f.seek(max(0, size - 2 * 1024 * 1024))
            if f.tell():
                f.readline()
        else:
            if offset > size:
                raise ValueError("Log rotated/truncated during acquisition")
            f.seek(offset)
        end = f.tell()
        while end < size:
            raw = f.readline(size - end)
            if not raw.endswith(b"\n"):
                break
            end = f.tell()
            head, _, detail = raw.strip().partition(b" detail=")
            event = head.split(None, 1)[0] if head else None
            if event not in (
                b"event=MESSAGE_REJECTED",
                b"event=SUBSCRIPTION_EXPIRED",
                b"event=RX_FRAME_ACCEPTED",
            ):
                continue
            fields = dict(v.split("=", 1) for v in head.decode().split() if "=" in v)
            sid = fields["stream"]
            if event == b"event=MESSAGE_REJECTED":
                if detail.startswith(b"reason=confRev"):
                    mismatch_times.setdefault(sid, []).append(int(fields["mono_ms"]))
            elif event == b"event=SUBSCRIPTION_EXPIRED":
                latest[sid] = {"status": "expired"}
            else:
                tal = detail.split(None, 1)[0].decode()
                if not tal.startswith("tal_ms="):
                    raise ValueError("Missing TAL in receive record")
                latest[sid] = dict(
                    rx_ms=int(fields["mono_ms"]),
                    tal_ms=int(tal.split("=", 1)[1]),
                    sqNum=int(fields["sqNum"]),
                    stNum=int(fields["stNum"]),
                    status="active",
                )
    return dict(
        latest=latest,
        offset=end,
        mismatch_times=mismatch_times,
        mismatches={sid: len(records) for sid, records in mismatch_times.items()},
        mono_ns=time.monotonic_ns(),
    )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        info = device()
        info["sample"] = sample(info["log"], -1)
        print(json.dumps(info))
    else:
        print(json.dumps(sample(sys.argv[1], int(sys.argv[2]))))
