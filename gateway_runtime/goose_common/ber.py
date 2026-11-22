"""
Минимальный кодек ASN.1 BER для GOOSE (IEC 61850-8-1).

Полноценная ASN.1-библиотека здесь не нужна: в GOOSE все теги однобайтные,
длины только определённой формы (definite length). Поэтому кодек свой —
без зависимостей, его можно тестировать без scapy и без сети.
"""
from __future__ import annotations

from typing import Iterator, Tuple


class BerError(ValueError):
    """Ошибка кодирования или разбора BER."""


# ---------------------------------------------------------------- кодирование

def encode_length(length: int) -> bytes:
    """Длина в BER: короткая форма до 127, дальше длинная (0x81 xx, 0x82 xx xx ...)."""
    if length < 0:
        raise BerError(f"отрицательная длина: {length}")
    if length < 0x80:
        return bytes([length])
    body = length.to_bytes((length.bit_length() + 7) // 8, "big")
    if len(body) > 4:
        raise BerError(f"длина {length} не помещается в 4 байта")
    return bytes([0x80 | len(body)]) + body


def encode_tlv(tag: int, value: bytes) -> bytes:
    """Тег (один байт) + длина + значение."""
    if not 0 <= tag <= 0xFF or (tag & 0x1F) == 0x1F:
        raise BerError(f"поддерживаются только однобайтные теги, получен 0x{tag:X}")
    return bytes([tag]) + encode_length(len(value)) + value


def encode_integer(value: int) -> bytes:
    """
    Содержимое INTEGER: минимальное число байт в дополнительном коде.
    128 кодируется как 00 80, иначе старший бит дал бы отрицательное число.
    """
    magnitude = value if value >= 0 else ~value
    size = magnitude.bit_length() // 8 + 1
    return value.to_bytes(size, "big", signed=True)


def encode_boolean(value: bool) -> bytes:
    # IEC 61850-8-1 и Wireshark ожидают 0x01 для TRUE (в BER допустимо любое ненулевое)
    return b"\x01" if value else b"\x00"


# ---------------------------------------------------------------- разбор

def read_tlv(buf: bytes, pos: int = 0) -> Tuple[int, int, int]:
    """
    Читает один TLV начиная с pos.
    Возвращает (тег, начало значения, конец значения); конец — это и позиция следующего TLV.
    """
    if pos >= len(buf):
        raise BerError("неожиданный конец данных при чтении тега")
    tag = buf[pos]
    if (tag & 0x1F) == 0x1F:
        raise BerError(f"многобайтный тег по смещению {pos} не поддерживается")
    pos += 1
    if pos >= len(buf):
        raise BerError("неожиданный конец данных при чтении длины")
    first = buf[pos]
    pos += 1
    if first < 0x80:
        length = first
    elif first == 0x80:
        raise BerError("неопределённая длина (0x80) в GOOSE не допускается")
    else:
        count = first & 0x7F
        if count > 4 or pos + count > len(buf):
            raise BerError("некорректная длинная форма длины")
        length = int.from_bytes(buf[pos:pos + count], "big")
        pos += count
    end = pos + length
    if end > len(buf):
        raise BerError(f"значение тега 0x{tag:02X} выходит за границу буфера "
                       f"({length} байт заявлено, {len(buf) - pos} доступно)")
    return tag, pos, end


def iter_tlvs(buf: bytes) -> Iterator[Tuple[int, bytes]]:
    """Последовательно отдаёт (тег, значение) для всех TLV в буфере."""
    pos = 0
    while pos < len(buf):
        tag, start, end = read_tlv(buf, pos)
        yield tag, buf[start:end]
        pos = end


def decode_integer(content: bytes, signed: bool = True) -> int:
    if not content:
        raise BerError("пустое значение INTEGER")
    return int.from_bytes(content, "big", signed=signed)


def decode_boolean(content: bytes) -> bool:
    if len(content) != 1:
        raise BerError(f"BOOLEAN должен занимать 1 байт, получено {len(content)}")
    return content[0] != 0
