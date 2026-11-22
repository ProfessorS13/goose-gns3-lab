"""
Логика шлюза без сети и без OPC UA: отбор кадров по подпискам, учёт stNum/sqNum,
контроль timeAllowedtoLive и подготовка значений для узлов OPC UA.

Сервер (opcua_server.py) только применяет то, что вернул StreamState.process().
Благодаря этому вся логика проверяется тестами на готовых кадрах.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from goose_common.data_types import SignalType
from goose_common.goose_codec import GooseMessage
from .config import Subscription, safe_node_name
from .mapping import (BAD_CONFIGURATION_ERROR, GOOD, OPC_TYPE_FOR, Leaf, SignalValue,
                      bits_of, combine_status, convert, convert_dynamic, dynamic_name, flatten,
                      opc_type_for_dynamic, quality_links_by_name,
                      quality_links_by_structure, quality_status, signal_values)

log = logging.getLogger(__name__)

# Переменные папки Status каждого потока: (имя, тип OPC UA, описание)
STATUS_VARIABLES: List[Tuple[str, str, str]] = [
    ("Online", "Boolean", "Поток принимается: кадр пришёл в пределах timeAllowedtoLive"),
    ("StNum", "UInt32", "stNum последнего кадра"),
    ("SqNum", "UInt32", "sqNum последнего кадра"),
    ("ConfRev", "UInt32", "confRev последнего кадра"),
    ("TimeAllowedToLive", "UInt32", "timeAllowedtoLive последнего кадра, мс"),
    ("Simulation", "Boolean", "Флаг simulation/test в кадре"),
    ("NdsCom", "Boolean", "Флаг ndsCom (публикатор требует донастройки)"),
    ("NumDatSetEntries", "UInt32", "Число элементов DataSet в кадре"),
    ("EventTime", "DateTime", "Метка t: момент последнего изменения данных (stNum)"),
    ("LastFrameTime", "DateTime", "Время приёма последнего кадра шлюзом"),
    ("FramesReceived", "UInt32", "Принято кадров этого потока"),
    ("LostFrames", "UInt32", "Пропущено кадров (разрывы в sqNum)"),
    ("StateChanges", "UInt32", "Сколько раз сменился stNum"),
    ("GoCBRef", "String", "gocbRef из кадра"),
    ("DatSet", "String", "datSet из кадра"),
    ("GoID", "String", "goID из кадра"),
    ("APPID", "UInt16", "APPID из заголовка"),
    ("SrcMAC", "String", "MAC-адрес источника"),
    ("LastError", "String", "Последнее несоответствие конфигурации (confRev, состав DataSet, типы)"),
]


@dataclass
class VariableSpec:
    name: str
    opc_type: str
    description: str = ""
    expected: Optional[SignalType] = None     # None — узел создан динамически


@dataclass
class StreamUpdate:
    new_layout: bool                                     # нужно создать узлы DataSet
    data: Optional[List[Tuple[Any, int]]]                # (значение, статус) или None — без изменений
    source_time: datetime                                # метка t кадра
    status: Dict[str, Any] = field(default_factory=dict)
    source_times: Optional[List[Optional[datetime]]] = None  # t каждого сигнала из его атрибута


def _utc(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


def _u32(value: int) -> int:
    return max(0, min(int(value), 0xFFFFFFFF))


class StreamState:
    """Состояние одного потока GOOSE (одной подписки)."""

    def __init__(self, sub: Subscription):
        self.sub = sub
        self.variables: Optional[List[VariableSpec]] = None
        self.quality_links: Dict[int, int] = {}
        if sub.dataset is not None:
            self.variables = [VariableSpec(e.name, OPC_TYPE_FOR[e.type], e.description, e.type)
                              for e in sub.dataset]
            self.quality_links = quality_links_by_name([e.name for e in sub.dataset])

        self.online = False
        self.deadline: Optional[float] = None
        self.last_st: Optional[int] = None
        self.last_sq: Optional[int] = None
        self.frames = 0
        self.lost = 0
        self.state_changes = 0
        self.last_error = ""
        self.last_values: Optional[List[Any]] = None    # для журнала шлюза

    # ------------------------------------------------------------ разбор кадра

    def _build_dynamic_layout(self, leaves: List[Leaf]) -> None:
        self.variables = [VariableSpec(dynamic_name(leaf.path), opc_type_for_dynamic(leaf.value),
                                       f"Элемент allData {leaf.path}, {leaf.value.type.value}")
                          for leaf in leaves]
        self.quality_links = quality_links_by_structure(leaves)

    def _values(self, leaves: List[Leaf], config_error: bool) -> List[Tuple[Any, int]]:
        assert self.variables is not None
        result: List[Tuple[Any, int]] = []
        for index, var in enumerate(self.variables):
            if index >= len(leaves):
                result.append((None, BAD_CONFIGURATION_ERROR))
                continue
            leaf = leaves[index].value
            value, status = (convert(var.expected, leaf) if var.expected is not None
                             else convert_dynamic(leaf, var.opc_type))
            if config_error and status == GOOD:
                status = BAD_CONFIGURATION_ERROR
            q_index = self.quality_links.get(index)
            if q_index is not None and q_index < len(leaves):
                bits = bits_of(leaves[q_index].value)
                if bits is not None and len(bits) == 13:
                    status = combine_status(status, quality_status(bits))
            if isinstance(leaves[index], SignalValue):
                status = combine_status(status, leaves[index].quality_status)
            result.append((value, status))
        return result

    def _check_config(self, msg: GooseMessage, leaves: List[Leaf]) -> List[str]:
        problems = []
        assert self.variables is not None
        if self.sub.conf_rev is not None and msg.pdu.conf_rev != self.sub.conf_rev:
            problems.append(f"confRev {msg.pdu.conf_rev}, ожидался {self.sub.conf_rev}")
        if len(leaves) != len(self.variables):
            problems.append(f"в кадре {len(leaves)} значений, в конфигурации {len(self.variables)}")
        return problems

    def process(self, msg: GooseMessage, now: float, ttl_margin_ms: int = 0) -> StreamUpdate:
        pdu = msg.pdu
        leaves = (signal_values(msg.data) if self.sub.collapse_structures
                  else flatten(msg.data))
        new_layout = False
        if self.variables is None:
            self._build_dynamic_layout(leaves)
            new_layout = True
            log.info("%s: создано %d узлов по первому кадру", self.sub.name, len(leaves))

        problems = self._check_config(msg, leaves)
        error_text = "; ".join(problems)
        if error_text != self.last_error and error_text:
            log.warning("%s: %s", self.sub.name, error_text)

        # Пропуски по sqNum внутри одного состояния
        if self.last_st == pdu.st_num and self.last_sq is not None and pdu.sq_num > self.last_sq + 1:
            self.lost += pdu.sq_num - self.last_sq - 1
        state_changed = pdu.st_num != self.last_st
        if state_changed and self.last_st is not None:
            self.state_changes += 1

        # Значения переписываем при новом состоянии, после восстановления связи и
        # при смене ошибок конфигурации; повторы (sqNum+1) меняют только Status
        write_data = (state_changed or not self.online or new_layout
                      or error_text != self.last_error)
        # Другой confRev — другой состав DataSet: значениям нельзя доверять
        conf_mismatch = self.sub.conf_rev is not None and pdu.conf_rev != self.sub.conf_rev
        data = self._values(leaves, config_error=conf_mismatch) if write_data else None
        if data is not None:
            self.last_values = [value for value, _status in data]

        self.last_error = error_text
        self.last_st, self.last_sq = pdu.st_num, pdu.sq_num
        self.frames += 1
        self.online = True
        self.deadline = now + (pdu.time_allowed_to_live + ttl_margin_ms) / 1000.0

        status = {
            "Online": True,
            "StNum": _u32(pdu.st_num), "SqNum": _u32(pdu.sq_num), "ConfRev": _u32(pdu.conf_rev),
            "TimeAllowedToLive": _u32(pdu.time_allowed_to_live),
            "Simulation": bool(pdu.simulation), "NdsCom": bool(pdu.nds_com),
            "NumDatSetEntries": _u32(msg.num_dataset_entries),
            "EventTime": _utc(pdu.timestamp), "LastFrameTime": _utc(now),
            "FramesReceived": _u32(self.frames), "LostFrames": _u32(self.lost),
            "StateChanges": _u32(self.state_changes),
            "GoCBRef": pdu.gocb_ref, "DatSet": pdu.dat_set, "GoID": pdu.go_id or "",
            "APPID": msg.appid, "SrcMAC": msg.src_mac, "LastError": error_text,
        }
        return StreamUpdate(new_layout, data, _utc(pdu.timestamp), status,
                            source_times=[leaf.source_time for leaf in leaves]
                            if leaves and isinstance(leaves[0], SignalValue) else None)

    def check_timeout(self, now: float) -> bool:
        """True, если поток только что потерян: за timeAllowedtoLive не пришло ни одного кадра."""
        if self.online and self.deadline is not None and now > self.deadline:
            self.online = False
            log.warning("%s: нет кадров дольше timeAllowedtoLive — связь потеряна", self.sub.name)
            return True
        return False


class Dispatcher:
    """Отбор кадров по подпискам и автообнаружение новых потоков."""

    def __init__(self, subscriptions: List[Subscription], auto_discover: bool = False):
        self.streams: List[StreamState] = [StreamState(sub) for sub in subscriptions]
        self.auto_discover = auto_discover
        self.frames_total = 0
        self.frames_ignored = 0
        self.frames_bad = 0

    def find(self, msg: GooseMessage) -> Tuple[Optional[StreamState], bool]:
        """Возвращает (поток, создан_ли_только_что). None — кадр не наш."""
        for stream in self.streams:
            if stream.sub.matches(msg.appid, msg.src_mac, msg.dst_mac, msg.pdu.gocb_ref):
                return stream, False
        if not self.auto_discover:
            return None, False
        base = safe_node_name(msg.pdu.go_id or msg.pdu.gocb_ref)
        names = {s.sub.name for s in self.streams}
        name, suffix = base, 2
        while name in names:
            name, suffix = f"{base}_{suffix}", suffix + 1
        sub = Subscription(name=name, appid=msg.appid, src_mac=msg.src_mac,
                           gocb_ref=msg.pdu.gocb_ref, collapse_structures=True,
                           description=f"Обнаружен автоматически: {msg.pdu.gocb_ref}")
        stream = StreamState(sub)
        self.streams.append(stream)
        log.info("Новый поток GOOSE: %s (APPID 0x%04X, %s)", name, msg.appid, msg.src_mac)
        return stream, True
