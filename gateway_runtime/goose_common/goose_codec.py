"""
Кодирование и разбор кадров GOOSE (IEC 61850-8-1, раздел 8.1 и приложение A).

Кадр Ethernet:
    DST MAC (6) | SRC MAC (6) | [0x8100 | TCI (2)] | 0x88B8 |
    APPID (2) | Length (2) | Reserved1 (2) | Reserved2 (2) | goosePdu

goosePdu ::= [APPLICATION 1] IMPLICIT SEQUENCE   -> тег 0x61
    [0]  gocbRef            VisibleString   0x80
    [1]  timeAllowedtoLive  INTEGER (мс)    0x81
    [2]  datSet             VisibleString   0x82
    [3]  goID               VisibleString   0x83  (необязательное)
    [4]  t                  UtcTime         0x84
    [5]  stNum              INTEGER         0x85
    [6]  sqNum              INTEGER         0x86
    [7]  simulation (test)  BOOLEAN         0x87
    [8]  confRev            INTEGER         0x88
    [9]  ndsCom             BOOLEAN         0x89
    [10] numDatSetEntries   INTEGER         0x8A
    [11] allData            SEQUENCE OF Data 0xAB

Length в заголовке считается от начала APPID до конца APDU (8 + длина goosePdu).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from .ber import (BerError, decode_boolean, decode_integer, encode_boolean,
                  encode_integer, encode_tlv, iter_tlvs, read_tlv)
from .data_types import (DecodedValue, Signal, decode_data, decode_utc_time,
                         encode_signal, encode_utc_time)

GOOSE_ETHERTYPE = 0x88B8
VLAN_ETHERTYPE = 0x8100
GOOSE_PDU_TAG = 0x61
GOOSE_HEADER_LEN = 8
MAX_ETHERNET_PAYLOAD = 1500

TAG_GOCB_REF = 0x80
TAG_TTL = 0x81
TAG_DATSET = 0x82
TAG_GOID = 0x83
TAG_T = 0x84
TAG_STNUM = 0x85
TAG_SQNUM = 0x86
TAG_SIMULATION = 0x87
TAG_CONFREV = 0x88
TAG_NDSCOM = 0x89
TAG_NUM_ENTRIES = 0x8A
TAG_ALLDATA = 0xAB

# Бит S (simulation) в Reserved1 по IEC 61850-8-1 Ed.2
RESERVED1_SIMULATION_BIT = 0x8000

# Диапазон групповых MAC-адресов, отведённый под GOOSE (IEC 61850-8-1, приложение B)
GOOSE_MCAST_FIRST = bytes.fromhex("010CCD010000")
GOOSE_MCAST_LAST = bytes.fromhex("010CCD0101FF")


@dataclass
class GoosePdu:
    gocb_ref: str
    time_allowed_to_live: int
    dat_set: str
    go_id: Optional[str]
    timestamp: float              # момент последнего изменения stNum, секунды UTC от эпохи
    st_num: int
    sq_num: int
    simulation: bool = False
    conf_rev: int = 1
    nds_com: bool = False
    time_quality: int = 0x0A      # 10 значащих бит доли секунды, часы синхронизированы


@dataclass
class GooseMessage:
    """Результат разбора кадра."""
    dst_mac: str
    src_mac: str
    vlan_id: Optional[int]
    vlan_priority: Optional[int]
    appid: int
    length: int
    reserved1: int
    reserved2: int
    pdu: GoosePdu
    num_dataset_entries: int
    data: List[DecodedValue] = field(default_factory=list)


# ---------------------------------------------------------------- MAC-адреса

def mac_to_bytes(mac: str) -> bytes:
    cleaned = mac.strip().replace("-", ":").replace(".", "")
    parts = cleaned.split(":") if ":" in cleaned else [cleaned[i:i + 2] for i in range(0, len(cleaned), 2)]
    if len(parts) != 6 or any(len(p) != 2 for p in parts):
        raise ValueError(f"некорректный MAC-адрес: «{mac}»")
    try:
        return bytes(int(p, 16) for p in parts)
    except ValueError:
        raise ValueError(f"некорректный MAC-адрес: «{mac}»") from None


def bytes_to_mac(raw: bytes) -> str:
    return ":".join(f"{b:02X}" for b in raw)


def is_goose_multicast(mac: str) -> bool:
    return GOOSE_MCAST_FIRST <= mac_to_bytes(mac) <= GOOSE_MCAST_LAST


# ---------------------------------------------------------------- кодирование

def _encode_visible_string(text: str) -> bytes:
    try:
        return text.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError(f"VisibleString допускает только ASCII: «{text}»") from None


def encode_goose_pdu(pdu: GoosePdu, signals: Sequence[Signal]) -> bytes:
    """Собирает goosePdu (тег 0x61) со всеми полями в порядке, заданном стандартом."""
    all_data = b"".join(encode_signal(sig) for sig in signals)
    body = b"".join([
        encode_tlv(TAG_GOCB_REF, _encode_visible_string(pdu.gocb_ref)),
        encode_tlv(TAG_TTL, encode_integer(pdu.time_allowed_to_live)),
        encode_tlv(TAG_DATSET, _encode_visible_string(pdu.dat_set)),
        encode_tlv(TAG_GOID, _encode_visible_string(pdu.go_id)) if pdu.go_id else b"",
        encode_tlv(TAG_T, encode_utc_time(pdu.timestamp, pdu.time_quality)),
        encode_tlv(TAG_STNUM, encode_integer(pdu.st_num)),
        encode_tlv(TAG_SQNUM, encode_integer(pdu.sq_num)),
        encode_tlv(TAG_SIMULATION, encode_boolean(pdu.simulation)),
        encode_tlv(TAG_CONFREV, encode_integer(pdu.conf_rev)),
        encode_tlv(TAG_NDSCOM, encode_boolean(pdu.nds_com)),
        encode_tlv(TAG_NUM_ENTRIES, encode_integer(len(signals))),
        encode_tlv(TAG_ALLDATA, all_data),
    ])
    return encode_tlv(GOOSE_PDU_TAG, body)


def build_goose_payload(appid: int, pdu_bytes: bytes, simulation: bool = False) -> bytes:
    """Заголовок GOOSE (APPID, Length, Reserved1/2) + goosePdu — всё, что идёт после EtherType."""
    if not 0 <= appid <= 0xFFFF:
        raise ValueError(f"APPID вне диапазона 0x0000–0xFFFF: {appid}")
    length = GOOSE_HEADER_LEN + len(pdu_bytes)
    if length > MAX_ETHERNET_PAYLOAD:
        raise ValueError(f"кадр GOOSE занимает {length} байт, а в Ethernet помещается "
                         f"{MAX_ETHERNET_PAYLOAD}: уменьшите DataSet")
    reserved1 = RESERVED1_SIMULATION_BIT if simulation else 0
    return struct.pack(">HHHH", appid, length, reserved1, 0) + pdu_bytes


def build_ethernet_frame(dst_mac: str, src_mac: str, payload: bytes,
                         vlan_id: Optional[int] = None, vlan_priority: int = 4) -> bytes:
    """
    Кадр Ethernet без FCS. Используется для записи в PCAP и в тестах;
    в сеть кадр отправляет scapy (см. goose_sender.transport).
    """
    header = mac_to_bytes(dst_mac) + mac_to_bytes(src_mac)
    if vlan_id is not None:
        if not 0 <= vlan_id <= 4095 or not 0 <= vlan_priority <= 7:
            raise ValueError("VLAN ID должен быть 0–4095, приоритет 0–7")
        tci = (vlan_priority << 13) | vlan_id
        header += struct.pack(">HH", VLAN_ETHERTYPE, tci)
    return header + struct.pack(">H", GOOSE_ETHERTYPE) + payload


# ---------------------------------------------------------------- разбор

def parse_goose_payload(payload: bytes):
    """
    Разбирает всё, что следует за EtherType 0x88B8.
    Возвращает (appid, length, reserved1, reserved2, pdu, num_entries, data).
    """
    if len(payload) < GOOSE_HEADER_LEN:
        raise BerError("кадр короче заголовка GOOSE")
    appid, length, reserved1, reserved2 = struct.unpack(">HHHH", payload[:GOOSE_HEADER_LEN])
    if length < GOOSE_HEADER_LEN or length > len(payload):
        raise BerError(f"поле Length={length} не согласуется с размером кадра {len(payload)}")
    apdu = payload[GOOSE_HEADER_LEN:length]

    tag, start, end = read_tlv(apdu, 0)
    if tag != GOOSE_PDU_TAG:
        raise BerError(f"ожидался goosePdu (0x61), получен тег 0x{tag:02X}")

    fields = {}
    for field_tag, content in iter_tlvs(apdu[start:end]):
        fields[field_tag] = content

    missing = [name for name, t in (("gocbRef", TAG_GOCB_REF), ("timeAllowedtoLive", TAG_TTL),
                                    ("datSet", TAG_DATSET), ("t", TAG_T), ("stNum", TAG_STNUM),
                                    ("sqNum", TAG_SQNUM), ("allData", TAG_ALLDATA)) if t not in fields]
    if missing:
        raise BerError("в goosePdu нет обязательных полей: " + ", ".join(missing))

    timestamp, time_quality = decode_utc_time(fields[TAG_T])
    pdu = GoosePdu(
        gocb_ref=fields[TAG_GOCB_REF].decode("ascii", "replace"),
        time_allowed_to_live=decode_integer(fields[TAG_TTL]),
        dat_set=fields[TAG_DATSET].decode("ascii", "replace"),
        go_id=fields[TAG_GOID].decode("ascii", "replace") if TAG_GOID in fields else None,
        timestamp=timestamp,
        st_num=decode_integer(fields[TAG_STNUM], signed=False),
        sq_num=decode_integer(fields[TAG_SQNUM], signed=False),
        simulation=decode_boolean(fields[TAG_SIMULATION]) if TAG_SIMULATION in fields else False,
        conf_rev=decode_integer(fields[TAG_CONFREV], signed=False) if TAG_CONFREV in fields else 0,
        nds_com=decode_boolean(fields[TAG_NDSCOM]) if TAG_NDSCOM in fields else False,
        time_quality=time_quality,
    )
    data = [decode_data(data_tag, content) for data_tag, content in iter_tlvs(fields[TAG_ALLDATA])]
    num_entries = decode_integer(fields[TAG_NUM_ENTRIES]) if TAG_NUM_ENTRIES in fields else len(data)
    return appid, length, reserved1, reserved2, pdu, num_entries, data


def parse_ethernet_frame(frame: bytes) -> Optional[GooseMessage]:
    """Разбор кадра Ethernet. Для не-GOOSE кадров возвращает None, для битых GOOSE — BerError."""
    if len(frame) < 14:
        return None
    dst, src = frame[0:6], frame[6:12]
    ethertype = struct.unpack(">H", frame[12:14])[0]
    offset = 14
    vlan_id = vlan_priority = None
    if ethertype == VLAN_ETHERTYPE:
        if len(frame) < 18:
            return None
        tci, ethertype = struct.unpack(">HH", frame[14:18])
        vlan_priority, vlan_id = tci >> 13, tci & 0x0FFF
        offset = 18
    if ethertype != GOOSE_ETHERTYPE:
        return None
    appid, length, reserved1, reserved2, pdu, num_entries, data = parse_goose_payload(frame[offset:])
    return GooseMessage(bytes_to_mac(dst), bytes_to_mac(src), vlan_id, vlan_priority,
                        appid, length, reserved1, reserved2, pdu, num_entries, data)
