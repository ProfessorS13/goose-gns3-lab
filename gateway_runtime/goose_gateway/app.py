"""
Шлюз GOOSE → OPC UA: связывает источник кадров, логику потоков и OPC UA сервер.

Потоки выполнения:
  * поток захвата (scapy AsyncSniffer или проигрыватель PCAP) получает кадр, разбирает
    его и через loop.call_soon_threadsafe кладёт в asyncio.Queue;
  * задача asyncio «consumer» берёт кадры из очереди и обновляет узлы OPC UA;
  * задача «supervisor» раз в 50 мс проверяет timeAllowedtoLive каждого потока.

Запуск:
    python run_gateway.py --config examples/example_gateway.json
    python run_gateway.py --publisher-config examples/example_config.json --pcap examples/example_goose.pcap --loop
    sudo python run_gateway.py --config examples/example_gateway.json --iface eth0
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import signal
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from goose_common.ber import BerError
from goose_common.console import setup_console
from goose_common.data_types import DBPOS_STATES, SignalType
from goose_common.goose_codec import GooseMessage, parse_ethernet_frame
from .config import (GatewayConfig, GatewayConfigError, Subscription, config_from_dict,
                     hash_password, load_gateway_config, subscription_from_publisher, validate)
from .core import Dispatcher
from .receiver import NetworkSource, PcapSource, ReceiverError

log = logging.getLogger("goose_gateway")

QUEUE_LIMIT = 10_000          # кадров в очереди; при переполнении новые отбрасываются
SUPERVISION_PERIOD = 0.05     # с, период проверки timeAllowedtoLive
STATUS_PERIOD = 5.0           # с, период вывода значений потоков в консоль


def _format_value(variable, value) -> str:
    """Значение сигнала для журнала: то же, что видно в таблице конфигуратора."""
    if value is None:
        return "—"
    expected = variable.expected
    if expected is SignalType.BOOLEAN:
        return "TRUE" if value else "FALSE"
    if expected is SignalType.DBPOS and isinstance(value, int):
        return DBPOS_STATES[value] if 0 <= value < len(DBPOS_STATES) else str(value)
    if expected is SignalType.QUALITY and isinstance(value, int):
        return format(value, "013b")
    if expected is SignalType.BITSTRING and isinstance(value, int):
        return format(value, "08b")
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _values_line(stream) -> str:
    """Список «имя=значение» последнего состояния DataSet."""
    if not stream.variables or stream.last_values is None:
        return "значения ещё не получены"
    pairs = zip(stream.variables, stream.last_values)
    return ", ".join(f"{var.name}={_format_value(var, value)}" for var, value in pairs)


class Gateway:
    def __init__(self, cfg: GatewayConfig, source, status_period: float = STATUS_PERIOD):
        from .opcua_server import GatewayServer   # asyncua нужен только здесь
        self.cfg = cfg
        self.source = source
        self.dispatcher = Dispatcher(cfg.subscriptions, cfg.auto_discover)
        self.server = GatewayServer(cfg)
        self.queue: Optional[asyncio.Queue] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.dropped = 0
        self.ready = asyncio.Event()
        self.status_period = status_period
        self._last_report: dict = {}

    # ------------------------------------------------------------ из потока захвата

    def _on_frame(self, received: float, frame: bytes) -> None:
        """Вызывается в потоке захвата. Разбор здесь, чтобы не нагружать цикл asyncio."""
        try:
            msg = parse_ethernet_frame(frame)
        except (BerError, ValueError) as exc:
            self.dispatcher.frames_bad += 1
            log.debug("битый кадр GOOSE: %s", exc)
            return
        if msg is None:               # не GOOSE (фильтр ядра не сработал или выключен)
            return
        self._loop.call_soon_threadsafe(self._enqueue, received, msg)

    def _enqueue(self, received: float, msg: GooseMessage) -> None:
        try:
            self.queue.put_nowait((received, msg))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped % 1000 == 1:
                log.warning("очередь кадров переполнена, отброшено %d", self.dropped)

    # ------------------------------------------------------------ задачи asyncio

    async def _consumer(self) -> None:
        while True:
            received, msg = await self.queue.get()
            self.dispatcher.frames_total += 1
            stream, created = self.dispatcher.find(msg)
            if stream is None:
                self.dispatcher.frames_ignored += 1
                continue
            if created:
                await self.server.add_stream(stream)
            prev_st, was_online = stream.last_st, stream.online
            update = stream.process(msg, received, self.cfg.ttl_margin_ms)
            await self.server.apply(stream, update, datetime.fromtimestamp(received, tz=timezone.utc))
            self._report(stream, update, prev_st, was_online)

    def _report(self, stream, update, prev_st, was_online) -> None:
        """Печатает в консоль первое значение, смену состояния и периодический статус."""
        name = stream.sub.name
        status = update.status
        event = None
        if update.data is not None:
            if not was_online:
                event = (f"{name}: поток на связи ({status['GoID'] or status['GoCBRef']}, "
                         f"APPID 0x{status['APPID']:04X}), значений {len(update.data)}: "
                         f"{_values_line(stream)}")
            elif prev_st is not None and status["StNum"] != prev_st:
                event = (f"{name}: новое состояние stNum={status['StNum']} "
                         f"(StateChanges={status['StateChanges']}): {_values_line(stream)}")
        if event is not None:
            log.info(event)
            self._last_report[name] = time.monotonic()
            return
        if self.status_period <= 0:
            return
        now = time.monotonic()
        if now - self._last_report.get(name, 0.0) < self.status_period:
            return
        self._last_report[name] = now
        log.info("%s: %s | stNum=%d sqNum=%d | кадров %d, пропущено %d | %s",
                 name, "онлайн" if stream.online else "нет связи",
                 status["StNum"], status["SqNum"], status["FramesReceived"],
                 status["LostFrames"], _values_line(stream))

    async def _supervisor(self) -> None:
        while True:
            await asyncio.sleep(SUPERVISION_PERIOD)
            now = time.time()
            for stream in self.dispatcher.streams:
                if stream.check_timeout(now):
                    await self.server.mark_offline(stream)
            error = self.source.error
            if error:
                raise ReceiverError(error)

    async def run(self, stop: asyncio.Event) -> None:
        self._loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        await self.server.start()
        try:
            for stream in self.dispatcher.streams:
                await self.server.add_stream(stream)
            self.source.start(self._on_frame)
            self.ready.set()
            tasks = [asyncio.create_task(self._consumer(), name="consumer"),
                     asyncio.create_task(self._supervisor(), name="supervisor"),
                     asyncio.create_task(stop.wait(), name="stop")]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if task.exception() is not None:
                    raise task.exception()
        finally:
            self.source.stop()
            await self.server.stop()
            log.info("Шлюз остановлен. Кадров GOOSE: %d, не по подпискам: %d, битых: %d",
                     self.dispatcher.frames_total, self.dispatcher.frames_ignored,
                     self.dispatcher.frames_bad)


# ---------------------------------------------------------------- командная строка

def build_config(args) -> GatewayConfig:
    if args.config:
        cfg = load_gateway_config(args.config)
    else:
        # Без файла шлюза: подписки из --publisher-config, а если их нет — автообнаружение
        cfg = config_from_dict({"auto_discover": not args.publisher_config}, ".", check=False)
    for path in args.publisher_config or []:
        cfg.subscriptions.append(subscription_from_publisher(path))
    if args.auto_discover:
        cfg.auto_discover = True
    if args.iface:
        cfg.iface = args.iface
    if args.endpoint:
        cfg.opcua.endpoint = args.endpoint
    if args.no_bpf:
        cfg.use_bpf = False
    validate(cfg)
    return cfg


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Шлюз GOOSE (IEC 61850-8-1) → OPC UA сервер")
    parser.add_argument("--config", help="конфигурация шлюза JSON (см. examples/example_gateway.json)")
    parser.add_argument("--publisher-config", action="append",
                        help="файл конфигуратора (часть 1): подписка с теми же APPID, MAC и именами "
                             "сигналов; можно указать несколько раз")
    parser.add_argument("--iface", help="сетевой интерфейс для приёма GOOSE")
    parser.add_argument("--pcap", help="проигрывать кадры из PCAP вместо приёма из сети")
    parser.add_argument("--loop", action="store_true", help="проигрывать PCAP по кругу")
    parser.add_argument("--speed", type=float, default=1.0, help="скорость проигрывания PCAP")
    parser.add_argument("--endpoint", help="адрес OPC UA, например opc.tcp://192.168.1.10:4840/goose-gateway/")
    parser.add_argument("--auto-discover", action="store_true",
                        help="создавать узлы для любых обнаруженных потоков GOOSE")
    parser.add_argument("--no-bpf", action="store_true", help="не ставить фильтр ядра (отладка)")
    parser.add_argument("--list-ifaces", action="store_true", help="показать интерфейсы и выйти")
    parser.add_argument("--hash-password", action="store_true",
                        help="выдать SHA-256 пароля для opcua.users и выйти")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--status-period", type=float, default=STATUS_PERIOD,
                        help="период вывода значений потоков в консоль, с (0 — не выводить)")
    args = parser.parse_args(argv)

    setup_console()
    logging.basicConfig(level=args.log_level,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    # asyncua очень многословен на уровне INFO
    logging.getLogger("asyncua").setLevel(max(logging.WARNING, logging.getLevelName(args.log_level)))

    if args.hash_password:
        password = getpass.getpass("Пароль: ")
        print(hash_password(password))
        return 0
    if args.list_ifaces:
        from goose_sender.transport import TransportError, list_interfaces
        try:
            for info in list_interfaces():
                print(info.title())
        except TransportError as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0

    try:
        cfg = build_config(args)
        source = (PcapSource(args.pcap, args.speed, args.loop) if args.pcap
                  else NetworkSource(cfg.iface, cfg.use_bpf))
    except (GatewayConfigError, ReceiverError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2

    async def runner() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):   # Windows: Ctrl+C придёт как KeyboardInterrupt
                pass
        await Gateway(cfg, source, status_period=args.status_period).run(stop)

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        pass
    except ReceiverError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:      # порт OPC UA занят и т. п.
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
