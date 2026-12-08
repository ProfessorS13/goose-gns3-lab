"""Open a verified GOOSE run in a local, read-only web application."""

import argparse
from collections import Counter, OrderedDict
from contextlib import ExitStack
from functools import lru_cache
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import cos, isfinite, sin, tau
from pathlib import Path
import re
import shutil
from threading import Lock
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser
from zipfile import BadZipFile

from lab_metrics import VM_RESOURCES
from dataset_summary import ASDR_METHOD
from mandatory_checks import TAP_METHOD, mandatory_checks

from scenario_delivery import (FORMAT, MANUAL_JOURNAL, TT6_METHOD, WAIT_MS, attachments, compare_reports, delivery,
                               device_observations, link_utilization, offset, open_archive, optional_snapshot,
                               read_json, read_manual_actions)


PAGES = {"/": "Обзор", "/network": "Схема", "/devices": "Устройства", "/flows": "Потоки",
         "/frames": "Кадры пары", "/timing": "Тайминг сценария", "/changes": "Изменения"}
STYLE = Path(__file__).resolve().parents[1] / "assets/offline-review.css"
PAGE_SIZE = 100


def h(value):
    return escape(str(value), quote=True)


def milliseconds(ns):
    whole, fraction = divmod(ns, 1_000_000)
    return f"{whole}.{fraction:06d}".rstrip("0").rstrip(".")


def number(value):
    return "—" if value is None else f"{value:.3f}".rstrip("0").rstrip(".")


def delivery_share(count, eligible, ratio):
    if count is None or not eligible or ratio is None:
        return "—"
    return f"{count} / {eligible} · {number(100 * ratio)}%"


def asdr_text(metric):
    if not metric or not metric.get("eligible"):
        labels = {"not_applicable": "Не применимо", "no_subscribers": "Нет подписчиков",
                  "no_tx": "Нет пригодных TX", "no_events": "Нет изменений"}
        return labels.get((metric or {}).get("status"), "Не подтверждено")
    on_time, total = metric.get("on_time"), metric["eligible"]
    ratio = metric.get("on_time_ratio")
    result = [delivery_share(on_time, total, ratio) if ratio is not None else f"{on_time} / {total}"]
    if metric.get("failed") is not None:
        result.append(f"вне срока {metric['failed']}")
    if metric.get("unknown"):
        result.append(f"не подтверждено {metric['unknown']}")
    if metric.get("status") in ("partial", "unverified"):
        result.append("неполная выборка")
    if ratio is None and (lower := metric.get("lower_ratio")) is not None and (upper := metric.get("upper_ratio")) is not None:
        result.append(f"в наблюдаемой выборке {number(100 * lower)}–{number(100 * upper)}%")
    return " · ".join(result)


def link(path, query, caption, **overrides):
    href = path + "?" + urlencode(query | overrides)
    return f'<a href="{h(href)}">{h(caption)}</a>'


def table(headers, rows):
    heading = "".join(f"<th scope=\"col\">{h(label)}</th>" for label in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="table-scroll"><table><thead><tr>{heading}</tr></thead><tbody>{body}</tbody></table></div>'


def flow_name(row):
    return f'{row["stream"]} · версия {row["epoch"]}' if "epoch" in row else row["stream"]


def timeline(row, start, end):
    bins = [[0, 0, 0] for _ in range(48)]
    for frame in row["frames"]:
        tx, rx = frame["tx_ns"], frame["rx_ns"]
        index = (tx - start) * len(bins) // (end - start)
        if 0 <= index < len(bins):
            outcome = 2 if rx is None else int(rx - tx > WAIT_MS * 1_000_000)
            bins[index][outcome] += 1
    peak = max(map(sum, bins))
    if not peak:
        return ""
    bars = []
    for i, counts in enumerate(bins):
        y = 90
        for outcome, count in enumerate(counts):
            height = 80 * count / peak
            y -= height
            if count:
                bars.append(f'<rect class="outcome-{outcome}" x="{i*15}" y="{y:.3f}" width="13" height="{height:.3f}"/>')
    return ('<h2>Отправки по времени</h2><svg class="timeline" viewBox="0 0 720 100" role="img"'
            ' aria-label="Число отправок в последовательных частях интервала">' + "".join(bars) +
            '</svg><div class="time-labels"><span>t1</span><span>t2</span></div>'
            '<p class="muted">Высота столбца показывает число отправок. Бирюзовый — в срок, '
            'жёлтый — поздно, серый — приём не зафиксирован.</p>')


def topology(folder, project, optional):
    if optional or (folder / "topology.json").exists():
        doc = read_json(optional or folder / "topology.json")
        if doc.get("project_id") != project:
            raise ValueError("Схема относится к другому проекту GNS3.")
        data = doc.get("topology", doc)
        nodes = data["nodes"]
        edges = []
        for row in data["links"]:
            ends = [item["node_id"] for item in row["nodes"]]
            if len(ends) == 2:
                edges.append((ends[0], ends[1], row.get("tap") or ""))
        return nodes, edges, "Снимок топологии GNS3" if not optional else "Указанный файл схемы GNS3"
    devices = read_json(folder / "devices.json")
    configs = {node: read_json(folder / f"{node}.config.json") for node in devices}
    attached, _ = attachments(devices, configs, read_json(folder / "clock-before.json"),
                              read_json(folder / "clock-after.json"))
    ovs = read_json(folder / "ovs.json") if (folder / "ovs.json").exists() else {}
    bridge = ovs.get("bridge", {}).get("name", "OVS")
    nodes = [{"node_id": "_ovs", "name": bridge, "node_type": "cloud"}]
    nodes.extend({"node_id": node, "name": row["name"], "node_type": "docker"} for node, row in devices.items())
    edges = [("_ovs", item.node, item.tap) for item in attached.values()]
    return nodes, edges, "Схема восстановлена по привязкам устройств к TAP. Координаты и остальные линии в архиве отсутствуют."


def diagram(nodes, edges, pair):
    points = {}
    if nodes and all(type(n.get(k)) in (int, float) and isfinite(n[k]) and abs(n[k]) < 1e9
                     for n in nodes for k in ("x", "y")):
        x0, x1 = min(n["x"] for n in nodes), max(n["x"] for n in nodes)
        y0, y1 = min(n["y"] for n in nodes), max(n["y"] for n in nodes)
        scale = min(650 / max(1, x1 - x0), 290 / max(1, y1 - y0))
        points = {n["node_id"]: (420 + (n["x"] - (x0+x1)/2)*scale, 210 + (n["y"] - (y0+y1)/2)*scale)
                  for n in nodes}
    elif nodes:
        hub = next((node for node in nodes if node["node_type"] == "cloud"), None)
        spokes = [n for n in nodes if n is not hub]
        if hub:
            points[hub["node_id"]] = (420, 210)
        for i, n in enumerate(spokes):
            angle = tau * i / len(spokes) - tau / 4
            points[n["node_id"]] = (420 + 300*cos(angle), 210 + 145*sin(angle))
    selected = {pair["publisher"], pair["subscriber"]} if pair else set()
    hot = {n["node_id"] for n in nodes if n["name"] in selected}
    taps = {pair["source_tap"], pair["target_tap"]} if pair else set()
    lines = []
    for a, b, tap in edges:
        if a not in points or b not in points:
            continue
        x, y = points[a]
        u, v = points[b]
        active = tap in taps or (not tap and (a in hot or b in hot))
        lines.append(f'<line class="{"active" if active else ""}" x1="{x:.2f}" y1="{y:.2f}" x2="{u:.2f}" y2="{v:.2f}"/>'
                     f'<text class="tap" x="{(x+u)/2:.2f}" y="{(y+v)/2-7:.2f}">{h(tap)}</text>')
    for node in nodes:
        x, y = points[node["node_id"]]
        switch = node["node_type"] in {"cloud", "ethernet_switch"}
        lines.append(f'<g class="node{" switch" if switch else ""}{" active" if node["node_id"] in hot else ""}"'
                     f' transform="translate({x:.2f} {y:.2f})"><title>{h(node["name"])}</title>'
                     f'<rect x="-73" y="-23" width="146" height="46" rx="5"/>'
                     f'<text y="5">{h(node["name"][:22])}</text></g>')
    return '<svg class="network" viewBox="0 0 840 420" role="img" aria-label="Граф сети">' + "".join(lines) + '</svg>'


class Review:
    def __init__(self, folder, manifest, hashes, manifest_digest, optional_topology, *, use_saved_summary=False):
        self.folder, self.manifest, self.hashes = folder, manifest, hashes
        self.manifest_digest = manifest_digest
        self.decoded = {}
        self.manual = manifest.get("mode") == "manual"
        self.actions = read_manual_actions(folder / MANUAL_JOURNAL)
        self.vm_resources = read_json(folder / VM_RESOURCES) if (folder / VM_RESOURCES).is_file() else None
        self.summary = (self.verified_summary() if use_saved_summary else None) or self.calculate(None)
        initial = self.summary
        bounds = initial.get("capture_window_ns")
        self.verified_window = bounds is not None
        if not bounds and self.manual and manifest.get("capture_start_ns"):
            start = manifest["capture_start_ns"]
            bounds = (start, max([start, *(row["reported_ns"] for row in self.actions or ())]) + 1)
        if not bounds or not (self.manual or initial["pairs"] or initial.get("devices") or initial.get("active_window_error")):
            raise ValueError(initial.get("reason", "В архиве нет данных для разбора."))
        self.start, self.end = bounds
        self.active_window = initial.get("active_window_ns")
        self.nodes, self.edges, self.topology_note = topology(folder, manifest["project"], optional_topology)
        self.pairs = {item["id"]: item for item in initial["pairs"]}
        self.devices = {item["id"]: item["name"] for item in initial.get("devices", ())}

    def verified_summary(self):
        if "delivery.json" not in self.hashes:
            return None
        report = read_json(self.folder / "delivery.json")
        if (report.get("format") != FORMAT or report.get("tap_method") != TAP_METHOD or report.get("run") != self.manifest["id"]
                or report.get("status") not in {"available", "partial"}
                or report.get("network_wait_ms") != WAIT_MS or report.get("application_wait_ms") != WAIT_MS
                or not report.get("capture_window_ns") or not report.get("devices")
                or not report.get("pairs") or not self.hashes.get("capture.pcapng")
                or (report.get("asdr") or {}).get("method") != ASDR_METHOD
                or any((pair.get("tap_delivery") or {}).get("quality_ok")
                       and "rx_followup_min_ms" not in pair["tap_delivery"] for pair in report["pairs"])
                or ("timing.json" in self.hashes and report.get("tt6_method") != TT6_METHOD)
                or report.get("pcapng_sha256") != self.hashes["capture.pcapng"]):
            return None
        try:
            timing = read_json(self.folder / "timing.json") if "timing.json" in self.hashes else None
        except (OSError, ValueError):
            return None
        if timing is not None and not isinstance(timing, dict):
            return None
        if "link_utilization" not in report:
            counters = optional_snapshot(self.folder / "tap-counters.json")
            report["link_utilization"] = link_utilization(self.folder, counters, report["pairs"])
        return {**report, "mandatory_checks": mandatory_checks(timing, report),
                "project": self.manifest["project"], "manifest_sha256": self.manifest_digest}

    def selected_report(self, first=None, last=None):
        selection = (self.start + first, self.start + last) if self.verified_window and first is not None else None
        result = self.calculate(selection)
        return {**result, "pairs": [{k: v for k, v in pair.items() if k != "frames"} for pair in result["pairs"]]}

    def comparison_summary(self, report):
        def configuration(name):
            found = self.folder / name
            return read_json(found).get("config") if found.is_file() else None

        qos_path = self.folder / "qos-before.json"
        qos = read_json(qos_path) if qos_path.is_file() else {}
        traffic = self.folder / "traffic.jsonl"
        offered = None
        if traffic.is_file() and (events := read_manual_actions(traffic)):
            last = events[-1]
            if last.get("event") == "finished" and last["elapsed_s"] > 0:
                offered = last["bytes"] * 8 / last["elapsed_s"] / 1000
        return {"id": self.manifest["id"], "mode": self.manifest.get("mode"),
                "name": self.manifest.get("scenario"), "result": self.manifest.get("status"),
                "status": report["status"], "reason": report.get("reason") or self.manifest.get("error"),
                "duration_ms": milliseconds(self.end - self.start) if self.verified_window else None,
                "configs": {name.split(".", 1)[0]: digest for name, digest in self.hashes.items()
                            if name.endswith(".config.json") and name.count(".") == 2},
                "ovs": configuration("ovs.json"), "qos": qos.get("config"), "qos_ports": qos.get("port_configs"),
                "traffic": self.manifest.get("traffic"), "offered_kbps": offered}

    @lru_cache(maxsize=4)
    def calculate(self, selection):
        result = delivery(self.folder, self.manifest["id"], input_hashes=self.hashes, selection_ns=selection,
                          decoded_cache=self.decoded, include_frames=True)
        result.update(project=self.manifest["project"], manifest_sha256=self.manifest_digest)
        return result

    def render(self, path, params, *, embedded=False):
        first, last = (params.get(key, "") for key in ("t1", "t2"))
        default_end = self.active_window[1] if self.active_window else self.end
        start = offset(first or "0")
        end = offset(last or milliseconds(default_end - self.start))
        if not 0 <= start < end <= self.end - self.start:
            raise ValueError("Требуется t1 < t2 в пределах длительности захвата.")
        interval_selected = bool(first or last)
        partial_default = bool(interval_selected and self.summary.get("active_window_error"))
        query = {"t1": milliseconds(start), "t2": milliseconds(end)} if interval_selected else {}
        flow = params.get("flow", "")
        if flow:
            if flow not in self.pairs and not partial_default:
                raise ValueError("Поток отсутствует в архиве.")
            query["flow"] = flow
        if device := params.get("device"):
            if device not in self.devices and not partial_default:
                raise ValueError("Устройство отсутствует в архиве.")
            query["device"] = device
        if path == "/changes":
            result = self.changes_table(self.start + start, self.start + end, query, params.get("page", "1"))
            return (self.section if embedded else self.document)(path, query, result)
        needs_frames = path in ("/frames", "/timing") or (path == "/" and bool(flow)) or (path == "/devices" and bool(device))
        if interval_selected:
            report = self.calculate((self.start + start, self.start + end))
        else:
            report = self.calculate(None) if needs_frames else self.summary
        rows = [row for row in report["pairs"] if not flow or flow == row["id"]]
        if partial_default and flow and not rows:
            raise ValueError("Поток отсутствует в выбранном интервале.")
        selected = rows[0] if len(rows) == 1 else None
        if path == "/network":
            view = f'<p class="muted">{h(self.topology_note)}</p>' + diagram(self.nodes, self.edges, selected)
            if selected:
                direction = f'{selected["stream"]} · {selected["publisher"]} → {selected["subscriber"]}'
                view += f'<p>{h(direction)} · {link("/flows", query, "Метрики")} · {link("/frames", query, "Кадры")}</p>'
        elif path == "/flows":
            view = self.flow_table(rows, query) + self.asdr_table(report, selected if flow else None) + self.egress_table(rows, report)
        elif path == "/frames":
            view = self.frame_table(rows, query, params.get("page", "1"), params.get("frame"))
        elif path == "/timing":
            view = self.checks_table(report, rows) + self.tt6_table(rows, details=True) + self.timing_table(rows, query, params.get("page", "1"))
        elif path == "/devices":
            view = self.device_table(report, query, params.get("page", "1"))
        else:
            view = self.checks_table(report, rows) + self.overview(report, rows, query)
            view += self.asdr_table(report, selected if flow else None)
            view += self.tt6_table(rows)
            if self.vm_resources:
                view += self.resource_table(self.vm_resources)
            if limits := self.manifest.get("deadlines"):
                verdict = self.manifest.get("deadline_result", {})
                labels = {"verified": "Сроки подтверждены", "violated": "Пределы времени превышены"}
                view += (f'<h2>Допуски профиля сценария</h2><p>{labels.get(verdict.get("status"), "Сроки не подтверждены")}'
                         f' · опоздание ≤ {h(limits["max_late_us"])} мкс · разброс ≤ {h(limits["max_skew_us"])} мкс.</p>')
                if verdict.get("worst_lateness_ns") is not None:
                    lateness = number(verdict["worst_lateness_ns"] / 1000)
                    span = verdict.get("worst_skew_ns")
                    skew = number(span / 1000 if span is not None else None)
                    view += f'<p>Измерено · опоздание до {h(lateness)} мкс · разброс группы {h(skew)} мкс.</p>'
                if violations := verdict.get("violations"):
                    rows = [[h(row.get("node", "—")), h(row.get("stream", "—")),
                             h("Разброс группы" if row["kind"] == "skew" else "Опоздание"),
                             h(number(row["measured_ns"] / 1000)), h(row["limit_us"])] for row in violations]
                    view += table(("Узел", "Поток", "Проверка", "Измерено, мкс", "Предел, мкс"), rows)
            if selected and (selected.get("tap_delivery") or {}).get("quality_ok") and selected.get("frames"):
                view += timeline(selected, self.start + start, self.start + end)
        error = f'<p role="alert">{h(report["reason"])}</p>' if report.get("reason") else ""
        return (self.section if embedded else self.document)(path, query, error + view)

    def section(self, path, query, body):
        flow = query.get("flow", "")
        choices = ['<option value="">Все пары</option>']
        for key, row in self.pairs.items():
            text = f'{flow_name(row)} · {row["publisher"]} → {row["subscriber"]}'
            choices.append(f'<option value="{h(key)}" {"selected" if key == flow else ""}>{h(text)}</option>')
        device = query.get("device", "")
        if path == "/changes":
            query = {k: v for k, v in query.items() if k in ("t1", "t2")}
            picker = ""
        elif path == "/devices":
            options = ['<option value="">Все устройства</option>']
            options.extend(f'<option value="{h(key)}" {"selected" if key == device else ""}>{h(name)}</option>'
                           for key, name in self.devices.items())
            picker = '<label>Устройство<select name="device">' + "".join(options) + '</select></label>'
        else:
            picker = '<label>Поток и пара<select name="flow">' + "".join(choices) + '</select></label>'
        tabs = "".join(f'<a aria-current="{("page" if route == path else "false")}"'
                       f' href="{route}?{h(urlencode(query))}">{label}</a>' for route, label in PAGES.items()
                       if route != "/changes" or self.manual or route == path)
        return f"""<nav aria-label="Страницы разбора">{tabs}</nav><section class="review-page" aria-label="{PAGES[path]}">
<form action="{path}"><label>t1, мс от начала записи<input name="t1" inputmode="decimal" placeholder="0" value="{h(query.get("t1", ""))}"></label>
<label>t2, мс от начала записи<input name="t2" inputmode="decimal" placeholder="{milliseconds((self.active_window[1] if self.active_window else self.end) - self.start)}" value="{h(query.get("t2", ""))}"></label>
{picker}<button>Применить</button>
<a href="{path}?{h(urlencode({k: query[k] for k in ("flow", "device") if k in query}))}">Весь прогон</a></form>
{body}</section>"""

    def changes_table(self, start, end, query, page):
        if self.actions is None:
            return '<p class="muted">В этом архиве журнала ручных изменений нет.</p>'
        selected = [row for row in self.actions if start <= row["reported_ns"] < end]
        if not selected:
            return '<p class="muted">В этом интервале ручных изменений нет.</p>'
        pages = (len(selected) + PAGE_SIZE - 1) // PAGE_SIZE
        page = int(page)
        if not 1 <= page <= pages:
            raise ValueError("Номер страницы вне диапазона.")
        labels = {"applied": "Применено", "no_change": "Без изменений", "rejected": "Отклонено",
                  "uncertain": "Результат не подтверждён"}
        properties = {"timing": "интервалы отправки", "dataset": "поля DataSet", "goose": "параметры GOOSE",
                      "stream": "состав потоков", "publications": "публикации", "subscriptions": "подписки"}
        cells = []
        for row in selected[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]:
            changes = []
            for change in row.get("changes", []):
                field = change["field"]
                target = " · ".join(value for value in (change.get("node"), properties.get(change.get("section")),
                                                        change.get("stream"), properties.get(field, field)) if value)
                before, after = (json.dumps(change[key], ensure_ascii=False) for key in ("before", "after"))
                changes.append(f'<li>{h(target)} · {h(before)} → {h(after)}</li>')
            explanation = f'<p>{h(row["error"])}</p>' if row.get("error") else ""
            if changes:
                explanation += f'<details><summary>Было → стало</summary><ul>{"".join(changes)}</ul></details>'
            operation = "Значения DataSet" if row["kind"] == "dataset" else "Конфигурация"
            target = " · ".join(value for value in (row["node"], row.get("stream")) if value)
            cells.append([h(milliseconds(row["reported_ns"] - self.start)), h(target),
                          h(operation), h(labels.get(row["status"], row["status"])), explanation])
        prev = link("/changes", query, "Назад", page=page - 1) if page > 1 else ""
        more = link("/changes", query, "Дальше", page=page + 1) if page < pages else ""
        paging = f'<p>{prev} · {page} / {pages} · {more}</p>' if pages > 1 else ""
        return ('<p>Время от начала захвата до подтверждения команды панелью.</p>'
                + table(("Время, мс", "Узел и поток", "Операция", "Результат", "Изменение"), cells) + paging)

    def document(self, path, query, body):
        return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{PAGES[path]} · Разбор GOOSE</title>
<link rel="stylesheet" href="/style.css"></head><body class="goose-review"><header class="review-banner"><strong>Разбор GOOSE</strong>
<span>{h(self.manifest.get("scenario", ""))} · {h(self.manifest["id"][:8])}</span></header>
{self.section(path, query, body)}</body></html>"""

    @staticmethod
    def resource_table(data):
        pressure = data["pressure_pct"]
        metrics = (("vCPU", data["vcpus"]), ("Минимум доступной памяти, МиБ", data["min_available_mib"]),
                   ("Занятость CPU, %", data["cpu_busy_pct"]), ("Ожидание CPU (PSI), %", pressure.get("cpu")),
                   ("Ожидание памяти (PSI), %", pressure.get("memory")), ("Ожидание I/O (PSI), %", pressure.get("io")),
                   ("Максимум задач на CPU или в очереди", data["max_runnable"]),
                   ("Максимальный интервал замеров, с", data["max_sample_gap_s"]))
        return ('<h2>Ресурсы Linux ВМ</h2>'
                f'<p class="muted">{h(data["kernel"])} · {h(data["samples"])} замеров за {h(number(data["duration_s"]))} с</p>'
                + table(("Показатель", "Значение за прогон"), [[h(label), h(number(value))] for label, value in metrics]))

    @staticmethod
    def overview(report, rows, query):
        valid = [r for r in rows if (r.get("tap_delivery") or {}).get("quality_ok") and r["tap_delivery"]["eligible"]]
        count = sum(r["tap_delivery"]["eligible"] for r in valid)
        good = sum(r["tap_delivery"]["observed"] for r in valid)
        received = sum(r["tap_delivery"]["observed"] + r["tap_delivery"]["receiver_after_deadline"] for r in valid)
        cap = report.get("capture_window_ns", [0, 0])
        active = report.get("active_window_ns")
        phases = (f'<div><dt>Конец активной фазы</dt><dd>{milliseconds(active[1]-cap[0])} мс</dd></div>'
                  if active else "")
        if (confirmed_tail := report.get("capture_tail_confirmed_ms")) is not None:
            phases += f"<div><dt>Дозапись после остановки</dt><dd>≥ {h(confirmed_tail)} мс</dd></div>"
        versions = ""
        basis = "Приём ищется до конца записи, в том числе после t2."
        if epochs := report.get("epochs"):
            basis = "Приём может быть после t2, если он произошёл до конца той же версии."
            versions = "<h2>Версии конфигурации</h2>" + table(("Версия", "Начало, мс", "Конец, мс", "Пар в конфигурации"), [
                [link("/flows", {}, f'Версия {epoch["version"]}', t1=milliseconds(epoch["start_ns"] - cap[0]),
                      t2=milliseconds(epoch["end_ns"] - cap[0])) if epoch["start_ns"] < epoch["end_ns"]
                 else h(epoch["version"]),
                 h(milliseconds(epoch["start_ns"] - cap[0])), h(milliseconds(epoch["end_ns"] - cap[0])),
                 h(epoch["pairs"])] for epoch in epochs])
            versions += "<h3>Исключённые переключения</h3>" + table(("Начало, мс", "Конец, мс", "Затронутые устройства"), [
                [h(milliseconds(change["start_ns"] - cap[0])), h(milliseconds(change["end_ns"] - cap[0])),
                 h(", ".join(change["devices"]))] for change in report["config_transitions"]])
        return (f'<dl class="measures"><div><dt>Пригодные пары</dt><dd>{len(valid)} / {len(rows)}</dd></div>'
                f'<div><dt>Доставка за ≤ {WAIT_MS} мс</dt><dd>{delivery_share(good, count, good/count if count else None)}</dd></div>'
                f'<div><dt>Доставка к концу наблюдения RX</dt><dd>{delivery_share(received, count, received/count if count else None)}</dd></div>'
                f'<div><dt>Длина захвата</dt><dd>{milliseconds(cap[1]-cap[0])} мс</dd></div>{phases}</dl>'
                f'<p>Отправки выбираются в полуоткрытом интервале [t1, t2). {basis}'
                ' Кадры без полного срока наблюдения исключаются из знаменателя.</p>'
                f'<p>{link("/flows", query, "Смотреть метрики по потокам")} · {link("/network", query, "Смотреть схему")}</p>'
                f'<p class="muted">Доставка на этой странице суммирует наблюдения по выбранным парам. '
                f'Методика {h(report.get("tap_method", report["format"]))}</p>{versions}')

    def checks_table(self, report, rows):
        if self.manual:
            return ""
        checks = report["mandatory_checks"]
        labels = {"passed": "В срок", "failed": "Нарушено", "unverified": "Не подтверждено",
                  "not_applicable": "Неприменимо"}
        schedule = checks["schedule"]
        worst = schedule.get("worst_lateness_ns")
        details = (f"Макс. опоздание {number(worst / 1_000_000)} мс · нарушений {len(schedule['violations'])}"
                   if worst is not None else h(schedule.get("reason", "—")))
        items = [["Расписание ≤ 1 мс", "Весь сценарий", labels[schedule["status"]], details]]
        selected = {row["id"] for row in rows}
        for key, title, denominator in (("tap", "TAP → TAP ≤ 100 мс", "eligible"), ("tt6", "Новое состояние ≤ 3 мс", "changes")):
            check = checks[key]
            for pair in check["pairs"]:
                if pair["id"] in selected:
                    scope = f'{pair["publisher"]} → {pair["subscriber"]} · {pair["stream"]}'
                    counts = (f'{pair["on_time"]} / {pair[denominator]}'
                              if pair.get("on_time") is not None and pair.get(denominator) is not None else "—")
                    counts += "".join(f" · {label} {pair[field]}" for field, label in (
                        ("late", "поздно"), ("not_observed", "нет RX"), ("unverified", "не подтверждено"),
                        ("excluded_at_edges", "вне когорты")) if pair.get(field))
                    if pair.get("reason"):
                        counts += " · " + str(pair["reason"])
                    items.append([title, h(scope), labels[pair["status"]], h(counts)])
            if not check["pairs"]:
                items.append([title, "Окно наблюдения", labels[check["status"]], h(check.get("reason", "—"))])
            elif key == "tt6" and selected.isdisjoint(pair["id"] for pair in check["pairs"]):
                items.append([title, "Выбранный поток", labels["not_applicable"], "TT6 назначен потоку kc01.commands"])
        scope = {"active": "Активная фаза", "explicit": "Запрошенное окно TX"}.get(
            report.get("tx_selection_mode"), "Запрошенное окно TX" if checks["tap"]["scope"] == "selection" else "Полный захват")
        evidence = {"available": "полное", "partial": "частичное", "unavailable": "недостаточное"}
        drops = {"passed": "нулевой прирост", "failed": "обнаружен прирост", "unverified": "не подтверждены"}
        return ("<h2>Обязательные проверки</h2>"
                + table(("Проверка", "Область", "Итог", "Измерено"), items)
                + f'<p class="muted">{scope} · покрытие доставки {evidence.get(report["status"], "неизвестно")}'
                + f' · счётчики RX dropped за прогон {drops[checks["evidence"]["receiver_drops_status"]]}.</p>')

    @staticmethod
    def asdr_table(report, pair=None):
        rows = []
        for publication in (report.get("asdr") or {}).get("publications", ()):
            if pair and any(publication.get(key) != pair.get(key) for key in ("publisher", "stream", "epoch")):
                continue
            subscribers = publication.get("expected_subscribers") or []
            rows.append([h(publication["publisher"]), h(publication["stream"]), h(publication.get("dataset_ref") or "—"),
                         h(publication.get("epoch") or "—"), h(", ".join(subscribers) or "—"),
                         h(asdr_text(publication.get("frame"))), h(asdr_text(publication.get("state")))])
        if not rows:
            return ""
        return ("<h2>Доставка всем подписчикам · ASDR</h2>"
                '<p class="muted">Учитывается одно событие или кадр с исходами у всех ожидаемых подписчиков.</p>'
                + table(("Издатель", "Публикация", "DataSet", "Версия", "Подписчики",
                         "Кадры ≤ 100 мс", "Состояния ≤ 3 мс"), rows))

    @staticmethod
    def flow_table(rows, query):
        result = []
        labels = {"receiver_incomplete_source_coverage": "Неполное покрытие источника",
                  "receiver_possible_pre_capture": "Возможен хвост очереди до захвата"}
        for row in rows:
            net = row.get("tap_delivery") or {}
            valid = net.get("quality_ok") and net.get("eligible")
            reason = row.get("reason") or ", ".join(net.get("quality_reasons", []))
            if notes := net.get("quality_notes"):
                reason = " · ".join(filter(None, [reason, *(f"{labels.get(key, key)} ({net[key]})" for key in notes)]))
            if row["window"].get("partial_coverage"):
                reason = "Края окна покрыты не полностью" + (" · " + reason if reason else "")
            if net.get("excluded_at_edges"):
                reason += f" · вне расчёта: {net['excluded_at_edges']}"
            on_time = received = late = unseen = "—"
            if valid:
                eligible = net["eligible"]
                delivered = net["observed"] + net["receiver_after_deadline"]
                on_time = h(delivery_share(net["observed"], eligible, net["delivery_ratio"]))
                received = h(delivery_share(delivered, eligible, net["delivery_observed_ratio"]))
                late = h(delivery_share(net["receiver_after_deadline"], eligible, net["receiver_late_ratio"]))
                unseen = h(delivery_share(net["receiver_unseen"], eligible, net["receiver_unseen_ratio"]))
                if timely_after_t2 := net["receiver_on_time_after_t2"]:
                    on_time += f"<br><small>После t2 {h(timely_after_t2)}</small>"
                if late_after_t2 := net["receiver_late_after_t2"]:
                    late += f"<br><small>После t2 {h(late_after_t2)}</small>"
                if (minimum := net["rx_followup_min_ms"]) is not None:
                    unseen += f"<br><small>Мин. наблюдение {h(number(minimum))} мс</small>"
            result.append([
                link("/frames", query, flow_name(row), flow=row["id"]),
                h(row["publisher"] + " → " + row["subscriber"]),
                on_time, received, late, unseen,
                *[h(number((net.get("delay") or {}).get(key))) if valid else "—"
                  for key in ("p50_us", "p95_us", "p99_us", "p99.9_us", "max_us")],
                h(number((net.get("jitter_abs") or {}).get("p95_us"))) if valid else "—",
                h(reason or ("Пригоден" if valid else "Нет кадров с полным сроком наблюдения")),
            ])
        return table(("Поток", "Пара", f"Доставка ≤ {WAIT_MS} мс", "Доставка к концу наблюдения RX", "Поздно", "Без RX", "p50, мкс",
                      "p95, мкс", "p99, мкс", "p99.9, мкс", "max, мкс", "Джиттер p95, мкс", "Качество"), result)

    @staticmethod
    def egress_table(rows, report):
        taps = {row["target_tap"]: row.get("egress") for row in rows if row.get("target_tap")}
        if not taps:
            return ""
        statuses = {"available": "Измерено", "no_egress_limit": "Выходной лимит не задан",
                    "limit_unverified": "Лимит не подтверждён", "counters_unavailable": "Нет счётчиков TAP",
                    "discontinuous": "Разрыв счётчиков TAP"}
        start = (report.get("capture_window_ns") or [None])[0]
        items = []
        for tap, pair_value in taps.items():
            metric = (report.get("link_utilization") or {}).get(tap) or pair_value or {}
            window = metric.get("window") or {}
            span = "—"
            if start is not None and window.get("start_ns") is not None and window.get("end_ns") is not None:
                first, last = (int(window[key]) - start for key in ("start_ns", "end_ns"))
                span = f"{number(first / 1e6)} … {number(last / 1e6)}"
            if metric.get("counter_scope") == "active":
                span += " · активная фаза"
            status = metric.get("status", "counters_unavailable")
            sent, received, limit = (metric.get(key) for key in ("tx_bps", "rx_bps", "limit_bps"))
            pct = metric.get("utilization_pct") if status == "available" else None
            items.append([h(tap), h(span), number(sent / 1000 if sent is not None else None),
                          number(received / 1000 if received is not None else None),
                          number(limit / 1000 if limit is not None else None), number(pct),
                          h(statuses.get(status, status))])
        return ("<h2>Трафик TAP и загрузка выхода</h2><p>Весь трафик за интервал счётчиков TAP. "
                "Направления указаны относительно OVS, границы в миллисекундах от начала захвата.</p>" +
                table(("Целевой TAP", "Интервал счётчиков, мс", "TX, кбит/с", "RX, кбит/с", "Лимит TX, кбит/с",
                       "Загрузка, % от лимита", "Состояние"), items))

    @staticmethod
    def tt6_table(rows, *, details=False):
        checked = [pair for pair in rows if "tt6" in pair]
        if not checked:
            return ""
        verdicts = {"passed": "В срок", "failed": "Порог нарушен", "unverified": "Не подтверждено"}
        states = {"on_time": "В срок", "late": "Опоздало", "not_observed": "Приём не зарегистрирован",
                  "unverified": "Не подтверждено"}
        reasons = {"no_confirmed_tx": "Не подтверждена отправка состояния",
                   "no_rx_evidence": "Нет свидетельства RX в журнале",
                   "insufficient_rx_follow_up": "Журнал или захват заканчивается до контрольного срока",
                   "threshold_straddled": "Интервал неопределённости пересекает 3 мс",
                   "invalid_action_window_or_repeated_state": "Вне наблюдения или stNum повторяется",
                   "action_straddles_selection": "Интервал применения пересекает границу выбора",
                   "rx_without_confirmed_tx_or_invalid_timestamps": "TX или порядок временных меток не подтверждён"}
        totals, changes = [], []
        for pair in checked:
            check = pair["tt6"]
            endpoints = f'{pair["publisher"]} → {pair["subscriber"]}'
            totals.append([h(endpoints), *(h(check.get(key, "—")) for key in
                                         ("changes", "on_time", "late", "not_observed", "unverified")),
                           h(check.get("reason") or verdicts[check["status"]])])
            for row in check.get("records", ()) if details else ():
                latency = "–".join(milliseconds(ns) for ns in row.get("latency_ns", ())) or "—"
                logs = " · ".join(f"{name}:{line}" for key in ("apply_log", "tx_log", "rx_log")
                                  if key in row for name, line in [row[key]])
                outcome = states[row["status"]]
                if reason := row.get("reason"):
                    outcome += " · " + reasons.get(reason, reason)
                changes.append([h(endpoints), h(row["step"]), h(row["st_num"]), h(row.get("sq_num", "—")),
                                h(latency), h(outcome), h(logs)])
        title = ('<h2>TT6 · kc01.commands · ≤ 3 мс</h2><p>От изменения DataSet у издателя до первого '
                 'подтверждённого состояния у подписчика. Повторы одного состояния учитываются один раз.</p>')
        summary = table(("Пара", "Изменений", "В срок", "Опоздало", "Нет приёма", "Не подтверждено", "Итог"), totals)
        return title + summary + (table(("Пара", "Шаг", "stNum", "sqNum приёма", "Задержка, мс", "Итог", "Журналы"),
                                        changes) if changes else "")

    @staticmethod
    def timing_table(rows, query, page_text):
        records = sorted([(pair, trace) for pair in rows for trace in
                          pair.get("scheduled_timing", {}).get("records", ())],
                         key=lambda item: item[1]["tx_capture_ns"])
        if not records:
            reasons = {pair.get("scheduled_timing", {}).get("reason") for pair in rows}
            return "<p>" + h(" ".join(sorted(reasons - {None})) or
                             "За выбранный интервал нет пригодных данных для сквозной трассировки.") + "</p>"
        if not re.fullmatch(r"[1-9][0-9]{0,7}", page_text):
            raise ValueError("Некорректный номер страницы.")
        pages = (len(records) + PAGE_SIZE - 1) // PAGE_SIZE
        page = min(int(page_text), pages)
        output = []
        statuses = {"rx_not_observed": "RX отсутствует в захвате", "rx_log_not_matched": "Приём ПО не подтверждён",
                    "rx_log_ambiguous": "Неоднозначный приём ПО", "matched": "Подтверждён"}
        for pair, trace in records[(page-1)*PAGE_SIZE:page*PAGE_SIZE]:
            def micros(key):
                value = trace.get(key)
                return h(number(value / 1000)) if value is not None else "—"
            rx_range = trace.get("rx_to_socket_read_ns")
            rx_wait = "–".join(number(value / 1000) for value in rx_range) if rx_range else "—"
            frame = link("/frames", query, ", ".join(map(str, trace["tx_numbers"])),
                         flow=pair["id"], frame=trace["tx_numbers"][0]) if trace["tx_numbers"] else "—"
            phases = (("Опоздание пробуждения", "loop_wake_late_ns"), ("Применение", "apply_ns"),
                      ("От применения до вызова TX", "apply_end_to_send_ns"), ("Вызов TX", "send_call_ns"),
                      ("Декодирование", "decode_ns"), ("Проверка и приём", "validation_and_accept_ns"))
            send_span = "–".join(number(value / 1000) for value in trace["send_begin_to_tx_capture_ns"])
            details = "<details><summary>Этапы и события</summary><dl>" + "".join(
                f"<dt>{h(title)}</dt><dd>{micros(key)} мкс</dd>" for title, key in phases) + (
                f"<dt>От начала TX до первого TAP</dt><dd>{h(send_span)} мкс</dd></dl>") + "".join(
                f"<p><strong>{h(origin[0])} · строка {origin[1]}</strong><br><code>{h(text)}</code></p>"
                for origin, text in zip([trace["action_log"], trace["send_log"], trace.get("receive_log")],
                                        trace["log_excerpt"])) + "</details>"
            label = f'{flow_name(pair)} · {pair["publisher"]} → {pair["subscriber"]}'
            output.append([h(label), h(trace["step"]), frame, micros("decision_late_ns"), micros("wire_ns"), h(rx_wait),
                           micros("deadline_to_accept_ns"), h(statuses[trace["status"]]), details])
        nav = (link("/timing", query, "Назад", page=page-1) if page > 1 else "") + f" Страница {page} из {pages} " + (
            link("/timing", query, "Далее", page=page+1) if page < pages else "")
        return ('<p>Все значения в микросекундах. Изменения сопоставляются с первым кадром нового состояния. '
                'Между RX-захватом и чтением сокета показывается диапазон с учётом привязки часов.</p>' +
                table(("Поток и пара", "Шаг", "№ кадра TX", "Опоздание решения", "Задержка между TAP",
                       "От RX до чтения", "От дедлайна до приёма", "Итог", "Подробности"), output) +
                f'<p class="pagination">{nav}</p>')

    def frame_table(self, rows, query, page_text, frame_text=None):
        if len(rows) != 1:
            return "<p>Выберите поток и пару в форме или откройте поток из таблицы метрик.</p>"
        row = rows[0]
        frames = row.get("frames") or []
        if not frames or not (row.get("tap_delivery") or {}).get("quality_ok"):
            return "<p>За выбранный интервал нет пригодных покадровых данных.</p>"
        if not re.fullmatch(r"[1-9][0-9]{0,7}", page_text):
            raise ValueError("Некорректный номер страницы.")
        if frame_text:
            if not re.fullmatch(r"[1-9][0-9]{0,9}", frame_text):
                raise ValueError("Некорректный номер кадра.")
            selected = [item for item in frames if int(frame_text) in item["tx_numbers"]]
            if not selected:
                raise ValueError("Кадр не входит в выбранную пару и интервал.")
            frames = selected
            page_text = "1"
        end_page = (len(frames) + PAGE_SIZE - 1) // PAGE_SIZE
        page = min(int(page_text), end_page)
        view = []
        for item in frames[(page-1)*PAGE_SIZE:page*PAGE_SIZE]:
            tx, rx = item["tx_ns"], item["rx_ns"]
            delay = (rx - tx) if rx is not None else None
            nums = lambda name: ", ".join(map(str, item[name])) or "—"
            verdict = "Нет отметки" if delay is None else "В срок" if delay <= WAIT_MS * 1_000_000 else "Поздно"
            view.append([h(value) for value in (
                nums("tx_numbers"), nums("rx_numbers"), item["st_num"], item["sq_num"],
                milliseconds(tx-self.start), milliseconds(rx-self.start) if rx is not None else "—",
                number(delay / 1000) if delay is not None else "—", verdict)])
        previous = link("/frames", query, "Назад", page=page-1) if page > 1 else ""
        following = link("/frames", query, "Далее", page=page+1) if page < end_page else ""
        return (f'<p>{h(row["source_tap"])} → {h(row["target_tap"])} · {len(frames)} отправок</p>' +
                table(("№ кадра TX", "№ кадра RX", "stNum", "sqNum", "TX, мс", "RX, мс", "Задержка, мкс", "Итог"), view) +
                f'<p class="pagination">{previous} Страница {page} из {end_page} {following}</p>')

    def device_table(self, report, query, page_text):
        summary = []
        for item in report.get("devices", []):
            quality = ("Пропуски захвата или декодирования" if item["dropped"] or item["undecoded"]
                       else "Полнота не подтверждена" if item["dropped"] is None else "Пригоден")
            summary.append([link("/devices", query, item["name"], device=item["id"]),
                            *[h(item[k]) for k in ("tap", "tx", "rx", "unknown")], h(quality)])
        result = ('<p>Сетевые кадры GOOSE на TAP. Входящие кадры включают multicast, прошедший к порту.'
                  ' Подтверждение приёма ПО показано в метриках пары.</p>'
                  + table(("Устройство", "TAP", "Отправлено", "Входящие", "Без направления", "Качество"), summary))
        if report.get("unmapped_devices"):
            result += '<p>Нет подтверждённого TAP для ' + h(", ".join(report["unmapped_devices"])) + '</p>'
        item = next((row for row in report.get("devices", []) if row["id"] == query.get("device")), None)
        if item is None:
            return result
        if not re.fullmatch(r"[1-9][0-9]{0,7}", page_text):
            raise ValueError("Некорректный номер страницы.")
        _, _, frames, numbers = self.decoded[(self.folder, True)]
        at_tap = device_observations(frames, item["tap"], item["mac"],
                                     report.get("selection_ns") or report["capture_window_ns"])
        occurrences = Counter()
        trace = []
        for direction, stream, identity, timestamp in at_tap:
            key = (stream, item["tap"], identity, timestamp)
            frame = numbers[key][occurrences[key]]
            occurrences[key] += 1
            trace.append((timestamp, frame, direction, stream, identity))
        trace.sort()
        end_page = max(1, (len(trace) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(int(page_text), end_page)
        view = []
        directions = {"tx": "TX", "rx": "RX", "unknown": "—"}
        for timestamp, frame, direction, stream, identity in trace[(page-1)*PAGE_SIZE:page*PAGE_SIZE]:
            view.append([h(value) for value in (frame, milliseconds(timestamp-self.start), directions[direction],
                                                stream[0], stream[2], stream[3], stream[4], *identity[-2:])])
        previous = link("/devices", query, "Назад", page=page-1) if page > 1 else ""
        following = link("/devices", query, "Далее", page=page+1) if page < end_page else ""
        return (result + f'<h2>{h(item["name"])} · кадры</h2>'
                + table(("№ кадра", "Время, мс", "Направление", "MAC источника", "APPID", "GoCB", "DataSet",
                         "stNum", "sqNum"), view)
                + f'<p class="pagination">{previous} Страница {page} из {end_page} {following}</p>')


class SavedReview:
    """Reuse up to two verified captures opened in GNS3 Web."""

    def __init__(self):
        self.lock = Lock()
        self.archives = OrderedDict()

    def open(self, archive, project, run):
        info = archive.stat()
        key = (archive, info.st_ino, info.st_mtime_ns, info.st_size)
        if key not in self.archives:
            with ExitStack() as opened:
                inputs = opened.enter_context(open_archive(archive))
                manifest = inputs[1]
                if manifest["project"] != project or manifest["id"] != run:
                    raise ValueError("Архив относится к другому прогону или проекту.")
                review = Review(*inputs, optional_topology=None, use_saved_summary=True)
                self.archives[key] = (review, opened.pop_all())
            if len(self.archives) > 2:
                _, (expired, files) = self.archives.popitem(last=False)
                expired.decoded.clear()
                files.close()
        self.archives.move_to_end(key)
        return self.archives[key][0]

    def render(self, archive, project, run, path, params):
        if path not in PAGES and path != "/data":
            raise LookupError("Раздел разбора не найден.")
        with self.lock:
            review = self.open(archive, project, run)
            if path == "/data":
                if not params.get("t1") and not params.get("t2"):
                    return review.selected_report()
                first = offset(params.get("t1", "0"))
                last = offset(params.get("t2", milliseconds(review.end - review.start)))
                if review.verified_window and not 0 <= first < last <= review.end - review.start:
                    raise ValueError("Требуется t1 < t2 в пределах длительности захвата.")
                return review.selected_report(first, last)
            return {"html": review.render(path, params, embedded=True)}

    def compare(self, project, archives, params):
        with self.lock:
            reviews = [self.open(path, project, run) for run, path in archives]
            duration = min((r.end - r.start for r in reviews if r.verified_window), default=0)
            first = offset(params.get("t1", "0") or "0")
            last = offset(params.get("t2") or milliseconds(duration))
            if duration and not 0 <= first < last <= duration:
                raise ValueError(f"Требуется t1 < t2 в пределах общего окна 0–{milliseconds(duration)} мс.")
            reports = [r.selected_report(first, last) for r in reviews]
            entries = [r.comparison_summary(report) for r, report in zip(reviews, reports)]
            a, b = (item["configs"] for item in entries)
            changed = sorted(node for node in a.keys() | b.keys() if a.get(node) != b.get(node))
            names = {node["node_id"]: node["name"] for r in reviews for node in r.nodes}
            return {"runs": entries, "rows": compare_reports(*reports),
                    "interval": {"t1": milliseconds(first), "t2": milliseconds(last)},
                    "changed_nodes": [names.get(node, node) for node in changed]}


def serve(review, port, no_browser):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.send_error(403)
            url = urlsplit(self.path)
            status = 200
            if url.path == "/style.css":
                content, media = STYLE.read_bytes(), "text/css"
            elif url.path in PAGES:
                try:
                    params = {key: vals[0] for key, vals in parse_qs(url.query, max_num_fields=12).items()}
                    content = review.render(url.path, params).encode("utf-8")
                except ValueError as error:
                    status = 400
                    query = {"t1": "0", "t2": milliseconds(review.end - review.start)}
                    content = review.document(url.path, query, f'<p role="alert">{h(error)}</p>').encode("utf-8")
                media = "text/html"
            else:
                return self.send_error(404)
            self.send_response(status)
            self.send_header("Content-Type", f"{media}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; form-action 'self'")
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(url, flush=True)
        if not no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, nargs="?", help="ZIP прогона или его каталог")
    parser.add_argument("--topology", type=Path, help="снимок JSON или файл .gns3 этого проекта")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not shutil.which("tshark"):
        for path in (Path("C:/Program Files/Wireshark"), Path("C:/Program Files (x86)/Wireshark")):
            if (path / "tshark.exe").is_file():
                import os
                os.environ["PATH"] = str(path) + os.pathsep + os.environ["PATH"]
                break
        else:
            parser.error("Нужен TShark из Wireshark.")
    if not args.archive:
        from tkinter import Tk, filedialog
        picker = Tk()
        picker.withdraw()
        name = filedialog.askopenfilename(title="Открыть архив прогона GOOSE", filetypes=[("Архив прогона", "*.zip")])
        picker.destroy()
        if not name:
            return
        args.archive = Path(name)
    try:
        with open_archive(args.archive) as info:
            serve(Review(*info, args.topology), args.port, args.no_browser)
    except (OSError, ValueError, KeyError, BadZipFile) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
