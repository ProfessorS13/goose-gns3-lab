"""
Конфигурация публикатора GOOSE и её хранение в JSON.

Тот же файл JSON сможет читать шлюз (часть 2): из него берутся APPID, MAC,
GoCBRef и имена сигналов DataSet, чтобы узлы OPC UA получили понятные имена.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from typing import List, Tuple

from .data_types import Signal, SignalType
from .goose_codec import is_goose_multicast, mac_to_bytes

CONFIG_VERSION = 1


@dataclass
class PublisherConfig:
    # Сеть
    iface: str = ""
    dst_mac: str = "01:0C:CD:01:00:01"
    src_mac: str = "02:00:00:00:00:01"
    vlan_enabled: bool = False
    vlan_id: int = 0
    vlan_priority: int = 4

    # Блок управления GOOSE
    appid: int = 0x0001
    gocb_ref: str = "IED1LD0/LLN0$GO$gcb01"
    dat_set: str = "IED1LD0/LLN0$DS_GOOSE1"
    go_id: str = "IED1_GOOSE1"
    conf_rev: int = 1
    simulation: bool = False
    nds_com: bool = False
    time_quality: int = 0x0A

    # Счётчики и время жизни
    st_num: int = 1
    sq_num: int = 0
    auto_numbering: bool = True       # stNum/sqNum по правилам IEC 61850-7-2
    time_allowed_to_live: int = 2000  # мс, используется при auto_ttl = False
    auto_ttl: bool = True             # TTL = 2 × интервал до следующего кадра

    # Цикл публикации
    heartbeat_ms: int = 1000          # T0 — интервал в установившемся режиме
    fast_retransmit: bool = True      # ускоренный повтор после изменения данных
    min_interval_ms: int = 4          # T1 — первый интервал после изменения


def _u32(value: int, title: str, errors: List[str], low: int = 0) -> None:
    if not low <= value <= 0xFFFFFFFF:
        errors.append(f"{title}: значение {value} вне диапазона {low}–4294967295")


def validate_config(cfg: PublisherConfig) -> Tuple[List[str], List[str]]:
    """Возвращает (ошибки, предупреждения). С ошибками отправлять нельзя, с предупреждениями — можно."""
    errors: List[str] = []
    warnings: List[str] = []

    for title, mac in (("MAC назначения", cfg.dst_mac), ("MAC источника", cfg.src_mac)):
        try:
            mac_to_bytes(mac)
        except ValueError as exc:
            errors.append(f"{title}: {exc}")
    if not errors:
        if not is_goose_multicast(cfg.dst_mac):
            warnings.append("MAC назначения вне диапазона GOOSE 01:0C:CD:01:00:00–01:0C:CD:01:01:FF")
        if mac_to_bytes(cfg.src_mac)[0] & 0x01:
            errors.append("MAC источника не может быть групповым (младший бит первого октета = 1)")

    if not 0 <= cfg.appid <= 0xFFFF:
        errors.append("APPID должен быть в диапазоне 0x0000–0xFFFF")
    elif cfg.appid > 0x3FFF:
        warnings.append("для GOOSE стандарт рекомендует APPID 0x0000–0x3FFF")

    for title, text, limit in (("GoCBRef", cfg.gocb_ref, 129), ("DatSet", cfg.dat_set, 129),
                               ("GoID", cfg.go_id, 129)):
        if title != "GoID" and not text:
            errors.append(f"{title} не может быть пустым")
        if not text.isascii():
            errors.append(f"{title}: допустимы только латинские символы ASCII")
        if len(text) > limit:
            warnings.append(f"{title} длиннее {limit} символов — устройства могут его не принять")

    if cfg.vlan_enabled and not (0 <= cfg.vlan_id <= 4095 and 0 <= cfg.vlan_priority <= 7):
        errors.append("VLAN ID должен быть 0–4095, приоритет 0–7")

    _u32(cfg.st_num, "stNum", errors)
    _u32(cfg.sq_num, "sqNum", errors)
    _u32(cfg.conf_rev, "confRev", errors)
    if cfg.st_num == 0:
        warnings.append("stNum = 0 по стандарту означает «ещё не передавалось»; обычно начинают с 1")
    if not 1 <= cfg.time_allowed_to_live <= 0x7FFFFFFF:
        errors.append("timeAllowedtoLive должен быть положительным")
    if cfg.heartbeat_ms < 1 or cfg.min_interval_ms < 1:
        errors.append("интервалы публикации должны быть не меньше 1 мс")
    elif cfg.fast_retransmit and cfg.min_interval_ms > cfg.heartbeat_ms:
        errors.append("T1 (первый интервал после изменения) не может быть больше T0")
    if not cfg.auto_ttl and cfg.time_allowed_to_live <= cfg.heartbeat_ms:
        warnings.append("TTL не больше периода T0: подписчик будет считать поток потерянным")
    return errors, warnings


def config_to_dict(cfg: PublisherConfig, signals: List[Signal]) -> dict:
    publisher = asdict(cfg)
    publisher["appid"] = f"0x{cfg.appid:04X}"   # в файле удобнее читать в hex
    return {"format": "goose-suite", "version": CONFIG_VERSION,
            "publisher": publisher, "dataset": [sig.to_dict() for sig in signals]}


def config_from_dict(raw: dict) -> Tuple[PublisherConfig, List[Signal]]:
    publisher = dict(raw.get("publisher", {}))
    if isinstance(publisher.get("appid"), str):
        publisher["appid"] = int(publisher["appid"], 0)
    known = {f.name for f in fields(PublisherConfig)}
    cfg = PublisherConfig(**{k: v for k, v in publisher.items() if k in known})
    signals = []
    for index, item in enumerate(raw.get("dataset", []), start=1):
        try:
            signals.append(Signal.from_dict(item))
        except (KeyError, ValueError) as exc:
            raise ValueError(f"DataSet, элемент {index}: {exc}") from None
    return cfg, signals


def save_config(path: str, cfg: PublisherConfig, signals: List[Signal]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(config_to_dict(cfg, signals), fh, ensure_ascii=False, indent=2)


def load_config(path: str) -> Tuple[PublisherConfig, List[Signal]]:
    with open(path, "r", encoding="utf-8") as fh:
        return config_from_dict(json.load(fh))


def demo_dataset() -> List[Signal]:
    """Набор для первого запуска: типичный выключатель плюс пара аналогов."""
    return [
        Signal("Q0.Pos.stVal", SignalType.DBPOS, "on", "Положение выключателя Q0"),
        Signal("Q0.Pos.q", SignalType.QUALITY, "0" * 13, "Качество положения"),
        Signal("PTOC1.Op.general", SignalType.BOOLEAN, False, "Срабатывание МТЗ"),
        Signal("GGIO1.Ind.mask", SignalType.BITSTRING, "00000000", "Маска дискретных входов"),
        Signal("MMXU1.TotW.mag", SignalType.FLOAT32, 12.5, "Активная мощность, МВт"),
        Signal("MMXU1.Hz.mag", SignalType.FLOAT32, 50.0, "Частота, Гц"),
        Signal("CNT1.Cnt.val", SignalType.INT32, 0, "Счётчик операций"),
    ]
