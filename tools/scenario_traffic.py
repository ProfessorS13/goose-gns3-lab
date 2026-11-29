"""Produce a directed, rate-limited Ethernet stream inside a project device."""

from contextlib import contextmanager
import re
import subprocess
import time

from lab_devices import write_json


FRAME_BYTES = 1000
MAX_RATE_KBPS = 10000
SOURCE = """
import json
import select
import socket
import sys
import time

interface, src, dst, rate, length = sys.argv[1:]
length = int(length)
frame = bytes.fromhex(dst.replace(":", "") + src.replace(":", "") + "88b5") + bytes(length - 14)
interval = length * 8 / (int(rate) * 1000)
sent = 0
with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x88b5)) as wire:
    wire.bind((interface, 0))
    wire.settimeout(1)
    start = next_send = time.monotonic()
    print(json.dumps({"event": "started", "frame_bytes": length}), flush=True)
    try:
        while not select.select([sys.stdin], [], [], max(0, next_send - time.monotonic()))[0]:
            wire.send(frame)
            sent += 1
            next_send = max(next_send + interval, time.monotonic())
    finally:
        print(json.dumps({"event": "finished", "sent": sent, "bytes": sent * length,
                          "elapsed_s": time.monotonic() - start}), flush=True)
"""


def validate_traffic(config):
    if config is None:
        return None
    if not isinstance(config, dict) or set(config) != {"source", "target", "rate_kbps"}:
        raise ValueError("Укажите источник, получателя и скорость фонового потока.")
    source, target, rate = (config[key] for key in ("source", "target", "rate_kbps"))
    if (source == target or any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name)
                                for name in (source, target))
            or type(rate) is not int or not 1 <= rate <= MAX_RATE_KBPS):
        raise ValueError(f"Выберите разные устройства и скорость от 1 до {MAX_RATE_KBPS} кбит/с.")
    return config


@contextmanager
def traffic_stream(folder, traffic, devices, attached, cancelled):
    if traffic is None:
        yield
        return
    by_name = {row["name"]: row for row in devices.values() if row["container"] in attached.values()}
    if traffic["source"] not in by_name or traffic["target"] not in by_name:
        raise ValueError("Источник и получатель фона должны быть подключены к разным TAP OVS.")
    source, target = (by_name[traffic[key]] for key in ("source", "target"))
    for row in (source, target):
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", row.get("mac") or ""):
            raise ValueError(f"{row['name']}: не найден MAC для фонового потока.")
    write_json(folder / "traffic.json", dict(traffic, source_mac=source["mac"], target_mac=target["mac"],
                                             frame_bytes=FRAME_BYTES, ether_type="0x88b5"))
    journal = folder / "traffic.jsonl"
    with journal.open("wb") as output, (folder / "traffic-errors.txt").open("wb") as errors:
        command = ["docker", "exec", "-i", source["container"], "python3", "-c", SOURCE,
                   source["interface"], source["mac"], target["mac"], str(traffic["rate_kbps"]), str(FRAME_BYTES)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=errors) as process:
            try:
                deadline = time.monotonic() + 6
                while b'"started"' not in journal.read_bytes():
                    if cancelled.is_set() or process.poll() is not None or time.monotonic() >= deadline:
                        raise ValueError("Фоновый поток не запустился. Проверьте traffic-errors.txt.")
                    cancelled.wait(0.2)
                yield
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise ValueError("Не получен итоговый счётчик фонового потока.")
            if process.returncode:
                raise ValueError("Фоновый поток завершился с ошибкой. Проверьте traffic-errors.txt.")
