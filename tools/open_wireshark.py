"""Open an active capture from the local GNS3 clone in Windows Wireshark."""

import argparse
import http.client
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread
from uuid import UUID


PCAP_MAGIC = {
    bytes.fromhex(value) for value in ("d4c3b2a1", "a1b2c3d4", "4d3cb2a1", "a1b23c4d", "0a0d0d0a")
}


def stream_capture(response, first_bytes, target):
    try:
        with target:
            target.write(first_bytes)
            target.flush()
            while chunk := response.read1(65536):
                target.write(chunk)
                target.flush()
    except (ConnectionError, OSError, http.client.HTTPException) as error:
        if not isinstance(error, BrokenPipeError):
            print(f"Передача PCAP завершилась: {error}", file=sys.stderr)
    finally:
        response.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("link", type=UUID)
    parser.add_argument("--port", type=int, default=3081, help="GNS3 API port on 127.0.0.1")
    default_wireshark = Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "Wireshark" / "Wireshark.exe"
    parser.add_argument("--wireshark", type=Path, default=Path(shutil.which("Wireshark") or default_wireshark))
    args = parser.parse_args()
    if not args.wireshark.is_file():
        parser.error("Укажите путь к Wireshark.exe через --wireshark.")

    connection = http.client.HTTPConnection("127.0.0.1", args.port)
    try:
        connection.request("GET", f"/v2/projects/{args.project}/links/{args.link}/pcap")
        response = connection.getresponse()
        if response.status == 409:
            parser.exit(1, "Сначала запустите захват на выбранной линии в GNS3.\n")
        if response.status != 200:
            parser.exit(1, f"GNS3 вернул HTTP {response.status}.\n")
        magic = response.read(4)
        if magic not in PCAP_MAGIC:
            parser.exit(1, "GNS3 не вернул заголовок PCAP.\n")
        wireshark = subprocess.Popen([str(args.wireshark), "-k", "-i", "-"], stdin=subprocess.PIPE)
        transfer = Thread(target=stream_capture, args=(response, magic, wireshark.stdin), daemon=True)
        transfer.start()
        while transfer.is_alive() and wireshark.poll() is None:
            transfer.join(0.25)
        return wireshark.poll() or 0
    except (OSError, http.client.HTTPException) as error:
        parser.exit(1, f"Не удалось открыть захват: {error}\n")
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
