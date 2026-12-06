"""Update the compact labels of GOOSE Monitor nodes on a GNS3 server."""
import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import UUID, uuid5
from xml.etree import ElementTree as ET

from live_link import RateWindow, drawing_request, frame_tal_ms
from live_link_probe import remote_run, sample


FIELDS = ("device", "experiment", "run")
READ_STATES = """import json, sys, time
states = {}
freshness = {}
timed = sys.argv[-1] == '--timed'
if timed: sys.argv.pop()
events = {b'event=STATE_ACCEPTED': states, b'event=RX_FRAME_ACCEPTED': freshness,
          b'event=SUBSCRIPTION_EXPIRED': freshness}
with open(sys.argv[1], 'rb') as log:
    size = log.seek(0, 2)
    observed_ms = time.monotonic_ns() // 1000000
    start = 0
    if len(sys.argv) > 2:
        start = max(0, size - int(sys.argv[2]))
    log.seek(max(0, start - 1))
    if start: log.readline(size - log.tell())
    while log.tell() < size:
        line = log.readline(size - log.tell())
        if not line: break
        target = events.get(line.partition(b' ')[0])
        if target is not None:
            head, separator, _ = line.partition(b' detail=')
            _, _, stream = head.partition(b' stream=')
            if separator and stream and line.endswith(b'\\n'):
                target[stream.partition(b' ')[0]] = line
lines = [line.decode('utf-8', 'replace').rstrip() for line in [*states.values(), *freshness.values()]]
print(json.dumps([observed_ms, lines] if timed else lines))
"""
RECENT_SUBSCRIPTION_LOG_BYTES = 2 * 1024 * 1024


def read_recent_subscriptions(container, log):
    return json.loads(remote_run(["docker", "exec", container, "python3", "-c", READ_STATES,
                                  str(log), str(RECENT_SUBSCRIPTION_LOG_BYTES)]))


def subscription_snapshot(container, log, *, full=False):
    args = [] if full else [str(RECENT_SUBSCRIPTION_LOG_BYTES)]
    return json.loads(remote_run(["docker", "exec", container, "python3", "-c", READ_STATES, str(log), *args, "--timed"]))


def tal_status(timing, observed_ms):
    if timing == (0, 0):  # Explicit SUBSCRIPTION_EXPIRED event.
        return "expired", None
    if timing is None or timing[1] <= 0 or timing[0] > observed_ms:
        return "waiting", None
    age = observed_ms - timing[0]
    return ("active" if age < timing[1] else "expired"), age


@dataclass
class Display:
    window: RateWindow = field(default_factory=lambda: RateWindow(5))
    run: tuple | None = None
    values: dict = field(default_factory=dict)
    streams: dict = field(default_factory=dict)


def node_options(node, root):
    environment = node.get("properties", {}).get("environment") or ""
    params = dict(
        row.strip().split("=", 1)
        for row in environment.splitlines()
        if row.strip().startswith("GOOSE_MONITOR_") and "=" in row
    )
    device = params["GOOSE_MONITOR_DEVICE"]
    tap = params["GOOSE_MONITOR_TAP"]
    profile = params.get("GOOSE_MONITOR_PROFILE", "base")
    if profile not in {"base", "multipub"}:
        raise ValueError("допустимый профиль: base или multipub")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", device) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", tap):
        raise ValueError("недопустимый ID устройства или имя TAP")
    config = json.loads((root / "generated" / profile / f"{device}.json").read_text(encoding="utf-8"))
    return SimpleNamespace(
        device=device, tap=tap, profile=profile, experiment=config["experiment"]["experiment_id"],
        log_root="/opt/goose-device/artifacts/logs", run=None, container=None,
        project=str(UUID(node["project_id"])),
    ), [item["stream_id"] for item in config["subscriptions"]]


def update_data(display, options, report, lines):
    for line in lines:
        head, _, detail = line.partition(" detail=")
        fields = dict(token.split("=", 1) for token in head.split() if "=" in token)
        if tuple(fields.get(key) for key in FIELDS) != (options.device, options.experiment, report["run"]):
            continue
        stream = fields.get("stream")
        event = fields.get("event")
        mono = fields.get("mono_ms", "")
        if event == "STATE_ACCEPTED" and fields.get("detail_truncated") == "0" and detail.startswith("{") and detail.endswith("}"):
            try:
                display.values[stream] = json.loads("[" + detail[1:-1] + "]")
            except ValueError:
                continue
        if event == "RX_FRAME_ACCEPTED" and mono.isdigit():
            tal = frame_tal_ms(detail)
            if tal is not None:
                display.streams[stream] = int(mono), tal
        elif event == "SUBSCRIPTION_EXPIRED":
            display.streams[stream] = (0, 0)


def format_card(options, streams, display, now_ms, rates):
    active = 0
    summary = []
    labels = {"kc01.commands": "КЦ", "uso01.measurements": "Изм.", "uso02.status": "Статус", "uso01.probe": "Probe"}
    for stream in streams:
        label = labels.get(stream, stream)
        supervision, _ = tal_status(display.streams.get(stream), now_ms)
        if supervision == "waiting":
            status = "ожид."
        elif supervision == "active":
            active += 1
            values = display.values.get(stream)
            status = "/".join(f"{float(v):.5g}" for v in values) if values else "принято"
        else:
            status = "истекло"
        summary.append(f"{label} {status}")
    link = f"↑{rates[0] * 1000:.1f} ↓{rates[1] * 1000:.1f} кбит/с" if rates else "скорость …"
    return [f"{options.device} · RX {active}/{len(streams)}", " · ".join(summary), link]


def render_monitor(node, root, display):
    options, streams = node_options(node, root)
    report = sample(options)
    target = (report["container"], report["run"], options.tap)
    if display.run != target:
        display.window.samples.clear()
        display.values.clear()
        display.streams.clear()
        log = Path(options.log_root) / options.experiment / options.device / f"{report['run']}.log"
        history = json.loads(remote_run(["docker", "exec", report["container"], "python3", "-c", READ_STATES, str(log)]))
        update_data(display, options, report, history)
        display.run = target
    stamp, index, rx, tx = report["sample"]
    rates = display.window.add((stamp / 1e9, index, rx, tx))
    update_data(display, options, report, report["lines"])
    return format_card(options, streams, display, report["now_ms"], rates)


def card_svg(node_id, lines):
    svg = ET.Element("svg", {"width": "415", "height": str(20 * len(lines)), "data-goose-monitor": node_id})
    body = ET.SubElement(svg, "text", {
        "font-family": "sans-serif", "font-size": "13", "fill": "#3B8BDB", "font-weight": "bold",
    })
    body.text = "\n".join(lines)
    return ET.tostring(svg, encoding="unicode")


def owned_card_id(drawing, template):
    try:
        root = ET.fromstring(drawing["svg"])
        node_id = UUID(root.get("data-goose-monitor", ""))
        if drawing["drawing_id"] == str(uuid5(UUID(template), str(node_id))):
            return str(node_id)
    except (ET.ParseError, KeyError, ValueError):
        pass
    return None


def update_project(api, project, template, root, displays):
    url = f"{api}/v2/projects/{UUID(project['project_id'])}"
    nodes = {
        str(UUID(node["node_id"])): node
        for node in drawing_request(f"{url}/nodes", "GET") if node.get("template_id") == template
    }
    drawings = {d["drawing_id"]: d for d in drawing_request(f"{url}/drawings", "GET")}
    for drawing in drawings.values():
        node_id = owned_card_id(drawing, template)
        if node_id and node_id not in nodes:
            drawing_request(f"{url}/drawings/{drawing['drawing_id']}", "DELETE")
            displays.pop(node_id, None)
    for node_id, node in nodes.items():
        drawing_id = str(uuid5(UUID(template), node_id))
        current = drawings.get(drawing_id)
        if current and owned_card_id(current, template) != node_id:
            print(f"{node['name']}: UUID карточки уже занят", flush=True)
            continue
        try:
            display = displays.setdefault(node_id, Display())
            lines = render_monitor(node, root, display)
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            displays.pop(node_id, None)
            lines = ["GOOSE Monitor · нет данных"]
            if not current or "нет данных" not in current["svg"]:
                print(f"{node['name']}: {str(getattr(exc, 'stderr', None) or exc).strip()}", flush=True)
        attributes = {
            "x": node["x"] + node["width"] + 12, "y": node["y"],
            "svg": card_svg(node_id, lines),
        }
        if current is None:
            drawing_request(f"{url}/drawings", "POST", dict(attributes, drawing_id=drawing_id, z=2, locked=True))
        elif any(current.get(key) != value for key, value in attributes.items()):
            drawing_request(f"{url}/drawings/{drawing_id}", "PUT", attributes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:80")
    parser.add_argument("--template-id", type=UUID, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    displays = {}
    while True:
        start = time.monotonic()
        try:
            for project in drawing_request(f"{args.api}/v2/projects", "GET"):
                if project.get("status") == "opened":
                    update_project(args.api, project, str(args.template_id), args.root, displays)
        except (OSError, ValueError, KeyError) as exc:
            print(f"GNS3 API: {exc}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(max(0, 1 - (time.monotonic() - start)))


if __name__ == "__main__":
    sys.exit(main())
