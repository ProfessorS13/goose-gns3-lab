"""Observe one OVS TAP and one goose-device run from the GNS3 host."""
import argparse
from collections import deque
from datetime import datetime
from functools import partial
from getpass import getpass
import json
import math
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import time
from urllib.request import HTTPBasicAuthHandler, HTTPPasswordMgrWithDefaultRealm, Request, build_opener, urlopen
from uuid import UUID
from xml.etree import ElementTree as ET


class RateWindow:
    def __init__(self, seconds):
        self.seconds = seconds
        self.samples = deque()

    def add(self, sample):
        now, ifindex, rx, tx = sample
        if self.samples:
            last, previous_interface, previous_rx, previous_tx = self.samples[-1]
            if now <= last or ifindex != previous_interface or rx < previous_rx or tx < previous_tx:
                self.samples.clear()
            elif now - last > self.seconds:
                self.samples.clear()
        self.samples.append(sample)
        cutoff = now - self.seconds
        while len(self.samples) > 1 and self.samples[1][0] <= cutoff:
            self.samples.popleft()
        start, _, before_rx, before_tx = self.samples[0]
        if start > cutoff:
            return None
        # Interpolate counters at the left edge using the two bracketing samples.
        next_time, _, next_rx, next_tx = self.samples[1]
        share = (cutoff - start) / (next_time - start)
        return tuple(
            ((current - baseline) - share * (following - baseline)) * 8 / self.seconds / 1e6
            for current, baseline, following in ((rx, before_rx, next_rx), (tx, before_tx, next_tx))
        )


def read_snapshot(args, experiment):
    command = ["python3", "-", args.tap, args.log_root, experiment, args.device]
    for option, value in (
        ("--container", args.container), ("--run", args.run), ("--project", args.project_id),
    ):
        if value is not None:
            command.extend([option, str(value)])
    remote = shlex.join(command)
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4"]
    if args.ssh_port is not None:
        ssh.extend(["-p", str(args.ssh_port)])
    if args.ssh_host_key_alias:
        ssh.extend(["-o", f"HostKeyAlias={args.ssh_host_key_alias}"])
    if args.identity_file is not None:
        ssh.extend(["-i", str(args.identity_file), "-o", "IdentitiesOnly=yes"])
    result = subprocess.run(
        [*ssh, "--", args.ssh_host, remote],
        input=args.probe_source, capture_output=True, encoding="utf-8", timeout=8, check=True,
    )
    report = json.loads(result.stdout)
    sampled_ns, ifindex, rx, tx = report["sample"]
    return (sampled_ns / 1e9, ifindex, rx, tx), report


def frame_tal_ms(detail):
    match = re.match(r"tal_ms=([0-9]+)(?:\s|$)", detail)
    return int(match[1]) if match else None


def subscription_rows(lines, device, experiment, run, streams, now_ms):
    statuses = {}
    stopped = False
    for line in lines:
        header, _, detail = line.partition(" detail=")
        fields = dict(item.split("=", 1) for item in header.split() if "=" in item)
        if (fields.get("device"), fields.get("experiment"), fields.get("run")) != (device, experiment, run):
            continue
        event = fields.get("event")
        if event == "DEVICE_STOPPED":
            stopped = True
        stream = fields.get("stream")
        if stream not in streams or not fields.get("mono_ms", "").isdigit():
            continue
        elapsed = now_ms - int(fields["mono_ms"])
        if elapsed < 0:
            continue
        if event == "RX_FRAME_ACCEPTED":
            tal = frame_tal_ms(detail)
            if tal is not None:
                statuses[stream] = (
                    f"кадр принят {elapsed / 1000:.1f} с назад"
                    if elapsed < tal else "TAL истёк"
                )
        elif event == "STATE_ACCEPTED":
            statuses[stream] = f"состояние принято {elapsed / 1000:.1f} с назад"
        elif event == "SUBSCRIPTION_EXPIRED":
            statuses[stream] = "подписка истекла"
        elif event in {"SUBSCRIPTION_ACTIVATED", "SUBSCRIPTION_RECOVERED"}:
            statuses[stream] = f"подписка активирована {elapsed / 1000:.1f} с назад"
    return [
        f"{stream} — {'запуск остановлен' if stopped else statuses.get(stream, 'нет подтверждения в журнале')}"
        for stream in streams
    ]


def drawing_request(url, method, data=None, *, open_url=urlopen):
    payload = json.dumps(data).encode() if data is not None else None
    request = Request(url, data=payload, method=method, headers={"Content-Type": "application/json"})
    with open_url(request, timeout=4) as response:
        if response.status == 204:
            return None
        return json.load(response)


def is_live_note(drawing):
    try:
        root = ET.fromstring(drawing.get("svg", ""))
    except ET.ParseError:
        return False
    return any(
        element.tag.rsplit("}", 1)[-1] == "text"
        and "".join(element.itertext()).lstrip().startswith("GOOSE-LIVE")
        for element in root
    )


def drawing_endpoint(api, args, request):
    projects_url = f"{api}/v2/projects"
    if args.project_name:
        projects = [p for p in request(projects_url, "GET") if p.get("name") == args.project_name]
        if len(projects) != 1:
            raise ValueError(f"ожидается ровно один проект «{args.project_name}», найдено {len(projects)}")
        drawings_url = f"{projects_url}/{UUID(projects[0]['project_id'])}/drawings"
        drawings = [d for d in request(drawings_url, "GET") if is_live_note(d)]
        if len(drawings) != 1:
            raise ValueError(f"в проекте нужна одна текстовая заметка GOOSE-LIVE, найдено {len(drawings)}")
        return f"{drawings_url}/{UUID(drawings[0]['drawing_id'])}", UUID(projects[0]["project_id"])
    endpoint = f"{projects_url}/{args.project_id}/drawings/{args.drawing_id}"
    if not is_live_note(request(endpoint, "GET")):
        raise ValueError("выбранная заметка должна начинаться с GOOSE-LIVE")
    return endpoint, args.project_id


def note_svg(lines):
    svg = ET.Element("svg", {"width": "540", "height": str(len(lines) * 22)})
    text = ET.SubElement(svg, "text", {"font-family": "monospace", "font-size": "11"})
    text.text = "\n".join(lines)
    return ET.tostring(svg, encoding="unicode")


def render(args, heading, rates, subscriptions):
    lines = ["GOOSE-LIVE · Cloud1 / OVS", f"{args.bridge} / {args.tap} · среднее за {args.window:g} с"]
    for index, label in enumerate((f"↑ {args.device} → OVS", f"↓ OVS → {args.device}")):
        metric = "нет данных"
        if rates is not None:
            rate = rates[index]
            metric = f"{rate:.3f} Мбит/с"
            if args.limit is not None:
                metric += f" · {100 * rate / args.limit:.1f} %"
        lines.append(f"{label}   {metric}")
    if args.limit is not None:
        lines.append(f"Лимит для расчёта: {args.limit:g} Мбит/с на направление")
    lines.extend([heading, *subscriptions, f"Обновлено {datetime.now().astimezone():%H:%M:%S %z}"])
    return lines


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("требуется положительное конечное число")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-host", required=True, help="user@GNS3-VM or configured SSH alias")
    parser.add_argument("--identity-file", type=Path, help="local SSH private key to use explicitly")
    parser.add_argument("--ssh-port", type=int, help="SSH port, for example 2223 on an isolated clone")
    parser.add_argument("--ssh-host-key-alias", help="already trusted name to look up in SSH known_hosts")
    parser.add_argument("--container", help="override automatic Docker container discovery")
    parser.add_argument("--config", required=True, type=Path, help="generated device JSON")
    parser.add_argument("--run", help="override discovery of the active run")
    parser.add_argument("--log-root", default="/opt/goose-device/artifacts/logs")
    parser.add_argument("--bridge", default="br-goose-smoke", help="bridge label verified during setup")
    parser.add_argument("--tap", default="tap-gu2")
    parser.add_argument("--profile-label", default=None)
    parser.add_argument("--window", type=positive, default=5)
    parser.add_argument("--interval", type=positive, default=1)
    parser.add_argument("--limit", type=positive, help="reference Mbit/s per direction")
    parser.add_argument("--gns3-api", help="GNS3 controller base URL")
    parser.add_argument("--gns3-user", help="GNS3 API username; prompt securely for the password")
    parser.add_argument("--project-name", help="find a single GOOSE-LIVE note in this project")
    parser.add_argument("--project-id", type=UUID)
    parser.add_argument("--drawing-id", type=UUID)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.ssh_port is not None and not 1 <= args.ssh_port <= 65535:
        parser.error("--ssh-port должен быть от 1 до 65535")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", args.ssh_host):
        parser.error("недопустимый SSH-адрес или псевдоним")
    for name in (args.container, args.bridge, args.tap, args.run):
        if name is not None and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
            parser.error(f"недопустимый идентификатор: {name}")
    if args.interval >= args.window:
        parser.error("--interval должен быть меньше --window")
    if args.gns3_api:
        if args.project_name and (args.project_id or args.drawing_id):
            parser.error("--project-name несовместим с указанием UUID")
        if not args.project_name and not (args.project_id and args.drawing_id):
            parser.error("укажите --project-name или оба UUID проекта и заметки")
    elif args.gns3_user or args.project_name or args.drawing_id:
        parser.error("для вывода на схему укажите --gns3-api")
    if args.gns3_api and not args.gns3_api.startswith(("http://", "https://")):
        parser.error("--gns3-api должен начинаться с http:// или https://")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        args.device = config["device"]["device_id"]
        experiment = config["experiment"]["experiment_id"]
        streams = [sub["stream_id"] for sub in config["subscriptions"]]
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", item) for item in (args.device, experiment)):
            parser.error("недопустимый ID устройства или опыта")
        root = PurePosixPath(args.log_root)
        if not root.is_absolute() or ".." in root.parts:
            parser.error("--log-root должен быть абсолютным путём Linux")
        args.probe_source = Path(__file__).with_name("live_link_probe.py").read_text(encoding="utf-8")
        heading = f"{args.device} · {args.profile_label or config['project_id']}"
        endpoint = None
        request = drawing_request
        if args.gns3_api:
            api = args.gns3_api.rstrip("/")
            if args.gns3_user:
                credentials = HTTPPasswordMgrWithDefaultRealm()
                credentials.add_password(None, f"{api}/v2/", args.gns3_user, getpass("Пароль GNS3 API: "))
                opener = build_opener(HTTPBasicAuthHandler(credentials))
                request = partial(drawing_request, open_url=opener.open)
            endpoint, args.project_id = drawing_endpoint(api, args, request)
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        parser.error(str(exc))

    window = RateWindow(args.window)
    while True:
        started = time.monotonic()
        unavailable = False
        try:
            sample, report = read_snapshot(args, experiment)
            rates = window.add(sample)
            subscriptions = subscription_rows(
                report["lines"], args.device, experiment, report["run"], streams, report["now_ms"],
            )
            subscriptions.insert(0, f"Контейнер {report['container'][:12]} · запуск {report['run']}")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
            window.samples.clear()
            rates, subscriptions = None, ["Телеметрия недоступна"]
            print(f"Ошибка чтения: {str(getattr(exc, 'stderr', None) or exc).strip()}", flush=True)
            unavailable = True
        lines = render(args, heading, rates, subscriptions)
        print("\n".join(lines), end="\n\n", flush=True)
        if endpoint:
            try:
                request(endpoint, "PUT", {"svg": note_svg(lines)})
            except (OSError, ValueError) as exc:
                print(f"GNS3: обновление заметки недоступно: {exc}", flush=True)
                unavailable = True
        if args.once:
            return int(unavailable)
        time.sleep(max(0, args.interval - (time.monotonic() - started)))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
