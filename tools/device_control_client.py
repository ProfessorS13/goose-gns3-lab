"""Send a DataSet command to one current device run from inside its container."""

import argparse
from pathlib import Path
import re
import socket
import sys
import tempfile

MAX_CONTROL_REQUEST_BYTES = 128 * 1024  # Matches the Linux device worker.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--control-dir", type=Path, default=Path("/run/goose-device-control"))
    args = parser.parse_args()
    if not re.fullmatch(r"dev-[1-9][0-9]*-[0-9]+", args.run):
        parser.error("invalid device run")
    request = sys.stdin.buffer.read(MAX_CONTROL_REQUEST_BYTES + 1)
    if not request or len(request) > MAX_CONTROL_REQUEST_BYTES:
        parser.error(f"expected a JSON command up to {MAX_CONTROL_REQUEST_BYTES} bytes")
    try:
        with tempfile.TemporaryDirectory(prefix="goose-", dir="/tmp") as temporary:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                client.settimeout(2)
                if len(request) > 8192:
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, MAX_CONTROL_REQUEST_BYTES)
                client.bind(str(Path(temporary) / "reply.sock"))
                client.sendto(request, str(args.control_dir / f"{args.run}.sock"))
                sys.stdout.buffer.write(client.recv(8192) + b"\n")
    except OSError as error:
        parser.exit(1, f"local device control unavailable: {error}\n")


if __name__ == "__main__":
    main()
