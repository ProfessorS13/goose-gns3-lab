"""
Запись и чтение файлов PCAP (классический формат libpcap, LINKTYPE_ETHERNET).

Нужно для проверки без прав администратора: конфигуратор сохраняет кадр в файл,
файл открывается в Wireshark. Шлюз (часть 2) сможет проигрывать такие файлы
вместо живого интерфейса.
"""
from __future__ import annotations

import os
import struct
import time
from typing import BinaryIO, Iterable, Iterator, Optional, Tuple

PCAP_MAGIC = 0xA1B2C3D4
PCAP_MAGIC_NS = 0xA1B23C4D
LINKTYPE_ETHERNET = 1
SNAPLEN = 65535


class PcapWriter:
    def __init__(self, path: str, append: bool = False):
        # Дописывать можно только в свой же файл с уже готовым заголовком
        if append and os.path.exists(path) and os.path.getsize(path) >= 24:
            self._file: Optional[BinaryIO] = open(path, "ab")
        else:
            self._file = open(path, "wb")
            self._file.write(struct.pack("<IHHiIII", PCAP_MAGIC, 2, 4, 0, 0, SNAPLEN, LINKTYPE_ETHERNET))

    def write(self, frame: bytes, timestamp: Optional[float] = None) -> None:
        if self._file is None:
            raise ValueError("файл PCAP уже закрыт")
        ts = time.time() if timestamp is None else timestamp
        seconds = int(ts)
        micros = int(round((ts - seconds) * 1_000_000))
        if micros >= 1_000_000:
            seconds, micros = seconds + 1, 0
        self._file.write(struct.pack("<IIII", seconds, micros, len(frame), len(frame)))
        self._file.write(frame)
        self._file.flush()   # чтобы Wireshark видел кадры, пока файл ещё открыт

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self) -> "PcapWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def write_pcap(path: str, frames: Iterable[Tuple[float, bytes]]) -> int:
    count = 0
    with PcapWriter(path) as writer:
        for timestamp, frame in frames:
            writer.write(frame, timestamp)
            count += 1
    return count


def read_pcap(path: str) -> Iterator[Tuple[float, bytes]]:
    """Отдаёт (время, кадр). Поддерживает оба порядка байт и вариант с наносекундами."""
    with open(path, "rb") as fh:
        header = fh.read(24)
        if len(header) < 24:
            raise ValueError("файл слишком короткий для PCAP")
        for endian in ("<", ">"):
            magic = struct.unpack(endian + "I", header[:4])[0]
            if magic in (PCAP_MAGIC, PCAP_MAGIC_NS):
                break
        else:
            raise ValueError("это не PCAP (возможно, PCAPNG — пересохраните в Wireshark как pcap)")
        divisor = 1e9 if magic == PCAP_MAGIC_NS else 1e6
        linktype = struct.unpack(endian + "I", header[20:24])[0]
        if linktype != LINKTYPE_ETHERNET:
            raise ValueError(f"поддерживается только Ethernet, в файле linktype={linktype}")
        while True:
            record = fh.read(16)
            if len(record) < 16:
                return
            seconds, fraction, caplen, _origlen = struct.unpack(endian + "IIII", record)
            frame = fh.read(caplen)
            if len(frame) < caplen:
                return
            yield seconds + fraction / divisor, frame
