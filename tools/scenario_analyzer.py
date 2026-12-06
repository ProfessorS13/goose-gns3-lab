"""Offline viewer and repeat analysis for GOOSE Lab scenario archives."""

import argparse
from decimal import Decimal
from hashlib import file_digest
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
from threading import Thread
import tkinter as tk
from tkinter import filedialog, ttk

from lab_devices import write_json
from scenario_delivery import compare_reports, from_archive, offset, supported
from offline_review import asdr_text


QUALITY = {"capture_counters": "Потери захвата или ошибки декодирования",
           "receiver_without_source": "Кадры подписчика без пары на входе",
           "receiver_ambiguous": "Неоднозначное сопоставление",
           "negative_timestamp_matches": "Нарушен порядок меток времени"}
EGRESS_STATUS = {"no_egress_limit": "Выходной лимит не задан", "limit_unverified": "Лимит не подтверждён",
                 "counters_unavailable": "Нет счётчиков TAP", "discontinuous": "Разрыв счётчиков TAP"}


def find_tshark():
    found = shutil.which("tshark")
    if found:
        return found
    for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if directory := os.environ.get(variable):
            path = Path(directory) / "Wireshark" / "tshark.exe"
            if path.is_file():
                os.environ["PATH"] = str(path.parent) + os.pathsep + os.environ.get("PATH", "")
                return str(path)
    raise FileNotFoundError("Не найден TShark. Установите Wireshark с компонентом TShark или добавьте его в PATH.")


CAPTURE_SUFFIXES = {".pcap", ".pcapng", ".cap"}


def capture_report(path):
    fields = ("frame.interface_id", "frame.interface_name", "frame.time_epoch", "frame.len",
              "frame.cap_len", "eth.src", "eth.dst", "goose.appid", "goose.gocbRef", "goose.datSet", "_ws.malformed")
    args = [find_tshark(), "-n", "-r", str(path), "-T", "fields", "-E", "occurrence=f"]
    args.extend(value for field in fields for value in ("-e", field))
    parsed = subprocess.run(args, capture_output=True, encoding="utf-8", timeout=120)
    if parsed.returncode:
        raise ValueError("TShark не смог прочитать файл захвата.")
    groups = {}
    packets = excluded = 0
    for line in parsed.stdout.splitlines():
        iface, label, timestamp, length, caplen, source, target, appid, gocb, dataset, malformed = line.split("\t")
        packets += 1
        excluded += length != caplen or bool(malformed)
        if not appid or not gocb or not dataset or length != caplen or malformed:
            continue
        interface = label or f"Интерфейс {iface or '0'}"
        key = (iface or "0", interface, source, target, appid, gocb, dataset)
        at = int(Decimal(timestamp) * 1_000_000_000)
        group = groups.setdefault(key, {"frames": 0, "bytes": 0, "first_ns": at, "last_ns": at})
        group["frames"] += 1
        group["bytes"] += int(length)
        group["first_ns"] = min(group["first_ns"], at)
        group["last_ns"] = max(group["last_ns"], at)
    rows = [dict(group, interface_id=key[0], interface=key[1], source_mac=key[2], destination_mac=key[3],
                 appid=key[4], gocb=key[5], dataset=key[6]) for key, group in sorted(groups.items())]
    with path.open("rb") as capture:
        digest = file_digest(capture, "sha256").hexdigest()
    return {"format": "goose-raw-capture/v1", "sha256": digest, "capture_frames": packets,
            "truncated_or_malformed": excluded, "streams": rows}


def analyze_input(path, interval=None):
    if not path.is_dir() and path.suffix.lower() in CAPTURE_SUFFIXES:
        if interval is not None:
            raise ValueError("Интервал задаётся для записанного прогона с границами захвата.")
        return capture_report(path)
    find_tshark()
    report = from_archive(path, offsets_ns=interval)
    if interval is not None and report.get("capture_window_ns") and not report.get("selection_ns"):
        raise ValueError(report["reason"])
    return report


def flow_name(row):
    return f'{row["stream"]} · версия {row["epoch"]}' if row.get("epoch") else row["stream"]


def display(value, *, signed=False):
    if value is None:
        return "—"
    return (f"{value:+,.2f}" if signed else f"{value:,.2f}").replace(",", " ").replace(".", ",")


def pair_reason(row):
    net = row.get("tap_delivery") or {}
    reason = row.get("reason") or ". ".join(QUALITY.get(code, code) for code in net.get("quality_reasons", ()))
    notes = {"receiver_incomplete_source_coverage": "Неполное покрытие источника",
             "receiver_possible_pre_capture": "Возможен хвост очереди до захвата"}
    reasons = ([reason] if reason else []) + [f"{notes.get(key, key)} ({net[key]})"
                                              for key in net.get("quality_notes", ())]
    if row.get("window", {}).get("partial_coverage"):
        reasons.insert(0, "Неполное окно TX")
    return " · ".join(reasons) or ("Данные пригодны" if supported(row) else "Нет кадров с полным окном ожидания")


def egress_for(report, row):
    return (report.get("link_utilization") or {}).get(row["target_tap"]) or row.get("egress") or {}


class ScenarioAnalyzer(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("GOOSE Lab · Анализатор прогонов")
        self.geometry("1210x660")
        self.minsize(760, 465)
        self.configure(background="#edf2f6")
        self.reference = self.candidate = None
        self.input_path = self.comparison_path = None
        self.interval = None
        self.jobs = Queue()
        self.busy = False
        self.metric_rows = {}
        self.comparison_rows = []
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.build()

    def build(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background="#edf2f6")
        style.configure("TLabel", background="#edf2f6", foreground="#22384b")
        style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"), foreground="#142a3d")
        style.configure("TButton", font=("Segoe UI", 10), padding=(10, 6))
        style.configure("Primary.TButton", background="#1d5186", foreground="#ffffff")
        style.map("Primary.TButton", background=[("active", "#173f68"), ("disabled", "#647993")],
                  foreground=[("disabled", "#ffffff")])
        style.configure("Treeview", rowheight=30, background="#ffffff", fieldbackground="#ffffff",
                        foreground="#142a3d", font=("Segoe UI", 10))
        style.configure("Treeview.Heading", background="#dfe8f0", font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#1d5186")], foreground=[("selected", "#ffffff")])
        layout = ttk.Frame(self, padding=(18, 14))
        layout.pack(expand=True, fill="both")
        header = ttk.Frame(layout)
        header.pack(fill="x")
        ttk.Label(header, text="Анализатор прогонов GOOSE", style="Title.TLabel").pack(side="left")
        buttons = ttk.Frame(layout)
        buttons.pack(fill="x", pady=(12, 6))
        self.open_button = ttk.Button(buttons, text="Открыть ZIP / PCAP", style="Primary.TButton",
                                     command=lambda: self.choose(False))
        self.folder_button = ttk.Button(buttons, text="Открыть папку", command=self.choose_folder)
        self.compare_button = ttk.Button(buttons, text="Сравнить с прогоном", command=lambda: self.choose(True))
        self.export_button = ttk.Button(buttons, text="Сохранить JSON", command=self.export)
        for button in (self.open_button, self.folder_button, self.compare_button, self.export_button):
            button.pack(side="left", padx=(0, 8))
        interval = ttk.Frame(layout)
        interval.pack(fill="x", pady=(2, 4))
        self.t1, self.t2 = tk.StringVar(), tk.StringVar()
        for title, variable in (("t1, мс", self.t1), ("t2, мс", self.t2)):
            ttk.Label(interval, text=title).pack(side="left", padx=(0, 4))
            ttk.Entry(interval, textvariable=variable, width=12).pack(side="left", padx=(0, 10))
        self.apply_interval = ttk.Button(interval, text="Применить интервал", command=self.recalculate)
        self.apply_interval.pack(side="left", padx=(0, 10))
        ttk.Label(interval, text="Пустые границы — весь прогон").pack(side="left")
        self.status = tk.StringVar(value="Откройте папку прогона, архив ZIP или файл захвата.")
        status = ttk.Label(layout, textvariable=self.status, justify="left")
        status.pack(fill="x", pady=(4, 10))
        self.tabs = ttk.Notebook(layout)
        self.tabs.pack(expand=True, fill="both")
        self.metrics, self.metric_tab = self.table("Метрики", (
            ("Поток", 168), ("Издатель → подписчик", 185), ("Кадры ≤ 100 мс", 156),
            ("К концу наблюдения RX", 177), ("Весь TX TAP, % от лимита", 186),
            ("Задержка p50 / p95 / p99, мкс", 215), ("Джиттер p95, мкс", 145), ("Приём ПО", 130),
            ("Качество", 235)))
        self.asdr, self.asdr_tab = self.table("Доставка всем (ASDR)", (
            ("Издатель / поток", 240), ("DataSet", 260), ("Подписчики", 180),
            ("Кадры ≤ 100 мс", 360), ("Состояния ≤ 3 мс", 360)))
        self.comparison, self.compare_tab = self.table("Сравнение", (
            ("Поток", 168), ("Издатель → подписчик", 185), ("p50 базовый → повтор, мкс", 205),
            ("Δ p50, мкс", 95), ("Δ p95, мкс", 95), ("Δ джиттер p95, мкс", 138),
            ("Δ доли за ≤ 100 мс, п. п.", 170), ("Кадров / основания", 180)))
        self.wire, self.wire_tab = self.table("Захват", (
            ("Интерфейс", 140), ("MAC источника", 145), ("APPID", 82), ("GoCB", 215),
            ("DataSet", 220), ("Кадров", 85), ("Байт", 102), ("Размах времени, мс", 150)))
        self.note = tk.StringVar()
        note = ttk.Label(layout, textvariable=self.note, justify="left")
        note.pack(fill="x", pady=(8, 0))

        def wrap_messages(event):
            for label in (status, note):
                label.configure(wraplength=max(200, event.width - 36))

        layout.bind("<Configure>", wrap_messages)
        self.metrics.bind("<<TreeviewSelect>>", self.show_pair)
        self.tabs.bind("<<NotebookTabChanged>>", self.show_tab)
        self.controls()

    def table(self, title, columns):
        section = ttk.Frame(self.tabs, padding=(4, 6))
        self.tabs.add(section, text=title)
        view = ttk.Treeview(section, columns=[name for name, _ in columns], show="headings", selectmode="browse")
        for name, width in columns:
            view.heading(name, text=name, anchor="w")
            view.column(name, width=width, minwidth=min(width, 68), stretch=False)
        vertical = ttk.Scrollbar(section, orient="vertical", command=view.yview)
        horizontal = ttk.Scrollbar(section, orient="horizontal", command=view.xview)
        view.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        view.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        section.rowconfigure(0, weight=1)
        section.columnconfigure(0, weight=1)
        view.tag_configure("alternate", background="#f2f6fa")
        return view, section

    def controls(self):
        self.open_button.configure(state="disabled" if self.busy else "normal")
        self.folder_button.configure(state="disabled" if self.busy else "normal")
        state = "normal" if self.reference is not None and not self.busy else "disabled"
        self.compare_button.configure(state=state if self.reference and "pairs" in self.reference else "disabled")
        self.export_button.configure(state=state)
        self.apply_interval.configure(state=state if self.reference and "pairs" in self.reference else "disabled")

    def choose(self, comparison):
        kinds = [("Прогоны GOOSE Lab", "*.zip run.json")]
        if not comparison:
            kinds.insert(0, ("Архивы и захваты", "*.zip *.pcap *.pcapng *.cap"))
        selected = filedialog.askopenfilename(parent=self, title="Открыть данные опыта", filetypes=kinds)
        if selected:
            self.load(Path(selected), comparison)

    def choose_folder(self):
        selected = filedialog.askdirectory(parent=self, title="Открыть папку прогона", mustexist=True)
        if selected:
            self.load(Path(selected))

    def recalculate(self):
        self.load(self.input_path, update_interval=True)

    def load(self, path, comparison=False, update_interval=False):
        if self.busy:
            return
        candidate_path = self.comparison_path if update_interval else None
        try:
            interval = self.interval if comparison else parse_interval(self.t1.get(), self.t2.get())
        except ValueError as error:
            self.status.set(str(error))
            return
        if not path.is_dir() and path.suffix.lower() in CAPTURE_SUFFIXES:
            interval = None
        self.busy = True
        self.controls()
        self.status.set(f"{path.name} · Проверка SHA-256 и пересчёт PCAPNG…")

        def work():
            try:
                report = analyze_input(path, interval)
                candidate = analyze_input(candidate_path, interval) if candidate_path else None
                self.jobs.put((path, comparison, report, candidate, interval, candidate_path, None))
            except Exception as error:
                self.jobs.put((path, comparison, None, None, interval, candidate_path, str(error)))

        Thread(target=work, daemon=True).start()
        self.after(100, self.poll)

    def poll(self):
        try:
            path, comparison, report, candidate, interval, candidate_path, error = self.jobs.get_nowait()
        except Empty:
            self.after(100, self.poll)
            return
        self.busy = False
        if error:
            self.status.set(f"{path.name} · {error}")
        elif comparison:
            self.candidate, self.comparison_path = report, path
            self.render_comparison()
            self.tabs.select(self.compare_tab)
            self.status.set(f"Базовый: {self.input_path.name} · Повтор: {path.name}"
                            + (f" · {report['reason']}" if report.get("reason") else ""))
        else:
            self.reference, self.input_path = report, path
            self.candidate, self.comparison_path = candidate, candidate_path
            self.interval = interval
            self.wire.delete(*self.wire.get_children())
            self.render_metrics()
            self.render_comparison()
            if "pairs" in report:
                self.tabs.select(self.compare_tab if candidate else self.metric_tab)
                self.status.set(f"{path.name} · {report['run'][:8]} · Пар: {len(report['pairs'])}"
                                + (f" · {report['reason']}" if report.get("reason") else ""))
            else:
                for row in report["streams"]:
                    self.wire.insert("", "end", values=(
                        row["interface"], row["source_mac"], row["appid"], row["gocb"], row["dataset"],
                        row["frames"], row["bytes"], display((row["last_ns"] - row["first_ns"]) / 1_000_000)))
                self.tabs.select(self.wire_tab)
                self.status.set(f"{path.name} · кадров: {report['capture_frames']} · записей GOOSE: {len(report['streams'])}")
        self.controls()

    def render_metrics(self):
        self.metrics.delete(*self.metrics.get_children())
        self.metric_rows.clear()
        for index, row in enumerate(self.reference.get("pairs", [])):
            net = supported(row)
            app = row.get("application") or {}
            delivery = observed = "—"
            if net:
                delivery = f"{net['observed']}/{net['eligible']} · {display(net['delivery_ratio'] * 100)} %"
                if (ratio := net.get("delivery_observed_ratio")) is not None:
                    observed = f"{net['observed'] + net['receiver_after_deadline']}/{net['eligible']} · {display(ratio * 100)} %"
            egress = egress_for(self.reference, row)
            state = egress.get("status", "counters_unavailable")
            utilization = (f"{display(egress['utilization_pct'])} %" if state == "available" and egress.get("utilization_pct") is not None
                           else EGRESS_STATUS.get(state, "Нет данных"))
            delay = " / ".join(display(net["delay"][key]) for key in ("p50_us", "p95_us", "p99_us")) if net else "—"
            jitter = display(net["jitter_abs"]["p95_us"]) if net else "—"
            values = (flow_name(row), f"{row['publisher']} → {row['subscriber']}", delivery, observed, utilization, delay, jitter,
                      str(app["confirmed"]) + " подтверждено" if app.get("status") == "available" else "—", pair_reason(row))
            item = self.metrics.insert("", "end", values=values, tags=("alternate",) if index % 2 else ())
            self.metric_rows[item] = row
        self.show_pair()
        self.asdr.delete(*self.asdr.get_children())
        for index, row in enumerate((self.reference.get("asdr") or {}).get("publications", ())):
            stream = flow_name(row) if row.get("epoch") is not None else row["stream"]
            self.asdr.insert("", "end", values=(f"{row['publisher']} · {stream}",
                             row.get("dataset_ref") or "—", ", ".join(row.get("expected_subscribers") or []) or "—",
                             asdr_text(row.get("frame")), asdr_text(row.get("state"))),
                             tags=("alternate",) if index % 2 else ())

    def render_comparison(self):
        self.comparison.delete(*self.comparison.get_children())
        self.comparison_rows = compare_reports(self.reference, self.candidate) if self.candidate else []
        for index, row in enumerate(self.comparison_rows):
            frames = (row.get("reason") or f"{row['baseline_frames']} → {row['candidate_frames']}")
            medians = (f"{display(row['baseline_p50_us'])} → {display(row['candidate_p50_us'])}"
                       if "baseline_p50_us" in row else "—")
            values = (flow_name(row), f"{row['publisher']} → {row['subscriber']}", medians,
                      *(display(row.get(key), signed=True) for key in
                        ("delta_p50_us", "delta_p95_us", "delta_jitter_p95_us", "delta_delivery_pp")), frames)
            self.comparison.insert("", "end", values=values, tags=("alternate",) if index % 2 else ())

    def show_pair(self, _event=None):
        labels = {"passed": "в срок", "failed": "нарушено", "unverified": "не подтверждено",
                  "not_applicable": "неприменимо"}
        checks = (self.reference or {}).get("mandatory_checks")
        selected = self.metrics.selection()
        if not selected or selected[0] not in self.metric_rows:
            self.note.set(" · ".join(f"{title} {labels[checks[key]['status']]}"
                                     for key, title in (("schedule", "Расписание 1 мс"), ("tap", "TAP 100 мс"),
                                                        ("tt6", "TT6 3 мс"))) if checks else "")
            return
        row = self.metric_rows[selected[0]]
        net = supported(row)
        app = row.get("application") or {}
        text = f"{row['source_tap']} → {row['target_tap']}"
        if checks:
            text += f" · Расписание 1 мс за весь прогон {labels[checks['schedule']['status']]}"
            for key, label in (("tap", "TAP 100 мс"), ("tt6", "TT6 3 мс")):
                match = next((p for p in checks[key]["pairs"] if p["id"] == row["id"]), None)
                if match:
                    text += f" · {label} {labels[match['status']]}"
        if net:
            text += f" · Задержка n={net['delay']['samples']} · Джиттер n={net['jitter_abs']['samples']}"
            text += (f" · Доставлено поздно {net['receiver_after_deadline']}/{net['eligible']}"
                     f" · Без RX {net['receiver_unseen']}/{net['eligible']}")
            if (minimum := net.get("rx_followup_min_ms")) is not None:
                text += f" · Мин. наблюдение RX {display(minimum)} мс"
            if net.get("receiver_observed_after_t2"):
                text += (f" · После t2 в срок {net['receiver_on_time_after_t2']}"
                         f" · Поздно после t2 {net['receiver_late_after_t2']}")
            if net.get("excluded_at_edges"):
                text += f" · Вне когорты на границах {net['excluded_at_edges']}"
        metric = egress_for(self.reference, row)
        counter_window = metric.get("window") or {}
        details = []
        if metric.get("tx_bps") is not None:
            details.append(f"весь TX {display(metric['tx_bps']/1000)} кбит/с")
        if metric.get("rx_bps") is not None:
            details.append(f"весь RX {display(metric['rx_bps']/1000)} кбит/с")
        if metric.get("limit_bps") is not None:
            details.append(f"лимит {display(metric['limit_bps']/1000)} кбит/с")
        if counter_window.get("duration_s") is not None:
            scope = " активной фазы" if metric.get("counter_scope") == "active" else ""
            details.append(f"интервал счётчиков TAP{scope} {display(counter_window['duration_s'])} с")
        if details:
            text += " · " + ", ".join(details)
        if app.get("reason"):
            text += f" · Приём ПО: {app['reason']}"
        self.note.set(text)

    def show_tab(self, _event=None):
        tab = self.tabs.select()
        if tab == str(self.wire_tab):
            self.note.set("Кадры сгруппированы по интерфейсу, MAC, APPID, GoCB и DataSet. Для расчёта доставки и задержки откройте ZIP испытания.")
        elif tab == str(self.metric_tab):
            self.show_pair()
        elif tab == str(self.asdr_tab):
            self.note.set("Кадр или состояние засчитывается в срок, когда предел выполнен у всех ожидаемых подписчиков.")
        else:
            self.note.set("Δ = повтор минус базовый прогон. Сравниваются одинаковые пары и точки захвата."
                          if self.candidate else "Выберите второй ZIP через «Сравнить с ZIP».")

    def export(self):
        path = filedialog.asksaveasfilename(parent=self, title="Сохранить отчёт в JSON",
                                           defaultextension=".json", filetypes=[("JSON", "*.json")],
                                           initialfile=f"goose-{self.input_path.stem}.json")
        if path:
            report = (dict(format="goose-scenario-comparison/v1", reference=self.reference,
                           candidate=self.candidate, comparison=self.comparison_rows)
                      if self.candidate else self.reference)
            try:
                write_json(Path(path), report)
            except (OSError, ValueError) as error:
                self.status.set(str(error))
            else:
                self.status.set(f"Сохранено: {path}")


def parse_interval(t1, t2):
    if not (t1.strip() or t2.strip()):
        return None
    first = offset(t1.strip() or "0")
    last = offset(t2.strip()) if t2.strip() else None
    if last is not None and first >= last:
        raise ValueError("Начало интервала должно быть раньше конца.")
    return first, last


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path)
    parser.add_argument("--json", type=Path, help="сохранить отчёт без открытия окна")
    parser.add_argument("--t1", default="", help="начало интервала, мс от начала записи")
    parser.add_argument("--t2", default="", help="конец интервала, мс от начала записи")
    args = parser.parse_args()
    if args.json:
        if not args.archive:
            parser.error("Укажите ZIP, PCAP или PCAPNG.")
        write_json(args.json, analyze_input(args.archive, parse_interval(args.t1, args.t2)))
        return
    app = ScenarioAnalyzer()
    app.t1.set(args.t1)
    app.t2.set(args.t2)
    if args.archive:
        app.after_idle(app.load, args.archive)
    app.mainloop()


if __name__ == "__main__":
    main()
