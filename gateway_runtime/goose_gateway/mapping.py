"""
Маппинг значений GOOSE (MMS Data) в типы OPC UA.

Модуль не зависит от asyncua: он выдаёт имя типа OPC UA, значение Python и код
статуса, а сервер (opcua_server.py) превращает их в ua.DataValue. Так маппинг
проверяется тестами без запуска сервера.

Соответствие типов (тип сигнала → тип переменной OPC UA):
    BOOLEAN        → Boolean
    DBPOS          → Int32   0 промежуточное, 1 отключено, 2 включено, 3 неисправность
    QUALITY        → UInt16  13 бит качества, бит 0 (validity) — младший
    BITSTRING      → UInt32  до 32 бит, бит 0 строки IEC 61850 — младший бит числа
    INT32          → Int32
    UINT32         → UInt32
    FLOAT32        → Float
    FLOAT64        → Double
    UTC_TIME       → DateTime
    VISIBLE_STRING, OCTET_STRING, BINARY_TIME, UNKNOWN → String

Вложенные структуры (у реальных ИЭУ DataSet часто состоит из целых объектов
данных: Pos = {stVal, q, t}) разворачиваются в плоский список «листьев» в порядке
обхода. Статическая конфигурация перечисляет именно листья.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from goose_common.data_types import (QUALITY_BITS, TAG_BIT_STRING, TAG_BOOLEAN, TAG_FLOAT,
                                     TAG_INTEGER, TAG_UNSIGNED, TAG_UTC_TIME, TAG_VISIBLE_STRING,
                                     DecodedValue, SignalType, dbpos_to_bits)

# Коды статуса OPC UA (Part 4, 7.34). Числа, чтобы модуль не зависел от asyncua
GOOD = 0x00000000
UNCERTAIN = 0x40000000
BAD = 0x80000000
BAD_TYPE_MISMATCH = 0x80740000
BAD_CONFIGURATION_ERROR = 0x80890000
BAD_COMMUNICATION_ERROR = 0x80050000
BAD_WAITING_FOR_INITIAL_DATA = 0x80320000

OPC_TYPE_FOR = {
    SignalType.BOOLEAN: "Boolean",
    SignalType.DBPOS: "Int32",
    SignalType.QUALITY: "UInt16",
    SignalType.BITSTRING: "UInt32",
    SignalType.INT32: "Int32",
    SignalType.UINT32: "UInt32",
    SignalType.FLOAT32: "Float",
    SignalType.FLOAT64: "Double",
    SignalType.UTC_TIME: "DateTime",
    SignalType.VISIBLE_STRING: "String",
    SignalType.OCTET_STRING: "String",
    SignalType.BINARY_TIME: "String",
    SignalType.UNKNOWN: "String",
}

# Начальное значение переменной до первого кадра (статус при этом BadWaitingForInitialData)
INITIAL_VALUE = {
    "Boolean": False, "Int32": 0, "UInt16": 0, "UInt32": 0, "Float": 0.0, "Double": 0.0,
    "DateTime": datetime(1970, 1, 1, tzinfo=timezone.utc), "String": "",
}

# Типы, которые нельзя указать в статическом DataSet: структуры разворачиваются в листья
NOT_A_LEAF = (SignalType.STRUCTURE, SignalType.ARRAY)

INT32_MIN, INT32_MAX = -2**31, 2**31 - 1
UINT32_MAX = 2**32 - 1


@dataclass
class Leaf:
    """Один лист allData после разворачивания структур."""
    path: str                       # "03" для элемента верхнего уровня, "03.1" — для вложенного
    value: DecodedValue
    parent: Optional[str] = None    # путь структуры-родителя, если лист вложенный


def flatten(items: List[DecodedValue]) -> List[Leaf]:
    """Разворачивает allData в плоский список листьев (обход в глубину)."""
    leaves: List[Leaf] = []

    def walk(item: DecodedValue, path: str, parent: Optional[str]) -> None:
        if item.type in NOT_A_LEAF:
            for index, child in enumerate(item.children):
                walk(child, f"{path}.{index}", path)
        else:
            leaves.append(Leaf(path, item, parent))

    for index, item in enumerate(items):
        walk(item, f"{index:02d}", None)
    return leaves


@dataclass
class SignalValue(Leaf):
    """
    Один сигнал allData вместе с его атрибутами.

    Для structure {value, q, t} value — первое поле, а q/t извлекаются из той же
    структуры; для примитивного Data атрибутов нет. Так узел OPC UA остаётся
    одним на сигнал, а IEC 61850-атрибуты превращаются в StatusCode/SourceTimestamp.
    """
    quality: Optional[DecodedValue] = None
    timestamp: Optional[DecodedValue] = None

    @property
    def quality_status(self) -> Optional[int]:
        if self.quality is None:
            return None
        bits = bits_of(self.quality)
        return quality_status(bits) if bits is not None and len(bits) == QUALITY_BITS else None

    @property
    def source_time(self) -> Optional[datetime]:
        if self.timestamp is None or self.timestamp.type is not SignalType.UTC_TIME:
            return None
        return datetime.fromtimestamp(self.timestamp.value, tz=timezone.utc)


def signal_values(items: List[DecodedValue]) -> List[SignalValue]:
    """Одна запись на элемент allData; у структуры атрибуты q/t вынимаются из неё."""
    result: List[SignalValue] = []
    for index, item in enumerate(items):
        path = f"{index:02d}"
        if item.type is SignalType.STRUCTURE and item.children:
            value = item.children[0]
            rest = item.children[1:]
            quality = next((c for c in rest if c.type is SignalType.QUALITY), None)
            if quality is None:
                quality = next((c for c in rest
                                if (bits := bits_of(c)) is not None and len(bits) == QUALITY_BITS), None)
            timestamp = next((c for c in rest if c.type is SignalType.UTC_TIME), None)
            result.append(SignalValue(path, value, None, quality, timestamp))
        else:
            result.append(SignalValue(path, item))
    return result


def dynamic_name(path: str) -> str:
    return f"Data_{path}"


def opc_type_for_dynamic(value: DecodedValue) -> str:
    """Тип узла при динамическом маппинге — по фактическому значению из кадра."""
    if value.type is SignalType.BITSTRING and len(value.value) > 32:
        return "String"
    return OPC_TYPE_FOR.get(value.type, "String")


# ---------------------------------------------------------------- биты

def bits_of(value: DecodedValue) -> Optional[str]:
    """Строка бит, если элемент — BIT STRING (декодер мог принять его за Dbpos/Quality)."""
    if value.tag != TAG_BIT_STRING:
        return None
    if value.type is SignalType.DBPOS:
        return dbpos_to_bits(value.value)
    return value.value


def bits_to_uint(bits: str) -> int:
    """Бит 0 строки IEC 61850 (крайний левый) становится младшим битом числа."""
    return sum(1 << index for index, bit in enumerate(bits) if bit == "1")


def quality_status(bits: str) -> int:
    """Статус OPC UA по полю validity (биты 0–1) атрибута Quality IEC 61850-7-3."""
    validity = bits[:2]
    if validity == "00":
        return GOOD
    if validity == "11":
        return UNCERTAIN          # questionable
    return BAD                    # 01 invalid, 10 reserved


# ---------------------------------------------------------------- преобразование значения

def convert(expected: SignalType, value: DecodedValue) -> Tuple[Any, int]:
    """
    Значение для переменной с заранее известным типом (статический маппинг).
    Возвращает (значение, статус). При несовпадении типа — (None, BadTypeMismatch).
    """
    mismatch = (None, BAD_TYPE_MISMATCH)

    if expected is SignalType.BOOLEAN:
        return (value.value, GOOD) if value.tag == TAG_BOOLEAN else mismatch

    if expected in (SignalType.DBPOS, SignalType.QUALITY, SignalType.BITSTRING):
        bits = bits_of(value)
        if bits is None:
            return mismatch
        if expected is SignalType.DBPOS:
            return (int(bits, 2), GOOD) if len(bits) == 2 else mismatch
        if expected is SignalType.QUALITY:
            return (bits_to_uint(bits), GOOD) if len(bits) == 13 else mismatch
        return (bits_to_uint(bits), GOOD) if len(bits) <= 32 else mismatch

    if expected in (SignalType.INT32, SignalType.UINT32):
        if value.tag not in (TAG_INTEGER, TAG_UNSIGNED):
            return mismatch
        number = value.value
        low, high = (INT32_MIN, INT32_MAX) if expected is SignalType.INT32 else (0, UINT32_MAX)
        return (number, GOOD) if low <= number <= high else mismatch

    if expected in (SignalType.FLOAT32, SignalType.FLOAT64):
        if value.tag == TAG_FLOAT:
            return float(value.value), GOOD
        if value.tag in (TAG_INTEGER, TAG_UNSIGNED):     # некоторые ИЭУ шлют целое
            return float(value.value), GOOD
        return mismatch

    if expected is SignalType.UTC_TIME:
        if value.tag != TAG_UTC_TIME:
            return mismatch
        return datetime.fromtimestamp(value.value, tz=timezone.utc), GOOD

    if expected is SignalType.VISIBLE_STRING:
        return (value.value, GOOD) if value.tag == TAG_VISIBLE_STRING else mismatch

    # OCTET_STRING, BINARY_TIME, UNKNOWN: показываем как текст (hex)
    return str(value.plain()), GOOD


def convert_dynamic(value: DecodedValue, opc_type: str) -> Tuple[Any, int]:
    """Значение для узла, созданного динамически по первому кадру."""
    if opc_type == "String" and value.type is not SignalType.VISIBLE_STRING:
        return str(value.plain()), GOOD
    stype = next((t for t, name in OPC_TYPE_FOR.items() if name == opc_type and t is value.type), None)
    if stype is None:
        return None, BAD_TYPE_MISMATCH      # тип элемента поменялся после создания узла
    return convert(stype, value)


# ---------------------------------------------------------------- связь с Quality

def quality_links_by_name(names: List[str]) -> Dict[int, int]:
    """
    Статический DataSet: элемент «X.q» задаёт статус соседей с тем же префиксом.
    Например, Q0.Pos.q управляет статусом Q0.Pos.stVal.
    Возвращает {индекс сигнала: индекс его Quality}.
    """
    links: Dict[int, int] = {}
    for q_index, name in enumerate(names):
        if not name.endswith(".q"):
            continue
        prefix = name[:-1]                     # "Q0.Pos."
        for index, other in enumerate(names):
            if index != q_index and other.startswith(prefix) and not other.endswith(".t"):
                links[index] = q_index
    return links


def quality_links_by_structure(leaves: List[Leaf]) -> Dict[int, int]:
    """Динамический DataSet: внутри одной структуры Quality (13 бит) задаёт статус соседей."""
    links: Dict[int, int] = {}
    by_parent: Dict[str, List[int]] = {}
    for index, leaf in enumerate(leaves):
        if leaf.parent is not None:
            by_parent.setdefault(leaf.parent, []).append(index)
    for members in by_parent.values():
        quality = [i for i in members if leaves[i].value.type is SignalType.QUALITY]
        if len(quality) != 1:
            continue
        for index in members:
            if index != quality[0] and leaves[index].value.type is not SignalType.UTC_TIME:
                links[index] = quality[0]
    return links


def combine_status(own: int, quality: Optional[int]) -> int:
    """Худший из статусов: Bad > Uncertain > Good."""
    if quality is None:
        return own
    severity = lambda code: code >> 30            # 0 Good, 1 Uncertain, 2 Bad
    return own if severity(own) >= severity(quality) else quality
