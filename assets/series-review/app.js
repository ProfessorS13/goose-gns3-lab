"use strict";

const byId = (id) => document.getElementById(id);
const status = byId("status");
const pair = byId("pair");
const mode = byId("mode");
const secondaryMetric = byId("extra-metric");
const loadScope = byId("load-scope");
const loadAxis = byId("load-axis");
const plots = ["plot-observed", "plot-loss", "plot-delay", "plot-jitter", "plot-extra", "timeline-delivery", "timeline-delay"];
const buttons = ["files", "folder", "demo", "clear", "pair", "mode", "t1", "t2", "extra-metric", "calculate", "csv",
  "load-scope", "load-axis", "timeline-run", "timeline-scope", "timeline-metric", "show-series", "show-prp",
  "prp-series", "prp-rows-mode", "prp-phase", "prp-subscriber", "prp-lane", "prp-plot-scope", "prp-plot-metric"];
const number = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
const palette = ["#006c78", "#a55024", "#554971", "#285993", "#8d3a69", "#316738", "#615697", "#77431e"];
const totalsStatus = {available: "Пригодно", partial: "Частичное покрытие", unverified: "Не подтверждено",
  no_tx: "Нет пригодных TX", no_subscribers: "Нет подписчиков"};
let runs = [];
let prpRuns = [];
let prpComparisons = [];
let analysisView = "series";
let rows = [];
let resultRuns = [];
const prpProfiles = {history: "Архив без фона", none: "Без фона", "lan-a": "Фон на A", "lan-ab": "Фон на A+B"};
const prpPhases = {baseline: "Обе LAN до отключений", fault_a: "LAN A отключена", after_fault_a: "LAN A восстановлена",
  fault_b: "LAN B отключена", after_fault_b: "LAN B восстановлена"};
const prpMember = /^(?:redundancy-manifest\.json|scenario\.json|devices\.json|capture\.pcapng|capture-stats\.json|timed-plan\.jsonl|timing\.json|network\.json|checks\.json|tap-delivery\.json|delay-report\.json|background\.json|background-report\.json|traffic-counters\.json|clock-(?:before|after)\.json|topology-(?:before|after)\.json|transport-experiment\.json|run-ready\.json|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\.(?:config\.json|log))$/;
const prpTransports = {ubridge: "uBridge", "ovs-veth": "Прямой OVS", "linux-veth": "Linux veth", unknown: "Транспорт не подтверждён"};
const prpNumber = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 3});

function node(tag, text, className) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}

function anchor(title, href) {
  const result = node("a", title);
  result.href = href;
  if (!href.endsWith("/capture")) {
    result.target = "_blank";
    result.rel = "noopener";
  }
  return result;
}

function format(value) {
  return value === null || value === undefined ? "—" : number.format(value);
}

function percentage(value) {
  if (value > 0 && value < 0.0001) return "<0,01%";
  if (value < 1 && value > 0.9999) return ">99,99%";
  return `${format(100 * value)}%`;
}

async function api(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Запрос не выполнен.");
  return data;
}

function post(path, body) {
  return api(path, {method: "POST", headers: {"X-GOOSE-Action": "1"}, body});
}

async function action(message, work) {
  buttons.forEach(id => { byId(id).disabled = true; });
  status.textContent = message;
  status.classList.remove("error-text");
  try {
    await work();
  } catch (error) {
    status.classList.add("error-text");
    status.textContent = error.message;
  } finally {
    buttons.forEach(id => { byId(id).disabled = false; });
  }
}

function clearResults() {
  for (const id of plots) {
    const plot = byId(id);
    if (plot.data) Plotly.purge(plot);
    plot.replaceChildren();
  }
  rows = [];
  resultRuns = [];
  byId("datasets").hidden = true;
  byId("asdr").hidden = true;
  byId("chronology").hidden = true;
  byId("plots").hidden = true;
  byId("results").hidden = true;
  byId("result-note").textContent = "";
}

function detail(run, row, section = "overview") {
  if (!row?.flow_id) return `/run/${run.identifier}/`;
  const query = new URLSearchParams({flow: row.flow_id, t1: row.t1, t2: row.t2});
  return `/run/${run.identifier}/${section === "overview" ? "" : section}?${query}`;
}

function showWorkspace(view) {
  analysisView = view;
  byId("workspace").hidden = view !== "series" || !runs.length;
  byId("prp-workspace").hidden = view !== "prp" || !prpRuns.length;
  byId("show-series").setAttribute("aria-pressed", String(view === "series"));
  byId("show-prp").setAttribute("aria-pressed", String(view === "prp"));
}

function prpValue(value) {
  return Number.isFinite(value) ? prpNumber.format(value) : "—";
}

function prpPercent(value) {
  if (!Number.isFinite(value)) return "—";
  if (value > 0 && value < 0.001) return "<0,001%";
  if (value > 99.999 && value < 100) return ">99,999%";
  return `${prpValue(value)}%`;
}

function prpDevice(name) {
  const match = /^uso-0*(\d+)$/i.exec(name);
  return match ? `УСО‑${match[1]}` : name;
}

function prpCount(row, complete, unknown = row?.unknown) {
  const known = complete && unknown === 0;
  const cell = counts(row?.on_time, row?.eligible, undefined, known && row.eligible ? row.on_time / row.eligible : null);
  if (row && row.eligible && !known) {
    cell.append(node("span", "Неполное покрытие", "prp-cell-note"));
  }
  return cell;
}

function prpSample(sample) {
  const cell = node("td", prpValue(sample?.p99_us == null ? null : sample.p99_us / 1000));
  if (sample?.samples) cell.title = `Измерений ${format(sample.samples)}`;
  return cell;
}

function prpName(text) {
  const cell = node("th", text);
  cell.scope = "row";
  return cell;
}

function prpEmpty(text, columns) {
  const tr = node("tr");
  const cell = node("td", text, "muted");
  cell.colSpan = columns;
  tr.append(cell);
  return tr;
}

function prpMatching(section, phase, subscriber, lane = "") {
  const candidates = phase ? section?.by_phase : section?.by_pair;
  return (candidates || []).filter(row => (!phase || row.phase === phase) && (!subscriber || row.subscriber === subscriber)
    && (!lane || row.lane === lane));
}

function prpGateRow(group, label, phase, subscriber) {
  const scope = phase ? group.phase_gates?.[phase] : group.gates;
  const schedule = scope?.schedule_1_ms;
  const logical = subscriber ? prpMatching(group.logical, phase, subscriber)[0] : scope?.logical_100_ms_all_subscribers;
  const states = subscriber ? (phase ? group.tt6_by_subscriber?.phases?.[phase] : group.tt6_by_subscriber?.total)?.[subscriber]
    : scope?.changed_state_tt6_3_ms_all_subscribers;
  const tr = node("tr");
  tr.append(prpName(label), prpCount(schedule, schedule?.complete),
    node("td", prpValue(schedule?.worst_ns == null ? null : schedule.worst_ns / 1e6)),
    prpCount(logical, subscriber ? logical?.cohort_complete : logical?.complete,
      subscriber ? logical?.unverified_at_100_ms : logical?.unknown), prpCount(states, states?.complete));
  return tr;
}

function prpDeliveryRow(row, label, physical, laneCopies = null) {
  const tr = node("tr");
  tr.append(prpName(label));
  if (physical) tr.append(node("td", `LAN ${row.lane.toUpperCase()}`));
  const duplicate = physical ? laneCopies?.excess_lane_copies : row.extra_logical_copies;
  const unverified = physical ? laneCopies?.lane_duplication_unverified : row.ambiguous_dedup;
  const repetitions = node("td", prpValue(duplicate));
  if (unverified > 0) repetitions.append(node("span", `${format(unverified)} без оценки`, "prp-cell-note"));
  if (!physical && row.application_rejected_extra_copies > 0) {
    repetitions.append(node("span", `${format(row.application_rejected_extra_copies)} отброшено приложением`, "prp-cell-note"));
  }
  if (!physical && row.application_unverified_extra_copies > 0) {
    repetitions.append(node("span", `${format(row.application_unverified_extra_copies)} без проверки в приложении`, "prp-cell-note"));
  }
  if (laneCopies?.unexpected_lane_copies > 0) {
    repetitions.append(node("span", `${format(laneCopies.unexpected_lane_copies)} на отключённом пути`, "prp-cell-note"));
  }
  tr.append(node("td", prpDevice(row.subscriber)),
    prpCount(row, row.cohort_complete, physical ? row.unknown : row.unverified_at_100_ms),
    node("td", prpPercent(row.pdr_pct)), node("td", prpPercent(row.loss_pct)),
    node("td", row.late == null && row.unknown == null ? "—" : `${format(row.late)} / ${format(row.unknown)}`));
  if (physical) tr.append(node("td", format(row.omitted)));
  tr.append(prpSample(row.delay), prpSample(row.jitter), repetitions);
  return tr;
}

function prpTapRows(run, label, phase, subscriber, lane) {
  const taps = prpMatching(run.tap, phase, subscriber, lane);
  const copyKey = row => JSON.stringify([row.subscriber, row.phase, row.lane]);
  const copies = new Map(prpMatching(run.lane_copies, phase, subscriber, lane).map(row => [copyKey(row), row]));
  if (!run.tap && !copies.size) return [prpEmpty(`${label} — хостовые TAP отсутствуют в захвате.`, 11)];
  const covered = !run.tap ? `${label} · без TAP`
    : run.tap_runs < run.runs ? `${label} · TAP в ${run.tap_runs} из ${run.runs}` : label;
  const rows = taps.map(row => prpDeliveryRow(row, covered, true, copies.get(copyKey(row))));
  for (const row of taps) copies.delete(copyKey(row));
  for (const copy of copies.values()) rows.push(prpDeliveryRow({subscriber: copy.subscriber, lane: copy.lane}, covered, true, copy));
  return rows;
}

function prpLoadRows(report, phase) {
  const monitored = report.runs.filter(run => run.background?.loaded_lanes);
  byId("prp-background").hidden = !monitored.length;
  byId("prp-load").replaceChildren(...monitored.map(run => {
    const background = run.background;
    const rates = ["a", "b"].map(lane => prpValue(prpMeasuredRate(run, phase, lane)));
    const tr = node("tr");
    tr.append(prpName(run.name), node("td", prpProfiles[run.condition] || run.condition),
      node("td", prpValue(background.loaded_lanes.length ? background.offered_mbps_per_lane : 0)),
      ...rates.map(rate => node("td", rate)));
    return tr;
  }));
}

function prpMeasuredRate(run, phase, lane) {
  const measured = run.background?.lanes?.[lane]?.measured;
  const window = phase ? measured?.phases?.[phase] : measured;
  return window?.complete === true && Number.isFinite(window.mbps) ? window.mbps : null;
}

const prpPlotMetrics = {
  delivery: ["%", row => fractionPoint(row.pdr_pct, row.delivered, row.eligible)],
  loss: ["%", row => fractionPoint(row.loss_pct, row.lost, row.eligible)],
  delay: ["мс", row => samplePoint(row.delay?.p99_us == null ? null : row.delay.p99_us / 1000, row.delay?.samples)],
  jitter: ["мс", row => samplePoint(row.jitter?.p99_us == null ? null : row.jitter.p99_us / 1000, row.jitter?.samples)],
};

async function renderPrpPlot(report, phase, subscriber, lane) {
  const scope = byId("prp-plot-scope").value;
  const tap = scope === "tap";
  const [unit, measure] = prpPlotMetrics[byId("prp-plot-metric").value];
  const traces = [];
  for (const run of report.runs) {
    const rates = ["a", "b"].map(value => prpMeasuredRate(run, phase, value));
    for (const row of prpMatching(run[scope], phase, subscriber, tap ? lane : "")) {
      const x = tap ? rates[row.lane === "a" ? 0 : 1] : rates.every(Number.isFinite) ? rates[0] + rates[1] : null;
      const group = report.groups[run.group_id];
      const identity = [row.subscriber, row.lane];
      const transport = prpTransports[run.transport] || run.transport;
      const label = [prpDevice(row.subscriber), row.lane && `LAN ${row.lane.toUpperCase()}`,
        group?.label || [transport, prpProfiles[run.condition]].filter(Boolean).join(" · ")].filter(Boolean).join(" · ");
      traces.push({identity, label, conditions: group ? run.group_id : null, x, runId: run.identifier || run.name,
        name: run.name, partial: !row.cohort_complete || row.unknown > 0, measure: measure(row),
        context: `Пригодные TX: ${format(row.eligible)} · без оценки: ${format(row.unknown)}` +
          `<br>LAN A: ${prpValue(rates[0])} · LAN B: ${prpValue(rates[1])} Мбит/с`});
    }
  }
  const axisTitle = tap ? "Фон на выбранной LAN, Мбит/с" : "Суммарный фон на LAN A и B, Мбит/с";
  await loadPlot("prp-load-plot", {label: axisTitle, unit: "Мбит/с"}, unit, traces, {connect: false,
    empty: "Нет подтверждённых наблюдений с измеренным фоном для выбранного среза."});
}

function prpSeparationRows(comparison, phase, lane) {
  const notes = byId("prp-separations");
  const items = (comparison.separations || []).flatMap(({left, right, reasons}) => {
    const visible = (reasons || []).filter(reason => (!phase || !reason.phase || phase === reason.phase)
      && (!lane || !reason.lane || lane === reason.lane));
    return visible.length ? [node("li", `${left} / ${right} · ${visible.map(reason => reason.message || reason.code).join(". ")}`)] : [];
  });
  notes.hidden = items.length === 0;
  notes.querySelector("summary").textContent = `Различия между прогонами · ${format(items.length)} пар`;
  byId("prp-separation-rows").replaceChildren(...items);
  return items.length;
}

async function renderPrp() {
  const report = prpComparisons[byId("prp-series").value]?.report;
  byId("prp-results").hidden = !report;
  if (!report) return;
  const phase = byId("prp-phase").value;
  const subscriber = byId("prp-subscriber").value;
  const lane = byId("prp-lane").value;
  const groups = byId("prp-rows-mode").value === "groups";
  const records = groups ? Object.entries(report.groups).map(([profile, run]) =>
    [`${run.label || prpProfiles[run.condition || profile] || profile} · прогонов ${format(run.runs)}`, run])
    : report.runs.map(run => [[run.name, prpTransports[run.transport] || run.transport].filter(Boolean).join(" · "), run]);
  const receiver = subscriber ? `УСО в фильтре — ${prpDevice(subscriber)}` : "доставка и TT6 у всех ожидаемых УСО";
  byId("prp-gate-scope").textContent = `Расписание относится к КЦ, ${receiver}. Порог TAP по каждой LAN — в отдельной таблице.`;
  byId("prp-gates").replaceChildren(...records.map(([label, run]) => prpGateRow(run, label, phase, subscriber)));
  const logical = records.flatMap(([label, run]) =>
    prpMatching(run.logical, phase, subscriber).map(row => prpDeliveryRow(row, label, false)));
  byId("prp-logical").replaceChildren(...(logical.length ? logical : [prpEmpty("Для выбранного среза нет логических наблюдений.", 9)]));
  const tap = records.flatMap(([label, run]) => prpTapRows(run, label, phase, subscriber, lane));
  byId("prp-tap").replaceChildren(...(tap.length ? tap : [prpEmpty("Для выбранного пути нет наблюдений TAP.", 11)]));
  prpLoadRows(report, phase);
  const comparison = report.comparability || {};
  const differences = prpSeparationRows(comparison, phase, lane);
  const mismatch = !comparison.separations && report.runs.length > 1 &&
    (comparison.same_host_tap_layout === false || comparison.same_tap_qdisc === false);
  byId("prp-status").textContent = [report.publisher, report.stream?.dataset_ref,
    differences ? "Объединены только совместимые повторы." : null,
    mismatch ? "Сопоставимость точек TAP или параметров очередей не подтверждена." : null].filter(Boolean).join(" · ");
  if (analysisView === "prp") await renderPrpPlot(report, phase, subscriber, lane);
}

function prpOptions() {
  const item = prpComparisons[byId("prp-series").value];
  const report = item?.report;
  byId("prp-filters").hidden = !report && prpComparisons.length < 2;
  for (const id of ["prp-rows-mode", "prp-phase", "prp-subscriber", "prp-lane"]) byId(id).parentElement.hidden = !report;
  if (!report) {
    byId("prp-results").hidden = true;
    byId("prp-status").textContent = item?.error || "Подтверждённого расчёта PRP пока нет.";
    return;
  }
  const phase = byId("prp-phase");
  const subscriber = byId("prp-subscriber");
  const prevPhase = phase.value, prevSubscriber = subscriber.value;
  const phases = report.phases.map(([id]) => id);
  phase.replaceChildren(new Option("Все фазы", ""), ...phases.map(id => new Option(prpPhases[id] || id, id)));
  subscriber.replaceChildren(new Option("Все УСО", ""), ...report.subscribers.map(name => new Option(prpDevice(name), name)));
  phase.value = phases.includes(prevPhase) ? prevPhase : "";
  subscriber.value = report.subscribers.includes(prevSubscriber) ? prevSubscriber : "";
  return renderPrp();
}

async function refreshPrp() {
  const select = byId("prp-series");
  const previous = prpComparisons[select.value];
  prpComparisons = [];
  byId("prp-results").hidden = true;
  if (!prpRuns.length) {
    const plot = byId("prp-load-plot");
    if (plot.data) Plotly.purge(plot);
    plot.replaceChildren();
    return;
  }
  byId("prp-filters").hidden = true;
  byId("prp-status").textContent = "Проверяю данные PRP…";
  try {
    const response = await api("/api/prp");
    prpComparisons = response.comparisons || [];
    select.replaceChildren(...prpComparisons.map((item, index) =>
      new Option([item.scenario, item.report?.topology, item.project?.slice(0, 8)].filter(Boolean).join(" · ") || `Серия ${index + 1}`, index)));
    const previousIndex = prpComparisons.findIndex(item => previous?.key ? item.key === previous.key
      : item.scenario === previous?.scenario && item.project === previous?.project);
    select.value = prpComparisons.length ? String(Math.max(0, previousIndex)) : "";
    byId("prp-series-label").hidden = prpComparisons.length < 2;
    await prpOptions();
  } catch (error) {
    byId("prp-status").textContent = error.message;
  }
}

async function refresh() {
  const inventory = await api("/api/runs");
  if (inventory.series_rx_observation !== "capture_end" || inventory.series_method !== "goose-series/v4") {
    throw new Error("Работает предыдущая версия анализатора. Закройте его консоль и снова запустите open-series-review.cmd.");
  }
  const previousPrp = prpRuns.length;
  runs = inventory.runs;
  prpRuns = inventory.prp_runs || [];
  const opened = runs.length + prpRuns.length;
  byId("demo").hidden = !inventory.demo;
  byId("clear").hidden = !opened;
  byId("inventory").hidden = !opened;
  byId("analysis-views").hidden = !runs.length || !prpRuns.length;
  byId("count").textContent = `Открыто ${opened}`;
  byId("runs").replaceChildren(...[...runs, ...prpRuns].map(run => {
    const isPrp = prpRuns.includes(run);
    const item = node("li", [run.name, isPrp ? prpProfiles[run.condition] || "PRP" : "", run.scenario,
      run.identifier.slice(0, 8)].filter(Boolean).join(" · "));
    if (run.error) item.append(node("span", ` · ${run.error}`, "error-text"));
    else if (!isPrp) item.append(anchor("Разбор", detail(run)));
    return item;
  }));
  if (prpRuns.length && (!runs.length || prpRuns.length > previousPrp)) showWorkspace("prp");
  else showWorkspace(!prpRuns.length ? "series" : analysisView);
  clearResults();
  await refreshPrp();
}

async function openFiles(event) {
  const files = [...event.target.files];
  event.target.value = "";
  const archives = files.filter(file => file.name.toLowerCase().endsWith(".zip"));
  const directoryOf = file => file.webkitRelativePath.split("/").slice(0, -1).join("/");
  const compact = new Map(files.filter(file => file.name === "run.json")
    .map(file => [directoryOf(file), []]));
  const prpFolders = new Map(files.filter(file => file.name === "redundancy-manifest.json")
    .map(file => [directoryOf(file), []]));
  for (const file of files) {
    const directory = directoryOf(file);
    const members = compact.get(directory);
    if (members && /^(run\.json|capture\.pcapng|scenario\.(?:goose|json)|[a-z0-9][a-z0-9_-]{0,80}\.csv)$/.test(file.name)) {
      members.push({file, name: file.name});
    }
    const prpFiles = prpFolders.get(directory);
    if (prpFiles && prpMember.test(file.name)) prpFiles.push({file, name: file.name});
    if (file.name === "scheduler.json" && directory.endsWith("/trace")) {
      prpFolders.get(directory.slice(0, -6))?.push({file, name: "trace/scheduler.json"});
    }
  }
  const folderRuns = (folders, route) => Array.from(folders, ([directory, members]) => {
    const header = JSON.stringify(members.map(({file, name}) => ({file: name, bytes: file.size}))) + "\n";
    return {name: directory.split("/").pop() || "Папка прогона", route,
      body: new Blob([header, ...members.map(member => member.file)], {type: "application/octet-stream"})};
  });
  const selected = [
    ...archives.map(file => ({name: file.name, route: "runs", body: file})),
    ...folderRuns(compact, "compact"),
    ...folderRuns(prpFolders, "prp-folder"),
  ];
  if (!selected.length) {
    if (files.length) status.textContent = "Поддерживаются ZIP, папки с run.json и папки PRP с redundancy-manifest.json.";
    return;
  }
  await action("Открываю прогоны…", async () => {
    const errors = [];
    for (const [index, run] of selected.entries()) {
      status.textContent = `Проверяю прогон ${index + 1} из ${selected.length}`;
      try {
        await post(`/api/${run.route}?${new URLSearchParams({name: run.name})}`, run.body);
      } catch (error) {
        errors.push(`${run.name} — ${error.message}`);
      }
    }
    await refresh();
    if (analysisView === "prp") status.textContent = `Открыто PRP-прогонов — ${format(prpRuns.length)}.`;
    else if (runs.length && byId("selection").checkValidity()) await calculateSeries();
    else if (runs.length) status.textContent = "Уточните параметры и нажмите «Рассчитать».";
    if (errors.length) throw new Error(errors.join(" · "));
  });
}

function counts(value, total, tooltip, fraction = (value != null && total > 0 ? value / total : null)) {
  const ratio = fraction != null && total > 0 ? ` (${percentage(fraction)})` : "";
  const data = node("td", value != null && total != null ? `${format(value)} / ${format(total)}${ratio}` : "—");
  if (tooltip) data.title = tooltip;
  return data;
}

function interval(start, end) {
  return start == null || end == null ? "—" : `${start}–${end}`;
}

function pairKey(row) {
  return JSON.stringify([row.publisher, row.subscriber, row.stream, row.gocb_ref, row.dataset_ref, row.conf_rev, row.epoch]);
}

function pairLabel(row) {
  const revision = row.conf_rev == null ? "" : ` · rev. ${row.conf_rev}`;
  const epoch = row.epoch == null ? "" : ` · версия ${row.epoch}`;
  return `${row.publisher} → ${row.subscriber} · ${row.stream}${revision}${epoch}`;
}

function visibleRows() {
  return loadScope.value === "pairs" && pair.value ? rows.filter(row => pairKey(row) === pair.value) : rows;
}

function updatePairs() {
  const choices = new Map();
  for (const row of rows) if (row.publisher && row.subscriber) choices.set(pairKey(row), pairLabel(row));
  pair.replaceChildren(new Option("Все пары", ""), ...[...choices].sort((a, b) => a[1].localeCompare(b[1], "ru"))
    .map(([key, label]) => new Option(label, key)));
}

function dataSetRow(run, data, total = false) {
  const tr = node("tr", undefined, total ? "dataset-total" : "dataset-row");
  const title = total ? "Все DataSet" : `${data.publisher} · ${data.dataset_ref ?? "DataSet не установлен"}`;
  const label = node("th", title, "dataset-cell");
  label.scope = "row";
  const notes = [];
  if (!total && data.conf_rev != null) notes.push(`confRev ${data.conf_rev}`);
  if (!total && data.epoch != null) notes.push(`Версия конфигурации ${data.epoch}`);
  if (notes.length) label.append(node("div", notes.join(" · "), "cell-note"));
  const names = (data.publications || []).map(item => item.stream);
  const publications = node("td", total ? "—" : names.join(", ") || data.stream || "—", "publication-cell");
  const coverage = node("td", totalsStatus[data.status] || "Нет данных");
  const extra = [];
  if (data.unverified_pairs) extra.push(`Не подтверждено пар ${format(data.unverified_pairs)}`);
  if (data.partial_pairs) extra.push(`С неполным окном ${format(data.partial_pairs)}`);
  if (data.no_tx_pairs) extra.push(`Без TX ${format(data.no_tx_pairs)}`);
  if (extra.length) coverage.append(node("div", extra.join(" · "), "cell-note"));
  const name = node("td", run.name);
  if (total && run.capture_tail?.status === "verified") {
    const anchor = run.capture_tail.source === "last_applied" ? "после изменения" : "после завершения сценария";
    const phase = run.traffic_phases ? "Трафик" : "Запись";
    name.append(node("div", `${phase} ${anchor} ≥ ${format(run.capture_tail.seconds)} с`, "cell-note"));
  } else if (total && run.capture_tail?.status === "unverified") {
    name.append(node("div", "Длительность записи после сценария не подтверждена", "cell-note"));
  } else if (total && run.capture_tail?.status === "interrupted") {
    name.append(node("div", "Запись после сценария прервана", "cell-note"));
  }
  if (total && run.capture_tail_confirmed_ms != null) {
    name.append(node("div", `Дозапись после остановки ≥ ${format(run.capture_tail_confirmed_ms)} мс`, "cell-note"));
  }
  tr.append(name, label, publications,
    node("td", `${format(data.measured_pairs)} / ${format(data.expected_pairs)}`),
    counts(data.on_time, data.eligible, "", data.on_time_ratio),
    counts(data.on_time == null || data.late == null ? null : data.on_time + data.late, data.eligible, "", data.observed_ratio),
    node("td", format(data.late)), counts(data.unseen, data.eligible, "", data.unseen_ratio),
    node("td", format(data.excluded_at_edges)), coverage);
  return tr;
}

function renderDatasets() {
  const body = byId("dataset-rows");
  const tableRows = [];
  for (const run of resultRuns) {
    if (run.error) {
      const row = node("tr", undefined, "error-row");
      const error = node("td", run.error);
      error.colSpan = 9;
      row.append(node("td", run.name), error);
      tableRows.push(row);
      continue;
    }
    if (run.summary) tableRows.push(dataSetRow(run, run.summary, true));
    tableRows.push(...(run.datasets || []).map(data => dataSetRow(run, data)));
  }
  body.replaceChildren(...tableRows);
  byId("datasets").hidden = !tableRows.length;
}

function egressMetric(row) {
  const metric = row.egress || {};
  const status = row.egress_utilization_status ?? metric.status ?? "counters_unavailable";
  return {
    status,
    percent: status === "available" ? row.egress_utilization_pct ?? metric.utilization_pct ?? null : null,
    rate: row.egress_total_bps ?? metric.tx_bps ?? null,
    rxRate: row.ingress_total_bps ?? metric.rx_bps ?? null,
    limit: row.egress_utilization_limit_bps ?? metric.limit_bps ?? null,
    duration: metric.window?.duration_s ?? null,
    start: row.egress_utilization_t1_ms ?? null,
    end: row.egress_utilization_t2_ms ?? null,
  };
}

function updateIntervalCell(row) {
  const cell = node("td");
  for (const [key, label] of [["tap", "TAP"], ["application", "Приложение"]]) {
    const metric = row.rx_update_intervals?.[key];
    const value = Number.isFinite(metric?.max_us) ? format(metric.max_us / 1000) : "—";
    const line = node("div", `${label} ${value}`);
    const coverage = {partial: "Частичное покрытие", unverified: "Не подтверждено",
      insufficient_updates: "Меньше двух обновлений"}[metric?.status];
    if (metric) line.title = [coverage, `Интервалов ${format(metric.samples)}`, metric.note].filter(Boolean).join(" · ");
    if (coverage) line.append(node("div", coverage, "cell-note"));
    cell.append(line);
  }
  return cell;
}

function renderTable(visible) {
  const timing = {passed: "В срок", failed: "Нарушено", unverified: "Не подтверждено", not_applicable: "Неприменимо"};
  const qualityReasons = {
    capture_counters: "Потери захвата или неполные счётчики",
    receiver_without_source: "RX без TX",
    receiver_ambiguous: "Неоднозначный RX",
    ambiguous_source_frames: "Неоднозначный TX",
    negative_timestamp_matches: "Отрицательная задержка",
    receiver_possible_pre_capture: "Возможен RX из очереди до старта захвата",
    receiver_incomplete_source_coverage: "Для части RX начало захвата TX неполное",
  };
  byId("rows").replaceChildren(...visible.map(row => {
    const tr = node("tr");
    tr.id = row.uiKey;
    tr.append(node("td", `${row.name} · ${row.identifier.slice(0, 8)}`));
    const label = node("td", row.publisher && row.subscriber ? pairLabel(row) : "—", "pair-cell");
    if (row.dataset_ref) label.append(node("div", row.dataset_ref, "cell-note"));
    tr.append(label);
    if (row.error) {
      tr.className = "error-row";
      const cell = node("td", row.error);
      cell.colSpan = 14;
      tr.append(cell);
    } else {
      const observation = row.tap_observation || {};
      const windows = node("td");
      windows.append(node("div", `Запрос ${interval(row.t1, row.t2)}`),
        node("div", `Пригодные TX ${interval(row.observation_tx_t1_ms, row.observation_tx_t2_ms)}`),
        node("div", `Конец RX ${row.observation_rx_end_ms ?? "—"}`, "cell-note"));
      windows.title = `Окно скорости ${interval(row.rate_t1_ms, row.rate_t2_ms)} мс. ` +
        `Конец наблюдения RX ${row.observation_rx_end_ms ?? "—"} мс от начала записи.`;
      const rate = node("td", `${format(row.offered_kbps)} / ${format(row.egress_kbps)}`);
      rate.title = `TX / RX в окне скорости ${format(row.rate_window_tx_frames)} / ${format(row.rate_window_rx_frames)} кадров. ` +
        `L2-байты когорты TX и сопоставленных RX ${format(row.cohort_tx_l2_bytes)} / ${format(row.cohort_rx_l2_bytes)}.`;
      const utilization = egressMetric(row);
      const reasons = {no_egress_limit: "Выходной лимит не задан", limit_unverified: "Лимит не подтверждён",
        counters_unavailable: "Нет счётчиков TAP", discontinuous: "Разрыв счётчиков TAP"};
      const totalPort = node("td", utilization.percent == null ? reasons[utilization.status] || "Нет данных" :
        portPercent(utilization.percent));
      const kbps = bps => bps == null ? "—" : format(bps / 1000);
      if (utilization.rate != null || utilization.limit != null) {
        totalPort.append(node("div", `${kbps(utilization.rate)} / ${kbps(utilization.limit)} кбит/с`));
      }
      if (utilization.rxRate != null) totalPort.append(node("div", `RX ${kbps(utilization.rxRate)} кбит/с`, "cell-note"));
      if (row.offered_background_pct != null) {
        totalPort.append(node("div", `Задание фона: ${format(row.offered_background_pct)}% · ${format(row.background_nominal_kbps)} кбит/с`, "cell-note"));
      }
      totalPort.append(node("div", generatorLabel(row), "cell-note"));
      for (const port of row.transit_ports || []) {
        const pct = port.utilization_pct == null ? "нет подтверждённого процента" : portPercent(port.utilization_pct);
        totalPort.append(node("div", `${port.line} · ${port.tap} TX: ${pct}`, "cell-note"));
      }
      const counterWindow = utilization.start != null && utilization.end != null
        ? `${interval(utilization.start, utilization.end)} мс`
        : (utilization.duration != null ? `${format(utilization.duration)} с` : "");
      if (counterWindow) {
        const scope = row.tap_counter_scope === "active" ? " активной фазы" : "";
        totalPort.append(node("div", `Счётчики${scope} ${counterWindow}`, "cell-note"));
      }
      totalPort.title = `${row.target_tap ?? ""} · Весь TX за интервал счётчиков TAP. Границы в мс от начала захвата.`;
      const n = observation.quality_ok ? observation.eligible : null;
      const frames = counts(observation.observed, n, `В срок после t2: ${format(observation.receiver_on_time_after_t2)}. ` +
        `Исключено на краях: ${format(observation.excluded_at_edges)}.`, observation.delivery_ratio ?? null);
      const allFrames = counts(observation.observed == null ? null : observation.observed + observation.receiver_after_deadline, n,
        `Доставлено поздно: ${format(observation.receiver_after_deadline)}. ` +
        `Поздно после t2: ${format(observation.receiver_late_after_t2)}.`, observation.delivery_observed_ratio ?? null);
      if (n && observation.receiver_after_deadline) {
        const late = `Поздно ${format(observation.receiver_after_deadline)} / ${format(n)}`;
        const ratio = observation.receiver_late_ratio == null ? "" : ` (${percentage(observation.receiver_late_ratio)})`;
        allFrames.append(node("div", late + ratio, "cell-note"));
      }
      if (n && observation.receiver_on_time_after_t2) {
        frames.append(node("div", `После t2 ${format(observation.receiver_on_time_after_t2)}`, "cell-note"));
      }
      if (n && observation.receiver_late_after_t2) {
        allFrames.append(node("div", `Поздно после t2 ${format(observation.receiver_late_after_t2)}`, "cell-note"));
      }
      const unseen = counts(observation.receiver_unseen, n,
        `RX отсутствует к ${row.observation_rx_end_ms ?? "—"} мс от начала записи. ` +
          `Для включения TX требуется ${format(observation.rx_followup_required_ms)} мс наблюдения.`,
        observation.receiver_unseen_ratio ?? null);
      if (observation.rx_followup_min_ms != null) {
        unseen.append(node("div", `Мин. наблюдение ${format(observation.rx_followup_min_ms)} мс`, "cell-note"));
      }
      const flags = (observation.quality_reasons || []).map(code => qualityReasons[code] || code);
      if (row.tap_note) flags.push(row.tap_note);
      if (observation.reason) flags.push(observation.reason);
      if (observation.partial_coverage) flags.push("Неполное окно TX");
      if (observation.excluded_at_edges) flags.push(`Исключено на краях ${format(observation.excluded_at_edges)}`);
      if (observation.eligible === 0 && !observation.reason) flags.push("Нет пригодных TX");
      if (!observation.quality_ok && !flags.length) flags.push("Качество TAP не подтверждено");
      if (row.qos_policy_stable === false) flags.push("Состояние QoS различается между снимками");
      const notes = (observation.quality_notes || []).map(code => qualityReasons[code] || code);
      const quality = node("td", [...flags, ...notes].join(" · ") || "Пригодно");
      const schedule = node("td", timing[row.schedule_1ms_status] || "—");
      if (row.schedule_1ms_worst_ns != null) {
        schedule.title = `Максимальное опоздание за весь сценарий ${format(row.schedule_1ms_worst_ns / 1e6)} мс.`;
      }
      const states = counts(row.changes_3ms, row.changes, row.tt6_note || (row.changes ?
        `Поздно: ${row.changes_late}. Нет приёма: ${row.changes_unseen}. Не подтверждено: ${row.changes_unverified}.` : ""));
      if (row.tap_100ms_status) frames.append(node("div", `Проверка TAP · ${timing[row.tap_100ms_status] || "—"}`, "cell-note"));
      states.append(node("div", timing[row.tt6_3ms_status] || "—"));
      const line = [node("td", format(row.period_ms)), windows, node("td", format(row.fps)), rate, totalPort, frames, allFrames,
        unseen, states,
        node("td", format(observation.delay?.p99_us)), node("td", format(observation.jitter_abs?.p99_us)),
        updateIntervalCell(row), schedule, quality];
      tr.append(...line);
    }
    const links = node("td");
    if (!row.error) links.append(anchor("Разбор", detail(row, row)), anchor("PCAPNG", `/run/${row.identifier}/capture`));
    else if (!runs.find(run => run.identifier === row.identifier)?.error) links.append(anchor("Разбор", detail(row)));
    tr.append(links);
    return tr;
  }));
  byId("results").hidden = !visible.length;
}

const percent = value => value == null ? null : 100 * value;
const publishedRatio = (value, total) => total > 0 && value != null ? value / total : null;
const chartText = value => String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");

function asdrCell(metric) {
  if (!metric || metric.eligible == null || metric.eligible === 0) {
    return node("td", {not_applicable: "Не применимо", no_subscribers: "Нет подписчиков",
      no_tx: "Нет пригодных TX", no_events: "Нет изменений"}[metric?.status] ?? "Не подтверждено");
  }
  const cell = counts(metric.on_time, metric.eligible, "", metric.on_time_ratio ?? null);
  const outcomes = [];
  if (metric.failed != null) outcomes.push(`Вне срока ${format(metric.failed)}`);
  if (metric.unknown) outcomes.push(`Не подтверждено ${format(metric.unknown)}`);
  if (metric.status === "partial" || metric.status === "unverified") outcomes.push("Неполная выборка");
  if (outcomes.length) cell.append(node("div", outcomes.join(" · "), "cell-note"));
  if (metric.on_time_ratio == null && metric.lower_ratio != null && metric.upper_ratio != null) {
    cell.append(node("div", `В наблюдаемой выборке ${percentage(metric.lower_ratio)}–${percentage(metric.upper_ratio)}`, "cell-note"));
  }
  return cell;
}

function renderAsdr() {
  const records = resultRuns.flatMap(run => (run.asdr?.publications || []).map(publication => {
    const tr = node("tr");
    const label = node("td", `${publication.publisher} · ${publication.stream}`, "pair-cell");
    const details = [publication.dataset_ref, publication.epoch == null ? null : `Версия ${publication.epoch}`].filter(Boolean);
    if (details.length) label.append(node("div", details.join(" · "), "cell-note"));
    const subscribers = (publication.expected_subscribers || []).map(subscriber => typeof subscriber === "string"
      ? subscriber : subscriber.name ?? subscriber.subscriber).filter(Boolean);
    tr.append(node("td", run.name), label, node("td", subscribers.join(", ") || "—", "publication-cell"),
      asdrCell(publication.frame), asdrCell(publication.state));
    return tr;
  }));
  byId("asdr-rows").replaceChildren(...records);
  byId("asdr").hidden = records.length === 0;
}

const timelineMetrics = {
  on_time: ["Доля кадров за 100 мс", point => publishedRatio(point.on_time, point.eligible)],
  observed: ["Доля кадров к концу наблюдения", point => publishedRatio(point.on_time + point.late, point.eligible)],
  unseen: ["Доля кадров без RX к концу", point => publishedRatio(point.unseen, point.eligible)],
};

function timelineLabel(row, datasets) {
  if (!datasets) return pairLabel(row);
  const revision = row.conf_rev == null ? "" : ` · rev. ${row.conf_rev}`;
  const epoch = row.epoch == null ? "" : ` · версия ${row.epoch}`;
  return `${row.publisher} · ${row.dataset_ref || "DataSet не установлен"}${revision}${epoch}`;
}

async function timelinePlot(id, ranges, series, datasets, measure, unit) {
  const plot = byId(id);
  const traces = [];
  const x = ranges.map(([start, end]) => (start + end) / 2000);
  for (const [index, row] of series.entries()) {
    const data = row.timeline || [];
    const y = data.map(point => {
      const value = point?.eligible > 0 ? measure(point) : null;
      return Number.isFinite(value) ? value : null;
    });
    if (!y.some(value => value !== null)) continue;
    const color = palette[index % palette.length];
    traces.push({type: "scatter", name: chartText(timelineLabel(row, datasets)), mode: "lines+markers",
      x, y, connectgaps: false, line: {color, width: 2}, marker: {color, size: 6,
        symbol: data.map(point => point?.partial ? "circle-open" : "circle")},
      customdata: data.map((point, index) => {
        const range = ranges[index];
        return [range[0] / 1000, range[1] / 1000, point?.eligible, point?.on_time, point?.late,
          point?.unseen, point?.delay_samples, point?.partial ? "Частичное покрытие" : "Покрытие подтверждено"];
      }),
      hovertemplate: `TX [%{customdata[0]:.3f}, %{customdata[1]:.3f}) с<br>%{y:.3f} ${unit}` +
        "<br>N %{customdata[2]} · в срок %{customdata[3]} · поздно %{customdata[4]} · без RX %{customdata[5]}" +
        "<br>Задержек %{customdata[6]} · %{customdata[7]}<extra>%{fullData.name}</extra>"});
  }
  if (!traces.length) {
    if (plot.data) Plotly.purge(plot);
    plot.replaceChildren(node("p", "Нет подтверждённых точек для этого графика.", "muted"));
    return;
  }
  const axis = {gridcolor: "#e1e9ef", zeroline: false, automargin: true, showline: true, linecolor: "#a6bac9"};
  const layout = {height: Math.min(480, 320 + Math.max(0, traces.length - 2) * 20),
    margin: {l: 54, r: 18, t: 26, b: 55}, paper_bgcolor: "#fff", plot_bgcolor: "#fff",
    font: {family: "Segoe UI, sans-serif", color: "#274358", size: 11}, hovermode: "closest",
    legend: {orientation: "h", x: 0, y: -0.3, yanchor: "top"},
    xaxis: {...axis, title: {text: "Время от начала записи, с"}, range: [ranges[0][0] / 1000, ranges.at(-1)[1] / 1000]},
    yaxis: {...axis, title: {text: unit}, ...(unit === "%" ? {range: [-3, 103]} : {rangemode: "tozero"})}};
  const config = {responsive: true, displaylogo: false, scrollZoom: false,
    toImageButtonOptions: {filename: `goose-${id}`, scale: 2}, modeBarButtonsToRemove: ["lasso2d", "select2d"]};
  if (plot.data) await Plotly.react(plot, traces, layout, config);
  else {
    plot.replaceChildren();
    await Plotly.newPlot(plot, traces, layout, config);
  }
}

function updateTimelineRuns() {
  const choices = resultRuns.filter(run => !run.error && run.timeline_bins_ms?.length);
  const select = byId("timeline-run");
  const selected = select.value;
  select.replaceChildren(...choices.map(run => new Option(run.name, run.identifier)));
  if (choices.some(run => run.identifier === selected)) select.value = selected;
  byId("chronology").hidden = choices.length === 0;
}

async function renderTimeline() {
  const run = resultRuns.find(run => run.identifier === byId("timeline-run").value);
  if (!run || !run.timeline_bins_ms?.length) return;
  const datasets = byId("timeline-scope").value === "datasets";
  const series = datasets ? run.datasets : run.rows;
  const [title, ratio] = timelineMetrics[byId("timeline-metric").value];
  byId("timeline-delivery-title").textContent = title;
  await Promise.all([
    timelinePlot("timeline-delivery", run.timeline_bins_ms, series, datasets, point => percent(ratio(point)), "%"),
    timelinePlot("timeline-delay", run.timeline_bins_ms, series, datasets, point => point.p99_us, "мкс"),
  ]);
}

function fractionPoint(value, numerator, denominator) {
  return {value, detail: `${format(numerator)} / ${format(denominator)} наблюдений`};
}

function samplePoint(value, samples) {
  return {value, detail: `Измерений: ${format(samples)}`};
}

const seriesAxes = {
  nominal: {label: "Предложенный фон, % лимита порта назначения", unit: "%", value: (row, run) =>
    row?.offered_background_pct ?? run?.load_control?.offered_background_pct ?? null,
    conditions: row => row.background_conditions, level: run => run?.load_control?.offered_background_pct},
  fps: {label: "TX GOOSE, кадр/с", unit: "кадр/с", value: row => row.fps},
  offered: {label: "TX GOOSE, кбит/с", unit: "кбит/с", value: row => row.offered_kbps},
  background: {label: "Фон по счётчику генератора, кбит/с", unit: "кбит/с", value: (row, run) =>
    row?.background_offered_kbps ?? run?.background?.offered_kbps ?? run?.study_background?.measured_kbps ?? null,
    conditions: row => row.background_conditions, level: run => run?.background?.nominal_kbps ?? run?.study_background?.target_kbps},
  "port-rate": {label: "Весь TX выхода TAP, кбит/с", unit: "кбит/с", value: row => {
    const rate = egressMetric(row).rate;
    return rate == null ? null : rate / 1000;
  }},
  load: {label: "Загрузка выхода TAP, % лимита", unit: "% лимита", value: row => egressMetric(row).percent},
};

const seriesPlots = {
  observed: ["%", row => fractionPoint(percent(row.observed_ratio), row.delivered, row.eligible)],
  loss: ["%", row => fractionPoint(percent(row.unseen_ratio), row.unseen, row.eligible)],
  delay: ["мкс", row => samplePoint(row.p99_us, row.delay_samples)],
  jitter: ["мкс", row => samplePoint(row.jitter_p99_us, row.jitter_samples)],
  on_time: ["%", row => fractionPoint(percent(row.on_time_ratio), row.on_time, row.eligible)],
  p50: ["мкс", row => samplePoint(row.p50_us, row.delay_samples)],
  delay_max: ["мкс", row => samplePoint(row.delay_max_us, row.delay_samples)],
  peak: ["кбит/с", row => ({value: row.peak_kbps})],
  load: ["% лимита", row => ({value: row.utilization_pct})],
  tt6: ["%", row => fractionPoint(percent(publishedRatio(row.changes_3ms, row.changes)), row.changes_3ms, row.changes)],
};

function addKnown(first, second) {
  return first == null || second == null ? null : first + second;
}

function seriesLabel(label, run, axis) {
  if (axis !== seriesAxes.nominal) return label;
  const control = run?.load_control || {};
  const topology = control.topology_label ||
    (control.ovs_bridge_count ? `Мостов OVS: ${control.ovs_bridge_count}` : "");
  return topology ? `${topology} · ${label}` : label;
}

function generatorLabel(control) {
  if (control.load_level_status === "off") return "Генератор выключен";
  if (control.generator_measured_kbps == null) return "Фактическая подача неизвестна — нет итогового счётчика";
  const status = {below_target: "ниже задания", above_target: "выше задания", within_tolerance: "в допуске"}[control.load_level_status];
  const percent = control.generator_measured_pct == null ? "" : `${format(control.generator_measured_pct)}% · `;
  return `Подано: ${percent}${format(control.generator_measured_kbps)} кбит/с${status ? " · " + status : ""}`;
}

function pointLoad(axis, run, portRows) {
  if (axis !== seriesAxes.nominal) return {};
  const control = run?.load_control || {};
  const outputs = new Map(portRows.map(row => [row.subscriber, egressMetric(row).percent]));
  const ports = [...outputs].map(([name, value]) => `${chartText(name)}: ${value == null ? "неизвестно" : portPercent(value)}`);
  return {loadStatus: control.load_level_status || "unknown",
    loadDetail: `${generatorLabel(control)}<br>Измеренный выход · ${ports.join(", ") || "неизвестно"}`};
}

function portPercent(value) {
  return value.toLocaleString("ru-RU", {maximumFractionDigits: 6}) + "%";
}

function pairSeriesPoints(visible, axis) {
  const runsById = new Map(resultRuns.map(run => [run.identifier, run]));
  return visible.filter(row => !row.error && row.publisher && row.subscriber).map(row => {
    const o = row.tap_observation || {};
    const run = runsById.get(row.identifier);
    return {
      identity: pairKey(row), label: seriesLabel(pairLabel(row), run, axis), conditions: axis.conditions ? axis.conditions(row) : row.conditions,
      name: row.name, runId: row.identifier, uiKey: row.uiKey, x: axis.value(row, run), level: axis.level?.(run),
      ...pointLoad(axis, run, [row]),
      route: row.background_route, components: row.condition_components,
      partial: o.partial_coverage === true || !o.quality_ok || row.qos_policy_stable === false,
      context: `Пригодные TX: ${format(o.eligible)} · исключено: ${format(o.excluded_at_edges)}`,
      values: {eligible: o.eligible, delivered: addKnown(o.observed, o.receiver_after_deadline),
        on_time: o.observed, unseen: o.receiver_unseen, observed_ratio: o.delivery_observed_ratio,
        unseen_ratio: o.receiver_unseen_ratio, on_time_ratio: o.delivery_ratio,
        p50_us: o.delay?.p50_us, p99_us: o.delay?.p99_us, delay_max_us: o.delay?.max_us, delay_samples: o.delay?.samples,
        jitter_p99_us: o.jitter_abs?.p99_us, jitter_samples: o.jitter_abs?.samples,
        peak_kbps: row.peak_kbps, utilization_pct: egressMetric(row).percent, changes_3ms: row.changes_3ms, changes: row.changes},
    };
  });
}

function datasetSeriesPoints(axis) {
  return resultRuns.flatMap(run => (run.datasets || []).map(dataset => {
    const metrics = dataset.load_metrics || {};
    const identity = [dataset.publisher, dataset.dataset_ref, dataset.conf_rev, dataset.epoch, dataset.fields,
      dataset.publications?.map(publication => [publication.stream, publication.gocb_ref])];
    const portRows = (run.rows || []).filter(r => r.publisher === dataset.publisher && r.dataset_ref === dataset.dataset_ref
      && r.conf_rev === dataset.conf_rev && r.epoch === dataset.epoch);
    return {
      identity, label: seriesLabel(timelineLabel(dataset, true), run, axis), conditions: axis.conditions ? axis.conditions(metrics) : metrics.conditions,
      name: run.name, runId: run.identifier, x: axis.value(metrics, run), level: axis.level?.(run),
      ...pointLoad(axis, run, portRows),
      route: metrics.background_route, components: metrics.condition_components,
      partial: dataset.status !== "available" || metrics.partial_coverage === true,
      context: `Пар подтверждено: ${format(dataset.measured_pairs)} / ${format(dataset.expected_pairs)}`,
      values: {...metrics, eligible: dataset.eligible, delivered: addKnown(dataset.on_time, dataset.late),
        on_time: dataset.on_time, unseen: dataset.unseen, observed_ratio: dataset.observed_ratio,
        unseen_ratio: dataset.unseen_ratio, on_time_ratio: dataset.on_time_ratio},
    };
  }));
}

function distinguishBackgroundRoutes(points) {
  const routes = new Map();
  const keyOf = point => JSON.stringify([point.identity, point.conditions]);
  for (const point of points) {
    if (!(point.x > 0) || !point.conditions || !point.route) continue;
    const key = keyOf(point);
    if (!routes.has(key)) routes.set(key, new Set());
    routes.get(key).add(point.route);
  }
  return points.map(point => {
    const known = routes.get(keyOf(point));
    const route = point.x === 0 && known?.size === 1 ? [...known][0] : point.route;
    return {...point, conditions: point.conditions && route ? JSON.stringify([point.conditions, route]) : null};
  });
}

function loadDifferences(points, background) {
  const componentLabels = {topology: "топология", transport: "транспорт", ovs: "настройки OVS", scenario: "сценарий",
    runtime: "среда запуска", publication: "параметры публикации", observation: "условия наблюдения",
    publication_rate: "частота публикации", traffic: "фоновая нагрузка"};
  const identities = new Map();
  const reasons = new Set();
  for (const point of points) {
    if (!Number.isFinite(point.x)) continue;
    const key = JSON.stringify(point.identity);
    if (!identities.has(key)) identities.set(key, []);
    identities.get(key).push(point);
  }
  for (const series of identities.values()) {
    if (new Set(series.map(point => point.runId)).size < 2) continue;
    if (series.some(point => !point.conditions)) reasons.add("неподтверждённая сопоставимость");
    if (new Set(series.map(point => point.conditions)).size === 1) continue;
    const ignored = background ? "traffic" : "publication_rate";
    for (const [component, label] of Object.entries(componentLabels)) {
      if (component === ignored) continue;
      const values = series.map(point => point.components?.[component]).filter(value => value != null);
      if (new Set(values.map(value => JSON.stringify(value))).size > 1) reasons.add(label);
    }
    if (background && new Set(series.map(point => point.route).filter(Boolean)).size > 1) reasons.add("путь фоновой нагрузки");
  }
  return [...reasons];
}

async function loadPlot(id, axisConfig, unit, points, {connect = true, empty = "Нет подтверждённых точек для этого графика."} = {}) {
  const plot = byId(id);
  const groups = new Map();
  const seriesByIdentity = new Map();
  for (const point of points) {
    if (!Number.isFinite(point.x) || !Number.isFinite(point.measure.value)) continue;
    const identity = JSON.stringify(point.identity);
    const key = JSON.stringify([identity, point.conditions || point.runId]);
    if (!groups.has(key)) {
      groups.set(key, []);
      seriesByIdentity.set(identity, (seriesByIdentity.get(identity) || 0) + 1);
    }
    groups.get(key).push(point);
  }
  const traces = [];
  let index = 0;
  for (const group of groups.values()) {
    group.sort((left, right) => left.x - right.x);
    const first = group[0];
    const runsInSeries = new Set(group.map(point => point.runId)).size;
    const differentSettings = seriesByIdentity.get(JSON.stringify(first.identity)) > 1;
    const distinctLoads = new Set(group.map(point => point.level ?? point.x)).size === group.length;
    const nominalAxis = axisConfig === seriesAxes.nominal;
    const line = !nominalAxis && connect && first.conditions && distinctLoads && group.length > 1 && group.every(point => !point.partial);
    const color = palette[index++ % palette.length];
    const label = differentSettings && connect ? `${first.label} · ${first.name}` : first.label;
    if (nominalAxis && connect && first.conditions) {
      const byLoad = new Map();
      for (const point of group) {
        if (!byLoad.has(point.x)) byLoad.set(point.x, []);
        if (!point.partial && ["within_tolerance", "off"].includes(point.loadStatus)) {
          byLoad.get(point.x).push(point.measure.value);
        }
      }
      if (byLoad.size > 1) {
        const median = values => {
          if (!values.length) return null;
          values.sort((a, b) => a - b);
          const middle = Math.floor(values.length / 2);
          return values.length % 2 ? values[middle] : (values[middle - 1] + values[middle]) / 2;
        };
        traces.push({type: "scatter", x: [...byLoad.keys()], y: [...byLoad.values()].map(median),
          mode: "lines", connectgaps: false, line: {color, width: 2}, hoverinfo: "skip", showlegend: false});
      }
    }
    traces.push({type: "scatter", name: chartText(label),
      x: group.map(point => point.x), y: group.map(point => point.measure.value),
      mode: line ? "lines+markers" : "markers", connectgaps: false,
      line: {color, width: 2}, marker: {color, size: 8, symbol: group.map(point => {
        if (nominalAxis && ["below_target", "above_target"].includes(point.loadStatus)) return "x";
        if (nominalAxis && point.loadStatus === "unknown") return "diamond-open";
        return point.partial ? "circle-open" : "circle";
      })},
      customdata: group.map(point => [point.uiKey || "", chartText(point.name), point.measure.detail || "",
        [point.context, point.loadDetail].filter(Boolean).join("<br>"),
        point.partial ? "Частичное покрытие или неподтверждённые условия" : "Покрытие подтверждено", runsInSeries,
        Number.isFinite(point.level) ? ` · повторов уровня: ${new Set(group.filter(other => other.level === point.level)
          .map(other => other.runId)).size}` : ""]),
      hovertemplate: `%{customdata[1]}<br>%{x:.3f} ${axisConfig.unit}<br>%{y:.3f} ${unit}` +
        "<br>%{customdata[2]}<br>%{customdata[3]}<br>Прогонов в ряду: %{customdata[5]}%{customdata[6]}" +
        "<br>%{customdata[4]}<extra>%{fullData.name}</extra>"});
  }
  if (!traces.length) {
    if (plot.data) Plotly.purge(plot);
    plot.replaceChildren(node("p", empty, "muted"));
    return;
  }
  const axis = {gridcolor: "#e1e9ef", zeroline: false, automargin: true, showline: true, linecolor: "#a6bac9"};
  const layout = {height: Math.min(475, 300 + Math.max(0, traces.length - 2) * 20),
    margin: {l: 54, r: 18, t: 26, b: 55}, paper_bgcolor: "#fff", plot_bgcolor: "#fff",
    font: {family: "Segoe UI, sans-serif", color: "#274358", size: 11}, hovermode: "closest",
    legend: {orientation: "h", x: 0, y: -0.3, yanchor: "top"},
    xaxis: {...axis, title: {text: axisConfig.label}, rangemode: "tozero"},
    yaxis: {...axis, title: {text: unit}, ...(unit === "%" ? {range: [-3, 103]} : {rangemode: "tozero"})}};
  const config = {responsive: true, displaylogo: false, scrollZoom: false,
    toImageButtonOptions: {filename: `goose-${id}`, scale: 2},
    modeBarButtonsToRemove: ["sendDataToCloud", "lasso2d", "select2d"]};
  if (plot.data) {
    await Plotly.react(plot, traces, layout, config);
  } else {
    plot.replaceChildren();
    await Plotly.newPlot(plot, traces, layout, config);
    plot.on("plotly_click", event => {
      const selected = event.points[0]?.customdata?.[0];
      if (!selected) return;
      byId("rows").querySelectorAll("tr").forEach(tr => tr.classList.toggle("selected", tr.id === selected));
      byId(selected)?.scrollIntoView({block: "nearest"});
    });
  }
}

async function renderPairs() {
  const visible = visibleRows();
  renderTable(visible);
  const datasets = loadScope.value === "datasets";
  byId("load-pair").hidden = datasets;
  const hasBackground = resultRuns.some(run => Number.isFinite(seriesAxes.background.value(null, run))) ||
    rows.some(row => Number.isFinite(row.background_offered_kbps));
  loadAxis.querySelector('[value="background"]').disabled = !hasBackground;
  for (const select of [loadAxis, secondaryMetric]) {
    for (const option of select.querySelectorAll("[data-pair-only]")) option.disabled = datasets;
    if (select.selectedOptions[0].disabled) select.selectedIndex = 0;
  }
  const axis = seriesAxes[loadAxis.value];
  const rawPoints = datasets ? datasetSeriesPoints(axis) : pairSeriesPoints(visible, axis);
  const variesBackground = ["background", "nominal"].includes(loadAxis.value);
  const points = variesBackground ? distinguishBackgroundRoutes(rawPoints) : rawPoints;
  byId("plots").hidden = !points.length;
  if (!points.length) return;
  const measured = points.filter(point => Number.isFinite(point.x));
  const reasons = loadDifferences(points, variesBackground);
  byId("load-note").textContent = `Ось X подтверждена для ${format(measured.length)} из ${format(points.length)} точек. ` +
    "Пустые маркеры отмечают неполное покрытие. Разные условия отображаются отдельными рядами." +
    (reasons.length ? ` Причины разделения — ${reasons.join(", ")}.` : "") +
    (loadAxis.value === "nominal" ? " × — подача вне допуска ±5% от задания. ◇ — нет измерения подачи. Линия соединяет медианы подтверждённых уровней, включая контроль с выключенным генератором."
      : loadAxis.value === "background" ? " Фон характеризует интервал работы генератора."
      : ["port-rate", "load"].includes(loadAxis.value) ? " Скорость выхода относится к интервалу счётчиков TAP." : "");
  const targets = ["observed", "loss", "delay", "jitter"].map(metric => [`plot-${metric}`, metric]);
  targets.push(["plot-extra", secondaryMetric.value]);
  await Promise.all(targets.map(([id, metric]) => {
    const [unit, measure] = seriesPlots[metric];
    return loadPlot(id, axis, unit, points.map(point => ({...point, measure: measure(point.values)})));
  }));
}

async function calculateSeries() {
  status.textContent = `Пересчитываю ${runs.length} архивов по PCAPNG и журналам…`;
  const query = new URLSearchParams({scope: "all", rx_observation_mode: "capture_end", mode: mode.value, t1: byId("t1").value,
    t2: byId("t2").value});
  const data = await api(`/api/series?${query}`);
  resultRuns = data.runs;
  rows = resultRuns.flatMap(run => {
    if (run.error) return [{identifier: run.identifier, name: run.name, error: run.error}];
    return (run.rows || []).map(row => ({identifier: run.identifier, name: run.name, ...row}));
  });
  rows.forEach((row, index) => { row.uiKey = `pair-result-${index}`; });
  updatePairs();
  renderDatasets();
  renderAsdr();
  updateTimelineRuns();
  await Promise.all([renderPairs(), renderTimeline()]);
  const measured = rows.filter(row => row.tap_observation?.quality_ok && row.tap_observation.eligible > 0).length;
  byId("result-note").textContent = `Пар с пригодными TX: ${format(measured)}. ` +
    "Неполное покрытие отмечено в таблице и пустыми маркерами.";
  status.textContent = "Расчёт завершён.";
}

for (const id of ["files", "folder"]) byId(id).addEventListener("change", openFiles);
byId("show-series").addEventListener("click", () => {
  showWorkspace("series");
  if (!resultRuns.length && byId("selection").checkValidity()) action("Готовлю расчёт…", calculateSeries);
});
byId("show-prp").addEventListener("click", () => {
  showWorkspace("prp");
  status.textContent = `Открыто PRP-прогонов — ${format(prpRuns.length)}.`;
  renderPrp().catch(prpPlotError);
});
function prpPlotError(error) {
  byId("prp-status").textContent = error.message;
}
byId("prp-filters").addEventListener("submit", event => event.preventDefault());
byId("prp-series").addEventListener("change", () => Promise.resolve(prpOptions()).catch(prpPlotError));
for (const id of ["prp-rows-mode", "prp-phase", "prp-subscriber", "prp-lane", "prp-plot-scope", "prp-plot-metric"]) {
  byId(id).addEventListener("change", () => renderPrp().catch(prpPlotError));
}
byId("demo").addEventListener("click", () => action("Проверяю демонстрационные архивы…", async () => {
  await post("/api/demo");
  await refresh();
  showWorkspace("series");
  if (runs.length && byId("selection").checkValidity()) await calculateSeries();
}));
byId("clear").addEventListener("click", () => action("Очищаю список…", async () => {
  await post("/api/clear");
  await refresh();
  status.textContent = "Откройте архивы отдельных прогонов или папку с ними.";
}));
byId("selection").addEventListener("change", () => {
  byId("limits").hidden = mode.value !== "manual";
  clearResults();
  status.textContent = "Параметры изменены. Нажмите «Рассчитать».";
});
byId("selection").addEventListener("submit", event => {
  event.preventDefault();
  clearResults();
  action("Готовлю расчёт…", calculateSeries);
});
for (const select of [pair, secondaryMetric, loadScope, loadAxis]) select.addEventListener("change", () => {
  action("Обновляю графики…", async () => {
    await renderPairs();
    status.textContent = "Расчёт завершён.";
  });
});
for (const id of ["timeline-run", "timeline-scope", "timeline-metric"]) {
  byId(id).addEventListener("change", () => action("Обновляю графики…", async () => {
    await renderTimeline();
    status.textContent = "Расчёт завершён.";
  }));
}
byId("csv").addEventListener("click", () => {
  const keys = ["identifier", "name", "flow_id", "publisher", "subscriber", "stream", "dataset_ref", "gocb_ref", "conf_rev", "epoch",
    "tx_selection_mode", "rx_observation_mode", "observation_tx_t1_ms", "observation_tx_t2_ms", "observation_rx_end_ms",
    "rx_followup_min_ms", "rx_followup_required_ms", "receiver_late_ratio", "receiver_unseen_ratio",
    "receiver_on_time_after_t2", "receiver_late_after_t2",
    "capture_tail_requested_ms", "capture_tail_confirmed_ms",
    "source_tap", "target_tap", "pcapng_sha256", "period_ms", "fields",
    "series_method", "delivery_method", "network_wait_ms",
    "t1", "t2", "effective_tx_t1_ms", "effective_tx_t2_ms", "rate_t1_ms", "rate_t2_ms", "rx_observation_end_ms", "partial_coverage",
    "rate_traffic", "rate_window_tx_frames", "rate_window_rx_frames", "rate_window_tx_l2_bytes", "rate_window_rx_l2_bytes",
    "fps", "offered_kbps", "egress_kbps", "peak_kbps", "peak_window_ms", "cohort_tx_l2_bytes", "cohort_rx_l2_bytes",
    "background_offered_kbps", "background_conditions", "background_route",
    "offered_background_pct", "background_nominal_kbps", "background_reference_limit_bps",
    "background_reference_device", "generator_measured_kbps", "generator_measured_pct",
    "load_level_status", "generator_deviation_pct", "load_tolerance_pct", "transit_ports",
    "egress_total_bps", "ingress_total_bps", "tap_counter_scope", "egress_utilization_limit_bps", "egress_utilization_pct", "egress_utilization_status",
    "egress_utilization_t1_ms", "egress_utilization_t2_ms",
    "source_frames", "frames_tx", "frames_100ms", "delivery_ratio", "delivery_observed_ratio", "frames_late", "frames_unseen",
    "target_rx_dropped_status", "target_rx_dropped_delta",
    "frames_excluded_at_edges", "frames_ambiguous_source", "receiver_before_selection", "receiver_after_selection",
    "receiver_observed_after_t2", "receiver_without_source", "receiver_incomplete_source_coverage", "receiver_possible_pre_capture",
    "receiver_ambiguous", "negative_timestamp_matches", "receiver_duplicates",
    "receiver_reordered", "tap_quality_ok", "tap_quality_reasons", "tap_quality_notes", "tap_note", "delay_samples", "p50_us", "p95_us", "p99_us",
    "p99_9_us", "delay_max_us", "jitter_samples", "jitter_p50_us", "jitter_p95_us", "jitter_p99_us", "jitter_p99_9_us",
    "jitter_max_us", "tap_update_max_us", "tap_update_samples", "tap_update_status", "application_update_max_us",
    "application_update_samples", "application_update_status", "tt6_method", "tt6_limit_ns", "changes", "changes_3ms", "changes_late",
    "changes_unseen", "changes_unverified", "tt6_note", "schedule_1ms_status", "schedule_1ms_worst_ns",
    "tap_100ms_status", "tt6_3ms_status", "scenario_timing", "scenario_late_limit_us", "scenario_skew_limit_us",
    "scenario_late_ns", "limit_kbps", "qos_backend",
    "qos_readback_verified", "qos_policy_stable", "vm_kernel", "vm_vcpus", "vm_cpu_busy_pct", "vm_cpu_steal_pct", "conditions", "error"];
  const quote = (value) => {
    let text = value === null || value === undefined ? "" : String(value);
    if (typeof value === "string" && /^[\s]*[=+\-@]/.test(text)) text = "'" + text;
    return `"${text.replaceAll('"', '""')}"`;
  };
  const data = visibleRows().map(row => {
    const observation = row.tap_observation || {};
    const {tap, application} = row.rx_update_intervals || {};
    return {...row, transit_ports: JSON.stringify(row.transit_ports || []),
      partial_coverage: observation.partial_coverage, rx_followup_min_ms: observation.rx_followup_min_ms,
      rx_followup_required_ms: observation.rx_followup_required_ms,
      receiver_late_ratio: observation.receiver_late_ratio, receiver_unseen_ratio: observation.receiver_unseen_ratio,
      receiver_on_time_after_t2: observation.quality_ok ? observation.receiver_on_time_after_t2 : null,
      receiver_late_after_t2: observation.quality_ok ? observation.receiver_late_after_t2 : null,
      tap_update_max_us: tap?.max_us, tap_update_samples: tap?.samples, tap_update_status: tap?.status,
      application_update_max_us: application?.max_us, application_update_samples: application?.samples,
      application_update_status: application?.status};
  });
  const lines = [keys.join(";"), ...data.map(row => keys.map(key => quote(row[key])).join(";"))];
  const url = URL.createObjectURL(new Blob(["\uFEFF", lines.join("\r\n")], {type: "text/csv;charset=utf-8"}));
  const link = node("a");
  link.href = url;
  link.download = "GOOSE-серия.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
refresh().catch(error => {
  buttons.forEach(id => { byId(id).disabled = true; });
  status.classList.add("error-text");
  status.textContent = error.message;
});
