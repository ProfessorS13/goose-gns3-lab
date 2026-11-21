"""Send a DataSet command to one current device run from inside its container."""

import argparse
from pathlib import Path
import re
import socket
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--control-dir", type=Path, default=Path("/run/goose-device-control"))
    args = parser.parse_args()
    if not re.fullmatch(r"dev-[1-9][0-9]*-[0-9]+", args.run):
        parser.error("invalid device run")
    request = sys.stdin.buffer.read(8193)
    if not request or len(request) > 8192:
        parser.error("expected a JSON command up to 8192 bytes")
    try:
        with tempfile.TemporaryDirectory(prefix="goose-", dir="/tmp") as temporary:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                client.settimeout(2)
                client.bind(str(Path(temporary) / "reply.sock"))
                client.sendto(request, str(args.control_dir / f"{args.run}.sock"))
                sys.stdout.buffer.write(client.recv(8192) + b"\n")
    except OSError as error:
        parser.exit(1, f"local device control unavailable: {error}\n")


if __name__ == "__main__":
    main()
