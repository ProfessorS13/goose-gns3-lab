"""
Типы сигналов DataSet и их кодирование в элементы allData (MMS Data, IEC 61850-8-1).

Теги Data (контекстные, CHOICE):
    [1] array 0xA1, [2] structure 0xA2, [3] boolean 0x83, [4] bit-string 0x84,
    [5] integer 0x85, [6] unsigned 0x86, [7] floating-point 0x87,
    [9] octet-string 0x89, [10] visible-string 0x8A, [12] binary-time 0x8C,
    [17] utc-time 0x91.

Как хранится значение в Python:
    BOOLEAN    -> bool
    DBPOS      -> одно из "intermediate" | "off" | "on" | "bad"
    BITSTRING  -> строка из '0'/'1', бит 0 слева (как в IEC 61850)
    QUALITY    -> такая же строка ровно из 13 бит
    INT32, UINT32 -> int
    FLOAT32, FLOAT64 -> float
    UTC_TIME   -> epoch float (секунды с 1970-01-01 UTC; в GUI показывается ISO-строкой)
"""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, List

from .ber import (BerError, decode_boolean, decode_integer, encode_boolean,
                  encode_integer, encode_tlv, iter_tlvs)

TAG_ARRAY = 0xA1
TAG_STRUCTURE = 0xA2
TAG_BOOLEAN = 0x83
TAG_BIT_STRING = 0x84
TAG_INTEGER = 0x85
TAG_UNSIGNED = 0x86
TAG_FLOAT = 0x87
TAG_OCTET_STRING = 0x89
TAG_VISIBLE_STRING = 0x8A
TAG_BINARY_TIME = 0x8C
TAG_UTC_TIME = 0x91

# Первый октет FloatingPoint — ширина экспоненты: 8 для float32, 11 для float64
FLOAT32_EXP_WIDTH = 0x08
FLOAT64_EXP_WIDTH = 0x0B

QUALITY_BITS = 13


class SignalType(str, Enum):
    BOOLEAN = "BOOLEAN"
    DBPOS = "DBPOS"
    BITSTRING = "BITSTRING"
    QUALITY = "QUALITY"
    INT32 = "INT32"
    UINT32 = "UINT32"
    FLOAT32 = "FLOAT32"
    FLOAT64 = "FLOAT64"
    # Ниже — типы, которые встречаются у реальных ИЭУ и разбираются приёмником,
    # но не создаются в конфигураторе
    STRUCTURE = "STRUCTURE"
    ARRAY = "ARRAY"
    OCTET_STRING = "OCTET_STRING"
    VISIBLE_STRING = "VISIBLE_STRING"
    UTC_TIME = "UTC_TIME"
    BINARY_TIME = "BINARY_TIME"
    UNKNOWN = "UNKNOWN"


# Типы, доступные в конфигураторе, в порядке показа в выпадающем списке
EDITABLE_TYPES: List[SignalType] = [
    SignalType.BOOLEAN, SignalType.DBPOS, SignalType.BITSTRING, SignalType.QUALITY,
    SignalType.INT32, SignalType.UINT32, SignalType.FLOAT32, SignalType.FLOAT64,
    SignalType.UTC_TIME,
]

TYPE_TITLES = {
    SignalType.BOOLEAN: "BOOLEAN — дискрет",
    SignalType.DBPOS: "Dbpos — положение (2 бита)",
    SignalType.BITSTRING: "BIT STRING — битовая маска",
    SignalType.QUALITY: "Quality — качество (13 бит)",
    SignalType.INT32: "INT32 — целое со знаком",
    SignalType.UINT32: "INT32U — целое без знака",
    SignalType.FLOAT32: "FLOAT32 — аналог",
    SignalType.FLOAT64: "FLOAT64 — аналог (двойная точность)",
    SignalType.UTC_TIME: "UTC_TIME — метка времени (t, 8 байт)",
}

# Двухпозиционное положение коммутационного аппарата (IEC 61850-7-3, Dbpos)
DBPOS_STATES = ["intermediate", "off", "on", "bad"]
DBPOS_TITLES = {"intermediate": "00 промежуточное", "off": "01 отключено",
                "on": "10 включено", "bad": "11 неисправность"}

INT32_MIN, INT32_MAX = -2**31, 2**31 - 1
UINT32_MAX = 2**32 - 1
FLOAT32_MAX = 3.4028234663852886e38


@dataclass
class Signal:
    """
    Один элемент DataSet.

    q и t — атрибуты того же сигнала (качество и время), а не отдельные сигналы.
    Если задан хотя бы один из них, элемент allData кодируется структурой
    MMS Structure {value, q, t}; иначе — обычным примитивным Data.
    """
    name: str
    type: SignalType
    value: Any
    description: str = ""
    q: Any = None
    t: Any = None

    @property
    def is_structured(self) -> bool:
        return self.q is not None or self.t is not None

    def to_dict(self) -> dict:
        result = {"name": self.name, "type": self.type.value,
                  "value": self.value, "description": self.description}
        if self.q is not None:
            result["q"] = self.q
        if self.t is not None:
            result["t"] = self.t
        return result

    @classmethod
    def from_dict(cls, raw: dict) -> "Signal":
        stype = SignalType(raw["type"])
        if stype not in EDITABLE_TYPES:
            raise ValueError(f"тип {stype.value} нельзя задать в конфигураторе")
        q = raw.get("q")
        t = raw.get("t")
        return cls(name=str(raw.get("name", "")), type=stype,
                   value=normalize_value(stype, raw.get("value", default_value(stype))),
                   description=str(raw.get("description", "")),
                   q=normalize_value(SignalType.QUALITY, q) if q is not None else None,
                   t=normalize_value(SignalType.UTC_TIME, t) if t is not None else None)


def default_value(stype: SignalType) -> Any:
    defaults = {
        SignalType.BOOLEAN: False,
        SignalType.DBPOS: "off",
        SignalType.BITSTRING: "00000000",
        SignalType.QUALITY: "0" * QUALITY_BITS,
        SignalType.INT32: 0,
        SignalType.UINT32: 0,
        SignalType.FLOAT32: 0.0,
        SignalType.FLOAT64: 0.0,
        SignalType.UTC_TIME: time.time(),
    }
    return defaults.get(stype)


def _parse_bits(raw: Any) -> str:
    bits = str(raw).replace(" ", "").replace("_", "")
    if bits.lower().startswith("0b"):
        bits = bits[2:]
    if any(ch not in "01" for ch in bits):
        raise ValueError(f"битовая строка может содержать только 0 и 1: «{raw}»")
    return bits


def normalize_value(stype: SignalType, raw: Any) -> Any:
    """Приводит введённое значение к внутреннему виду или бросает ValueError с понятным текстом."""
    if stype is SignalType.BOOLEAN:
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("1", "true", "да", "вкл", "on"):
            return True
        if text in ("0", "false", "нет", "откл", "off", ""):
            return False
        raise ValueError(f"не логическое значение: «{raw}»")

    if stype is SignalType.DBPOS:
        if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 3:
            return DBPOS_STATES[raw]
        text = str(raw).strip().lower()
        if text in DBPOS_STATES:
            return text
        for state, title in DBPOS_TITLES.items():
            if text == title.lower() or text == title.split()[0]:
                return state
        raise ValueError(f"Dbpos: ожидается intermediate/off/on/bad, получено «{raw}»")

    if stype is SignalType.BITSTRING:
        bits = _parse_bits(raw)
        if len(bits) > 256:
            raise ValueError("битовая строка длиннее 256 бит")
        return bits

    if stype is SignalType.QUALITY:
        if isinstance(raw, int) and not isinstance(raw, bool):
            if not 0 <= raw < 2**QUALITY_BITS:
                raise ValueError("Quality: число вне диапазона 13 бит")
            return format(raw, f"0{QUALITY_BITS}b")
        bits = _parse_bits(raw)
        if len(bits) != QUALITY_BITS:
            raise ValueError(f"Quality должно состоять ровно из {QUALITY_BITS} бит, "
                             f"введено {len(bits)}")
        return bits

    if stype in (SignalType.INT32, SignalType.UINT32):
        try:
            number = int(str(raw).strip(), 0) if isinstance(raw, str) else int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"не целое число: «{raw}»") from None
        low, high = (INT32_MIN, INT32_MAX) if stype is SignalType.INT32 else (0, UINT32_MAX)
        if not low <= number <= high:
            raise ValueError(f"{stype.value}: {number} вне диапазона [{low}; {high}]")
        return number

    if stype in (SignalType.FLOAT32, SignalType.FLOAT64):
        try:
            number = float(str(raw).strip().replace(",", ".")) if isinstance(raw, str) else float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"не число: «{raw}»") from None
        if stype is SignalType.FLOAT32 and math.isfinite(number) and abs(number) > FLOAT32_MAX:
            raise ValueError(f"FLOAT32: {number} не помещается в 32 бита")
        return number

    if stype is SignalType.UTC_TIME:
        if isinstance(raw, datetime):
            stamp = raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
            return stamp.timestamp()
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        text = str(raw).strip()
        if text.lower() in ("", "now", "сейчас"):
            return time.time()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"UTC_TIME: ожидается ISO-дата (2026-01-01T00:00:00Z) "
                             f"или epoch, получено «{raw}»") from None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()

    raise ValueError(f"тип {stype.value} не редактируется")


# ---------------------------------------------------------------- кодирование

def encode_bit_string(bits: str) -> bytes:
    """Содержимое BIT STRING: первый октет — число неиспользуемых бит в последнем байте."""
    if not bits:
        return b"\x00"
    nbytes = (len(bits) + 7) // 8
    unused = nbytes * 8 - len(bits)
    packed = (int(bits, 2) << unused).to_bytes(nbytes, "big")
    return bytes([unused]) + packed


def dbpos_to_bits(state: str) -> str:
    return format(DBPOS_STATES.index(state), "02b")


def _encode_value_tlv(signal: Signal) -> bytes:
    """Основное значение сигнала как один Data TLV."""
    stype, value = signal.type, normalize_value(signal.type, signal.value)
    if stype is SignalType.BOOLEAN:
        return encode_tlv(TAG_BOOLEAN, encode_boolean(value))
    if stype is SignalType.DBPOS:
        return encode_tlv(TAG_BIT_STRING, encode_bit_string(dbpos_to_bits(value)))
    if stype in (SignalType.BITSTRING, SignalType.QUALITY):
        return encode_tlv(TAG_BIT_STRING, encode_bit_string(value))
    if stype is SignalType.INT32:
        return encode_tlv(TAG_INTEGER, encode_integer(value))
    if stype is SignalType.UINT32:
        # Unsigned в MMS кодируется как INTEGER, поэтому 0x80000000 получит ведущий 00
        return encode_tlv(TAG_UNSIGNED, encode_integer(value))
    if stype is SignalType.FLOAT32:
        return encode_tlv(TAG_FLOAT, bytes([FLOAT32_EXP_WIDTH]) + struct.pack(">f", value))
    if stype is SignalType.FLOAT64:
        return encode_tlv(TAG_FLOAT, bytes([FLOAT64_EXP_WIDTH]) + struct.pack(">d", value))
    if stype is SignalType.UTC_TIME:
        return encode_tlv(TAG_UTC_TIME, encode_utc_time(value))
    raise ValueError(f"кодирование типа {stype.value} не поддерживается")


def encode_signal(signal: Signal) -> bytes:
    """
    Один элемент allData в виде готового TLV.

    Обычный сигнал — примитивный Data. Сигнал с атрибутами q/t — MMS Structure:
        Structure { value, quality (13 бит), utc-time (8 байт) }
    Поля идут строго в этом порядке, поэтому подписчик берёт значение из первого
    поля, статус из второго и метку времени из третьего. Незаданные атрибуты
    заполняются значениями по умолчанию (valid quality, epoch), чтобы структура была
    фиксированной и не зависела от того, какое из полей указал пользователь.
    """
    if not signal.is_structured:
        return _encode_value_tlv(signal)
    quality = (normalize_value(SignalType.QUALITY, signal.q)
               if signal.q is not None else "0" * QUALITY_BITS)
    timestamp = (normalize_value(SignalType.UTC_TIME, signal.t)
                 if signal.t is not None else 0.0)
    fields = (_encode_value_tlv(signal)
              + encode_tlv(TAG_BIT_STRING, encode_bit_string(quality))
              + encode_tlv(TAG_UTC_TIME, encode_utc_time(timestamp)))
    return encode_tlv(TAG_STRUCTURE, fields)


# ---------------------------------------------------------------- разбор

@dataclass
class DecodedValue:
    """Значение из allData после разбора. Для STRUCTURE/ARRAY value — список DecodedValue."""
    type: SignalType
    value: Any
    tag: int
    children: List["DecodedValue"] = field(default_factory=list)

    def plain(self) -> Any:
        """Значение без обёрток — удобно для логов и JSON."""
        if self.type in (SignalType.STRUCTURE, SignalType.ARRAY):
            return [child.plain() for child in self.children]
        return self.value


def decode_bit_string(content: bytes) -> str:
    if not content:
        raise BerError("пустой BIT STRING")
    unused = content[0]
    if unused > 7 or (unused and len(content) == 1):
        raise BerError(f"некорректное число неиспользуемых бит: {unused}")
    bits = "".join(format(byte, "08b") for byte in content[1:])
    return bits[:len(bits) - unused] if unused else bits


def decode_utc_time(content: bytes) -> tuple[float, int]:
    """UtcTime (8 байт): секунды (4) + доля секунды (3, в 1/2^24) + качество времени (1)."""
    if len(content) != 8:
        raise BerError(f"UtcTime должен занимать 8 байт, получено {len(content)}")
    seconds = int.from_bytes(content[0:4], "big")
    fraction = int.from_bytes(content[4:7], "big") / 2**24
    return seconds + fraction, content[7]


def encode_utc_time(timestamp: float, quality: int = 0x0A) -> bytes:
    seconds = int(timestamp)
    fraction = int(round((timestamp - seconds) * 2**24))
    if fraction >= 2**24:          # округление до целой секунды
        seconds, fraction = seconds + 1, 0
    return seconds.to_bytes(4, "big") + fraction.to_bytes(3, "big") + bytes([quality & 0xFF])


def format_utc_time(timestamp: float) -> str:
    """Epoch в ISO-строку для поля ввода GUI/журнала."""
    return (datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def decode_data(tag: int, content: bytes) -> DecodedValue:
    """Разбор одного элемента Data. Неизвестные теги не роняют разбор, а возвращают UNKNOWN."""
    if tag == TAG_BOOLEAN:
        return DecodedValue(SignalType.BOOLEAN, decode_boolean(content), tag)

    if tag == TAG_BIT_STRING:
        bits = decode_bit_string(content)
        # По одной длине тип не определить однозначно; это соглашение, которого
        # придерживаются и анализаторы: 2 бита — Dbpos, 13 бит — Quality
        if len(bits) == 2:
            return DecodedValue(SignalType.DBPOS, DBPOS_STATES[int(bits, 2)], tag)
        if len(bits) == QUALITY_BITS:
            return DecodedValue(SignalType.QUALITY, bits, tag)
        return DecodedValue(SignalType.BITSTRING, bits, tag)

    if tag == TAG_INTEGER:
        return DecodedValue(SignalType.INT32, decode_integer(content, signed=True), tag)

    if tag == TAG_UNSIGNED:
        # Некоторые устройства не ставят ведущий 00 — читаем как беззнаковое
        return DecodedValue(SignalType.UINT32, decode_integer(content, signed=False), tag)

    if tag == TAG_FLOAT:
        if len(content) == 5 and content[0] == FLOAT32_EXP_WIDTH:
            return DecodedValue(SignalType.FLOAT32, struct.unpack(">f", content[1:])[0], tag)
        if len(content) == 9 and content[0] == FLOAT64_EXP_WIDTH:
            return DecodedValue(SignalType.FLOAT64, struct.unpack(">d", content[1:])[0], tag)
        raise BerError(f"неподдерживаемый формат FloatingPoint: {content.hex()}")

    if tag in (TAG_STRUCTURE, TAG_ARRAY):
        children = [decode_data(child_tag, child) for child_tag, child in iter_tlvs(content)]
        stype = SignalType.STRUCTURE if tag == TAG_STRUCTURE else SignalType.ARRAY
        return DecodedValue(stype, None, tag, children)

    if tag == TAG_UTC_TIME:
        timestamp, _quality = decode_utc_time(content)
        return DecodedValue(SignalType.UTC_TIME, timestamp, tag)

    if tag == TAG_VISIBLE_STRING:
        return DecodedValue(SignalType.VISIBLE_STRING, content.decode("ascii", "replace"), tag)

    if tag == TAG_OCTET_STRING:
        return DecodedValue(SignalType.OCTET_STRING, content.hex(), tag)

    if tag == TAG_BINARY_TIME:
        return DecodedValue(SignalType.BINARY_TIME, content.hex(), tag)

    return DecodedValue(SignalType.UNKNOWN, content.hex(), tag)
