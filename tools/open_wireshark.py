#!/usr/bin/env python3.11
"""Open an active GNS3 capture in Wireshark on Linux or Windows."""

import argparse
import http.client
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread
from urllib.parse import parse_qs, urlsplit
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
    parser.add_argument("target", help="URI gns3+pcap:// или UUID проекта")
    parser.add_argument("link", nargs="?", help="UUID линии для старого формата вызова")
    parser.add_argument("--port", type=int, default=None, help="порт GNS3 API (по умолчанию 80)")
    parser.add_argument("--wireshark", type=Path, default=None, help="путь к Wireshark")
    args = parser.parse_args()

    host = "127.0.0.1"
    port = args.port
    protocol = "http"
    if "://" in args.target:
        uri = urlsplit(args.target)
        if uri.scheme != "gns3+pcap":
            parser.error(f"Неподдерживаемая схема URI: {uri.scheme}")
        query = parse_qs(uri.query)
        project_value = query.get("project_id", [None])[0]
        link_value = query.get("link_id", [None])[0]
        protocol = query.get("protocol", ["http"])[0]
        if uri.hostname:
            host = uri.hostname
        if port is None and uri.port:
            port = uri.port
    else:
        project_value = args.target
        link_value = args.link
    if port is None:
        port = 80
    if not project_value or not link_value:
        parser.error("Укажите проект и линию через URI gns3+pcap:// или позиционные аргументы.")
    try:
        project, link = UUID(project_value), UUID(link_value)
    except ValueError:
        parser.error("Неверный UUID проекта или линии.")

    default_wireshark = (
        shutil.which("wireshark")
        or shutil.which("Wireshark")
        or Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "Wireshark" / "Wireshark.exe"
    )
    executable = args.wireshark or Path(default_wireshark)
    if not executable.is_file():
        parser.error(f"Wireshark не найден: {executable}")

    connection_class = http.client.HTTPSConnection if protocol == "https" else http.client.HTTPConnection
    connection = connection_class(host, port)
    try:
        connection.request("GET", f"/v2/projects/{project}/links/{link}/pcap")
        response = connection.getresponse()
        if response.status == 409:
            parser.exit(1, "Сначала запустите захват на выбранной линии в GNS3.\n")
        if response.status != 200:
            parser.exit(1, f"GNS3 вернул HTTP {response.status}.\n")
        magic = response.read(4)
        if magic not in PCAP_MAGIC:
            parser.exit(1, "GNS3 не вернул заголовок PCAP.\n")
        process = subprocess.Popen([str(executable), "-k", "-i", "-"], stdin=subprocess.PIPE)
        transfer = Thread(target=stream_capture, args=(response, magic, process.stdin), daemon=True)
        transfer.start()
        while transfer.is_alive() and process.poll() is None:
            transfer.join(0.25)
        return process.poll() or 0
    except (OSError, http.client.HTTPException) as error:
        parser.exit(1, f"Не удалось открыть захват: {error}\n")
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
