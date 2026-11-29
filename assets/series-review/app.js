"use strict";

const byId = (id) => document.getElementById(id);
const status = byId("status");
const pair = byId("pair");
const mode = byId("mode");
const chart = byId("chart");
const buttons = ["files", "folder", "demo", "clear", "pair", "mode", "t1", "t2", "calculate", "csv"];
const number = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
let runs = [];
let rows = [];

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
  if (chart.data) Plotly.purge(chart);
  rows = [];
  byId("plots").hidden = true;
  byId("results").hidden = true;
  byId("result-note").textContent = "";
}

function detail(run, row, section = "overview") {
  if (!row?.flow_id) return `/run/${run.identifier}/`;
  const query = new URLSearchParams({flow: row.flow_id, t1: row.t1, t2: row.t2});
  return `/run/${run.identifier}/${section === "overview" ? "" : section}?${query}`;
}

async function refresh() {
  const inventory = await api("/api/runs");
  runs = inventory.runs;
  byId("demo").hidden = !inventory.demo;
  byId("clear").hidden = runs.length === 0;
  byId("inventory").hidden = runs.length === 0;
  byId("count").textContent = `Открыто ${runs.length}`;
  byId("runs").replaceChildren(...runs.map(run => {
    const item = node("li", `${run.name} · ${run.scenario} · ${run.identifier.slice(0, 8)}`);
    if (run.error) item.append(node("span", ` · ${run.error}`, "error-text"));
    else item.append(anchor("Разбор", detail(run)));
    return item;
  }));
  const choices = new Map();
  for (const run of runs) for (const [tx, rx, stream] of run.pairs) {
    choices.set(JSON.stringify([tx, rx, stream]), `${stream} · ${tx} → ${rx}`);
  }
  const selected = pair.value;
  pair.replaceChildren(...[...choices.entries()].sort((a, b) => a[1].localeCompare(b[1])).map(([key, label]) => {
    const option = node("option", label);
    option.value = key;
    return option;
  }));
  if (choices.has(selected)) pair.value = selected;
  byId("workspace").hidden = !choices.size;
  clearResults();
}

async function openFiles(event) {
  const files = [...event.target.files].filter(file => file.name.toLowerCase().endsWith(".zip"));
  event.target.value = "";
  if (!files.length) return;
  await action("Открываю архивы…", async () => {
    const errors = [];
    for (const [index, file] of files.entries()) {
      status.textContent = `Проверяю архив ${index + 1} из ${files.length}`;
      try {
        await post(`/api/runs?${new URLSearchParams({name: file.name})}`, file);
      } catch (error) {
        errors.push(`${file.name} — ${error.message}`);
      }
    }
    await refresh();
    status.textContent = "Архивы готовы к расчёту.";
    if (errors.length) throw new Error(errors.join(" · "));
  });
}

function counts(value, total, tooltip) {
  const data = node("td", total ? `${value} / ${total} (${format(100 * value / total)}%)` : "—");
  if (tooltip) data.title = tooltip;
  return data;
}

function renderTable() {
  const timing = {verified: "В допуске", violated: "Превышен допуск", unverified: "Не подтверждён"};
  byId("rows").replaceChildren(...rows.map(row => {
    const tr = node("tr");
    tr.dataset.run = row.identifier;
    tr.append(node("td", `${row.name} · ${row.identifier.slice(0, 8)}`));
    if (row.error) {
      tr.className = "error-row";
      const cell = node("td", row.error);
      cell.colSpan = 8;
      tr.append(cell);
    } else {
      const line = [node("td", format(row.period_ms)), node("td", format(row.fps)),
        node("td", `${format(row.offered_kbps)} / ${format(row.egress_kbps)}`),
        counts(row.frames_100ms, row.frames_tx, `Поздно: ${row.frames_late}. Нет приёма: ${row.frames_unseen}.`),
        counts(row.changes_3ms, row.changes, row.tt6_note || (row.changes ?
          `Поздно: ${row.changes_late}. Нет приёма: ${row.changes_unseen}. Не подтверждено: ${row.changes_unverified}.` : "")),
        node("td", format(row.p99_us)), node("td", format(row.jitter_p95_us)),
        node("td", timing[row.scenario_timing] || "—")];
      if (row.scenario_late_ns !== null) line.at(-1).title = `Максимальное опоздание ${format(row.scenario_late_ns / 1e6)} мс`;
      tr.append(...line);
    }
    const links = node("td");
    if (!row.error) links.append(anchor("Разбор", detail(row, row)), anchor("PCAPNG", `/run/${row.identifier}/capture`));
    else if (!runs.find(run => run.identifier === row.identifier)?.error) links.append(anchor("Разбор", detail(row)));
    tr.append(links);
    return tr;
  }));
  byId("results").hidden = !rows.length;
}

async function renderPlots(valid) {
  byId("plots").hidden = !valid.length;
  if (!valid.length) return;
  const limits = new Set(valid.map(row => row.limit_kbps));
  const relative = limits.size === 1 && valid[0].limit_kbps > 0;
  const same = new Set(valid.map(row => row.conditions)).size === 1;
  const load = (row, name) => row[name] === null ? null : (relative ? 100 * row[name] / row.limit_kbps : row[name]);
  const percent = (value, total) => total ? 100 * value / total : null;
  const rate = relative ? "%" : " кбит/с";
  const traces = [];
  function trace(name, measure, color, dash, symbol, subplot, suffix) {
    const values = valid.map(measure);
    if (values.every(value => value === null)) return;
    traces.push({name, x: valid.map(row => row.fps), y: values, customdata: valid.map(row => row.identifier),
      text: valid.map(row => `${row.identifier.slice(0, 8)} · ${row.period_ms} мс`),
      xaxis: subplot ? "x2" : "x", yaxis: subplot ? "y2" : "y",
      type: "scatter", mode: same ? "lines+markers" : "markers", connectgaps: false,
      line: {color, dash, width: 2.5}, marker: {color, size: 8, symbol},
      hovertemplate: `%{text}<br>%{x:.2f} кадр/с<br>%{y:.2f}${suffix}<extra>%{fullData.name}</extra>`});
  }
  trace("Средняя до очереди", row => load(row, "offered_kbps"), "#a55024", "dash", "circle-open", false, rate);
  trace("Средняя на выходе", row => load(row, "egress_kbps"), "#006c78", "solid", "square-open", false, rate);
  trace("Пик до очереди за 100 мс", row => load(row, "peak_kbps"), "#554971", "dot", "triangle-up", false, rate);
  trace("Кадры ≤ 100 мс", row => percent(row.frames_100ms, row.frames_tx), "#a55024", "dot", "square", true, "%");
  trace("Состояния ≤ 3 мс", row => percent(row.changes_3ms, row.changes), "#006c78", "solid", "circle", true, "%");
  const axis = {gridcolor: "#e1e9ef", zeroline: false, automargin: true, showline: true, linecolor: "#a6bac9"};
  const layout = {margin: {l: 72, r: 24, t: 62, b: 76}, paper_bgcolor: "#fff", plot_bgcolor: "#fff",
    font: {family: "Segoe UI, sans-serif", color: "#274358", size: 12}, hovermode: "closest",
    legend: {orientation: "h", x: 0, y: 1.12, yanchor: "top"},
    xaxis: {...axis, anchor: "y", matches: "x2", showticklabels: false},
    xaxis2: {...axis, anchor: "y2", title: {text: "Фактическая частота отправки, кадров/с"}, rangemode: "tozero"},
    yaxis: {...axis, domain: [0.57, 1], title: {text: relative ? "% от лимита" : "Загрузка, кбит/с"}, rangemode: "tozero"},
    yaxis2: {...axis, domain: [0, 0.43], title: {text: "Доля в срок, %"}, range: [-4, 105]},
    shapes: relative ? [{type: "line", xref: "paper", x0: 0, x1: 1, yref: "y", y0: 100, y1: 100,
      line: {color: "#71879a", dash: "dash", width: 1}}] : []};
  await Plotly.newPlot(chart, traces, layout, {responsive: true, displaylogo: false, scrollZoom: false,
    toImageButtonOptions: {filename: "goose-зависимости", scale: 2},
    modeBarButtonsToRemove: ["sendDataToCloud", "lasso2d", "select2d"]});
  chart.on("plotly_click", (event) => {
    const id = event.points[0]?.customdata;
    byId("rows").querySelectorAll("tr").forEach(tr => tr.classList.toggle("selected", tr.dataset.run === id));
    byId("rows").querySelector(`tr[data-run="${id}"]`)?.scrollIntoView({block: "nearest"});
  });
}

for (const id of ["files", "folder"]) byId(id).addEventListener("change", openFiles);
byId("demo").addEventListener("click", () => action("Проверяю демонстрационные архивы…", async () => {
  const opened = await post("/api/demo");
  await refresh();
  status.textContent = `Открыто архивов: ${opened.length}. Выберите получателя и нажмите «Рассчитать».`;
}));
byId("clear").addEventListener("click", () => action("Очищаю список…", async () => {
  await post("/api/clear");
  await refresh();
  status.textContent = "Откройте архивы отдельных прогонов или папку с ними.";
}));
byId("selection").addEventListener("change", () => {
  byId("limits").hidden = mode.value !== "manual";
  clearResults();
});
byId("selection").addEventListener("submit", event => {
  event.preventDefault();
  clearResults();
  action(`Пересчитываю ${runs.length} архивов по PCAPNG и журналам…`, async () => {
    const query = new URLSearchParams({pair: pair.value, mode: mode.value, t1: byId("t1").value, t2: byId("t2").value});
    rows = (await api(`/api/series?${query}`)).sort((a, b) => (a.fps ?? Infinity) - (b.fps ?? Infinity));
    const valid = rows.filter(row => !row.error);
    renderTable();
    await renderPlots(valid);
    const mixed = new Set(valid.map(row => row.conditions)).size > 1;
    byId("result-note").textContent = `Пригодных точек: ${valid.length} из ${rows.length}.` +
      (mixed ? " Условия прогонов различаются. На графике показаны отдельные точки." : "") +
      (valid.some(row => row.changes) ? " Для TT6 учитываются новые состояния DataSet." : "") +
      (valid.some(row => row.changes_unverified) ? " Неподтверждённые состояния входят в знаменатель, а их число указано в таблице." : "");
    status.textContent = "Расчёт завершён.";
  });
});
byId("csv").addEventListener("click", () => {
  const keys = ["identifier", "name", "period_ms", "fields", "t1", "t2", "fps", "offered_kbps", "egress_kbps", "peak_kbps",
    "limit_kbps", "frames_tx", "frames_100ms", "frames_late", "frames_unseen", "changes", "changes_3ms", "changes_late",
    "changes_unseen", "changes_unverified", "p99_us", "jitter_p95_us", "scenario_timing", "scenario_late_ns", "conditions", "error"];
  const quote = (value) => {
    let text = value === null || value === undefined ? "" : String(value);
    if (typeof value === "string" && /^[\s]*[=+\-@]/.test(text)) text = "'" + text;
    return `"${text.replaceAll('"', '""')}"`;
  };
  const lines = [keys.join(";"), ...rows.map(row => keys.map(key => quote(row[key])).join(";"))];
  const url = URL.createObjectURL(new Blob(["\uFEFF", lines.join("\r\n")], {type: "text/csv;charset=utf-8"}));
  const link = node("a");
  link.href = url;
  link.download = "GOOSE-серия.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
refresh().catch(error => { status.textContent = error.message; });
