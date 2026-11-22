"""
Транспорт кадров: реальная сеть через scapy, файл PCAP или память (для тестов).

scapy импортируется лениво: без него работают экспорт в PCAP, тесты и GUI
(кнопка «Отправить» тогда сообщит, что scapy не установлен).
"""
from __future__ import annotations

import platform
from dataclasses import dataclass
from typing import List, Optional, Tuple

from goose_common.goose_codec import GOOSE_ETHERTYPE, VLAN_ETHERTYPE, build_ethernet_frame
from goose_common.pcap import PcapWriter


@dataclass
class FrameSpec:
    """Всё, что нужно транспорту, чтобы собрать и отправить один кадр."""
    dst_mac: str
    src_mac: str
    payload: bytes                  # заголовок GOOSE + goosePdu
    vlan_id: Optional[int] = None   # None — без тега 802.1Q
    vlan_priority: int = 4

    def to_bytes(self) -> bytes:
        return build_ethernet_frame(self.dst_mac, self.src_mac, self.payload,
                                    self.vlan_id, self.vlan_priority)


@dataclass
class InterfaceInfo:
    name: str
    description: str
    mac: str

    def title(self) -> str:
        text = self.name
        if self.description and self.description != self.name:
            text += f" — {self.description}"
        if self.mac:
            text += f" ({self.mac.upper()})"
        return text


class TransportError(RuntimeError):
    """Ошибка открытия интерфейса или отправки; текст сразу пригоден для показа пользователю."""


def permission_hint() -> str:
    system = platform.system()
    if system == "Windows":
        return ("Установите Npcap (https://npcap.com) с опцией «WinPcap API-compatible mode» "
                "и запустите программу от имени администратора, если Npcap ставился "
                "с ограничением доступа только для администраторов.")
    if system == "Darwin":
        return ("На macOS нужен доступ к /dev/bpf*: запустите через sudo или установите "
                "ChmodBPF (идёт в комплекте с Wireshark) и перелогиньтесь.")
    return ("В Linux нужны права root или capability CAP_NET_RAW: "
            "sudo setcap cap_net_raw,cap_net_admin=eip $(readlink -f $(which python3))")


def _import_scapy():
    try:
        # scapy ленив: сам по себе scapy.config не создаёт список интерфейсов и
        # не выбирает L2-сокет. Это делает платформенный модуль scapy.arch
        # (на Windows — через Npcap). Без него conf.ifaces пуст, а conf.L2socket
        # равен None, хотя Npcap установлен и отправка через CLI работает.
        import scapy.arch  # noqa: F401
        from scapy.config import conf
        from scapy.layers.l2 import Dot1Q, Ether
        from scapy.packet import Raw
    except ImportError as exc:
        raise TransportError("Библиотека scapy не установлена: pip install scapy") from exc
    return conf, Ether, Dot1Q, Raw


def list_interfaces() -> List[InterfaceInfo]:
    """Список сетевых интерфейсов, видимых scapy (на Windows — через Npcap)."""
    _import_scapy()        # инициализирует провайдеры интерфейсов
    try:
        from scapy.interfaces import get_working_ifaces
    except ImportError:
        try:
            from scapy.arch import get_if_hwaddr, get_if_list
        except ImportError as exc:
            raise TransportError("Библиотека scapy не установлена: pip install scapy") from exc
        result = []
        for name in get_if_list():
            try:
                mac = get_if_hwaddr(name)
            except Exception:  # у части интерфейсов (lo, туннели) MAC нет
                mac = ""
            result.append(InterfaceInfo(name, name, mac))
        return result

    result = []
    for iface in get_working_ifaces():
        mac = getattr(iface, "mac", "") or ""
        result.append(InterfaceInfo(str(iface.name), str(getattr(iface, "description", "") or ""), mac))
    return result


def build_scapy_packet(spec: FrameSpec):
    """
    Кадр в виде пакета scapy. Тип 0x88B8 ставим явно: у scapy нет встроенного
    слоя GOOSE, а Wireshark распознаёт GOOSE именно по EtherType.
    """
    _conf, Ether, Dot1Q, Raw = _import_scapy()
    if spec.vlan_id is None:
        return Ether(dst=spec.dst_mac, src=spec.src_mac, type=GOOSE_ETHERTYPE) / Raw(load=spec.payload)
    return (Ether(dst=spec.dst_mac, src=spec.src_mac, type=VLAN_ETHERTYPE)
            / Dot1Q(prio=spec.vlan_priority, dei=0, vlan=spec.vlan_id, type=GOOSE_ETHERTYPE)
            / Raw(load=spec.payload))


class ScapyTransport:
    """
    Отправка в сеть. Сокет L2 открывается один раз на весь цикл:
    sendp() на каждый кадр заново открывает интерфейс и не держит интервалы в единицы мс.
    """

    def __init__(self, iface: str):
        if not iface:
            raise TransportError("Не выбран сетевой интерфейс")
        self.iface = iface
        self._socket = None

    def open(self) -> None:
        conf, *_ = _import_scapy()
        if conf.L2socket is None:
            # Так бывает на Windows без Npcap: scapy не нашёл ни одного драйвера L2
            raise TransportError(f"scapy не нашёл драйвер для сырых кадров. {permission_hint()}")
        try:
            self._socket = conf.L2socket(iface=self.iface)
        except PermissionError as exc:
            raise TransportError(f"Нет прав на сырой сокет ({exc}). {permission_hint()}") from exc
        except Exception as exc:
            # scapy сообщает об отказе в доступе не только через OSError: на macOS это
            # Scapy_Exception («Permission denied: could not open /dev/bpf0»), на Windows
            # без Npcap — разные ошибки драйвера. Любую из них показываем пользователю,
            # иначе исключение уйдёт из слота Qt и PyQt6 аварийно закроет окно.
            if "permission" in str(exc).lower():
                raise TransportError(f"Нет прав на сырой сокет ({exc}). {permission_hint()}") from exc
            raise TransportError(f"Не удалось открыть интерфейс «{self.iface}»: {exc}. "
                                 f"{permission_hint()}") from exc

    def send(self, spec: FrameSpec) -> None:
        if self._socket is None:
            self.open()
        try:
            self._socket.send(build_scapy_packet(spec))
        except Exception as exc:  # OSError, Scapy_Exception и ошибки драйвера pcap
            raise TransportError(f"Ошибка отправки через «{self.iface}»: {exc}") from exc

    def close(self) -> None:
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None


class PcapTransport:
    """
    Пишет кадры в файл PCAP вместо сети — для проверки в Wireshark без прав администратора.
    Первое открытие создаёт файл заново, повторные дописывают в конец: так одиночные
    отправки и запуски цикла из GUI складываются в один файл.
    """

    def __init__(self, path: str):
        self.path = path
        self._writer: Optional[PcapWriter] = None
        self._created = False

    def open(self) -> None:
        if self._writer is None:
            self._writer = PcapWriter(self.path, append=self._created)
            self._created = True

    def send(self, spec: FrameSpec) -> None:
        if self._writer is None:
            self.open()
        self._writer.write(spec.to_bytes())

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None


class MemoryTransport:
    """Складывает кадры в список; используется в тестах."""

    def __init__(self):
        self.frames: List[Tuple[float, bytes]] = []

    def open(self) -> None:
        pass

    def send(self, spec: FrameSpec) -> None:
        import time
        self.frames.append((time.time(), spec.to_bytes()))

    def close(self) -> None:
        pass
