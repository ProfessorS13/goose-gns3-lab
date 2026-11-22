"""
Источники кадров для шлюза: живой сетевой интерфейс (scapy) или файл PCAP.

Оба источника работают в своём потоке и отдают сырые кадры Ethernet через
обратный вызов on_frame(время_приёма, байты). Разбор и фильтрация — в core.py,
передача в asyncio — в app.py (loop.call_soon_threadsafe).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from goose_common.pcap import read_pcap
from goose_sender.transport import permission_hint

log = logging.getLogger(__name__)

FrameCallback = Callable[[float, bytes], None]

# Фильтр ядра: GOOSE без VLAN и с тегом 802.1Q. Остальной трафик до Python не доходит,
# что важно на загруженной станционной шине (MMS, SV, PTP …).
BPF_GOOSE = "ether proto 0x88b8 or (vlan and ether proto 0x88b8)"


class ReceiverError(RuntimeError):
    """Ошибка источника кадров; текст пригоден для показа пользователю."""


class NetworkSource:
    """
    Приём с сетевого интерфейса через сырой сокет scapy.

    Интерфейс переводится в неразборчивый режим (promiscuous): кадры GOOSE идут на
    групповые адреса 01:0C:CD:01:xx:xx, на которые сетевая карта сама не подписана.
    """

    def __init__(self, iface: str, use_bpf: bool = True):
        if not iface:
            raise ReceiverError("Не задан сетевой интерфейс (capture.iface или --iface)")
        self.iface = iface
        self.use_bpf = use_bpf
        self._socket = None
        self._sniffer = None
        self.bpf_active = False

    def _open_socket(self):
        try:
            from scapy.config import conf
            import scapy.layers.l2  # noqa: F401  регистрирует Ether/Dot1Q для разбора
        except ImportError as exc:
            raise ReceiverError("Библиотека scapy не установлена: pip install scapy") from exc
        if conf.L2listen is None:
            raise ReceiverError(f"scapy не нашёл драйвер захвата кадров. {permission_hint()}")

        def attempt(bpf: Optional[str]):
            return conf.L2listen(iface=self.iface, filter=bpf, promisc=True)

        try:
            if self.use_bpf:
                try:
                    sock = attempt(BPF_GOOSE)
                    self.bpf_active = True
                    return sock
                except Exception as exc:
                    if "permission" in str(exc).lower() or isinstance(exc, PermissionError):
                        raise
                    # scapy компилирует фильтр через libpcap; если библиотеки нет —
                    # работаем без фильтра ядра, отбор всё равно делается по EtherType
                    log.warning("BPF-фильтр не применён (%s), отбор GOOSE будет в Python", exc)
            return attempt(None)
        except PermissionError as exc:
            raise ReceiverError(f"Нет прав на захват кадров ({exc}). {permission_hint()}") from exc
        except Exception as exc:
            if "permission" in str(exc).lower():
                raise ReceiverError(f"Нет прав на захват кадров ({exc}). {permission_hint()}") from exc
            raise ReceiverError(f"Не удалось открыть интерфейс «{self.iface}»: {exc}. "
                                f"{permission_hint()}") from exc

    def start(self, on_frame: FrameCallback) -> None:
        from scapy.sendrecv import AsyncSniffer
        self._socket = self._open_socket()

        def handle(packet) -> None:
            raw = getattr(packet, "original", None) or bytes(packet)
            on_frame(time.time(), raw)

        self._sniffer = AsyncSniffer(opened_socket=self._socket, store=False, prn=handle)
        self._sniffer.start()
        log.info("Приём GOOSE с интерфейса %s (фильтр ядра: %s)", self.iface,
                 "да" if self.bpf_active else "нет")

    @property
    def error(self) -> Optional[str]:
        """Текст ошибки, если поток захвата завершился сам."""
        sniffer = self._sniffer
        if sniffer is None:
            return None
        exc = getattr(sniffer, "exception", None)
        if exc is not None:
            return f"захват с {self.iface} остановлен: {exc}"
        if not sniffer.running:
            return f"захват с {self.iface} остановлен"
        return None

    def stop(self) -> None:
        if self._sniffer is not None:
            try:
                if self._sniffer.running:
                    self._sniffer.stop()
            except Exception as exc:  # остановка не должна мешать завершению шлюза
                log.debug("остановка сниффера: %s", exc)
            self._sniffer = None
        if self._socket is not None:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None


class PcapSource:
    """
    Проигрывание файла PCAP с исходными интервалами между кадрами.
    Нужен для проверки шлюза и SCADA без сети и без прав администратора:
    файл пишет конфигуратор (часть 1) или Wireshark.
    """

    def __init__(self, path: str, speed: float = 1.0, loop: bool = False):
        if speed <= 0:
            raise ReceiverError("скорость проигрывания должна быть больше 0")
        self.path = path
        self.speed = speed
        self.loop = loop
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[str] = None
        self.finished = False

    def start(self, on_frame: FrameCallback) -> None:
        try:
            list(zip(range(1), read_pcap(self.path)))       # проверяем файл сразу
        except (OSError, ValueError) as exc:
            raise ReceiverError(f"Не удалось открыть PCAP {self.path}: {exc}") from exc
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(on_frame,),
                                        name="goose-pcap", daemon=True)
        self._thread.start()
        log.info("Проигрывание %s (скорость ×%s%s)", self.path, self.speed,
                 ", по кругу" if self.loop else "")

    def _run(self, on_frame: FrameCallback) -> None:
        try:
            while not self._stop.is_set():
                previous: Optional[float] = None
                for stamp, frame in read_pcap(self.path):
                    if previous is not None and stamp > previous:
                        if self._stop.wait((stamp - previous) / self.speed):
                            return
                    previous = stamp
                    on_frame(time.time(), frame)
                if not self.loop:
                    break
        except Exception as exc:
            self._error = f"ошибка чтения {self.path}: {exc}"
        finally:
            self.finished = True

    @property
    def error(self) -> Optional[str]:
        return self._error

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
