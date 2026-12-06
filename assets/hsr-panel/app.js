"use strict";

const find = (id) => document.getElementById(id);
const labels = {"kc-01": "КЦ", "uso-01": "УСО-1", "uso-02": "УСО-2", "uso-03": "УСО-3"};
const phases = {baseline: "До отключения", fault_a: "Отключена A", after_fault_a: "A восстановлена",
                fault_b: "Отключена B", after_fault_b: "B восстановлена"};
const states = {queued: "В очереди", running: "Выполняется", analyzing: "Расчёт", complete: "Готово",
                stopped: "Остановлен", failed: "Ошибка"};
const number = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 3});
const stamp = new Intl.DateTimeFormat("ru-RU", {dateStyle: "short", timeStyle: "medium"});
let active = null;
let requested = false;
let selected = null;
let last = null;

function node(tag, value) {
  const element = document.createElement(tag);
  element.textContent = value;
  return element;
}

function row(values) {
  const element = document.createElement("tr");
  for (const value of values) {
    const cell = document.createElement("td");
    cell.append(value instanceof Node ? value : String(value));
    element.append(cell);
  }
  return element;
}

async function request(path, method = "GET") {
  const options = method === "GET" ? {} : {method, headers: {"Content-Type": "application/json", "X-GOOSE-Action": "1"}, body: "{}"};
  const response = await fetch(path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return response.json();
}

function error(message) {
  find("error").textContent = message;
  find("error").hidden = !message;
}

function renderMetrics(runs) {
  const chosen = runs.find((run) => run.id === selected && run.metrics) || runs.find((run) => run.metrics);
  find("metric-table").hidden = !chosen;
  find("metrics-note").textContent = chosen
    ? `Прогон ${stamp.format(new Date(chosen.created_at))}. Тире означает, что показатель не подтверждён.`
    : "Показатели появятся после первого завершённого прогона.";
  const percent = (value) => value === null ? "—" : number.format(value * 100);
  const milliseconds = (value) => value === null ? "—" : number.format(value / 1e3);
  find("metrics").replaceChildren(...(chosen?.metrics || []).map((metric) => row([
    phases[metric.phase] || metric.phase, labels[metric.subscriber] || metric.subscriber,
    percent(metric.delivery), percent(metric.loss), metric.lost, metric.unknown,
    milliseconds(metric.delayP99Us), milliseconds(metric.jitterP99Us),
    metric.dedupUnknown ? `${metric.duplicates} · ${metric.dedupUnknown} не определено` : metric.duplicates,
  ])));
}

function readiness(state) {
  if (state.ready) return "Стенд готов к запуску.";
  if (state.error === "Open goose-hsr-dev before checking its live topology.") {
    return "Откройте схему HSR в GNS3 и нажмите Start/Resume all nodes.";
  }
  if (state.error) return state.error;
  if (state.nodes.some((node) => node.status !== "started")) {
    return "Запустите устройства на схеме GNS3 кнопкой Start/Resume all nodes.";
  }
  return "Восстановите все четыре связи и завершите ручной захват в GNS3.";
}

function render(state) {
  last = state;
  const project = find("project");
  project.href = state.project;
  project.hidden = window.parent !== window;
  active = state.runs.find((run) => run.id === state.active) || null;
  find("start").disabled = requested || Boolean(state.active) || !state.ready;
  find("stop").disabled = requested || !active || !["queued", "running"].includes(active.status);
  find("run-status").textContent = active?.message || readiness(state);
  find("nodes").textContent = state.nodes.map(({name, status}) => `${labels[name] || name} — ${status === "started" ? "работает" : status}`).join(" · ");
  const endpoint = ([name, adapter]) => `${labels[name] || name} eth${adapter}`;
  find("links").replaceChildren(...state.links.map((link) => row([
    link.label, ...link.endpoints.map(endpoint), link.suspended ? "Suspend" : link.capturing ? "Идёт захват" : "Resume",
  ])));
  find("history").replaceChildren(...state.runs.map((run) => {
    const archive = node("a", "ZIP");
    archive.href = `./api/hsr/runs/${run.id}/archive`;
    archive.className = "download";
    const show = node("button", "Показать");
    show.addEventListener("click", () => { selected = run.id; renderMetrics(last.runs); });
    const status = node("span", states[run.status] || run.status);
    status.title = run.message;
    return row([stamp.format(new Date(run.created_at)), status, run.metrics ? show : "—", run.metrics ? archive : "—"]);
  }));
  renderMetrics(state.runs);
}

async function refresh() {
  try {
    render(await request("./api/hsr/state"));
  } catch (issue) {
    find("start").disabled = true;
    find("stop").disabled = true;
    error(issue.message);
  }
}

async function send(path) {
  requested = true;
  find("start").disabled = true;
  find("stop").disabled = true;
  error("");
  try {
    await request(path, "POST");
  } catch (issue) {
    error(issue.message);
  } finally {
    requested = false;
    await refresh();
  }
}

find("start").addEventListener("click", () => send("./api/hsr/runs"));
find("stop").addEventListener("click", () => {
  if (active) send(`./api/hsr/runs/${active.id}/stop`);
});

async function poll() {
  await refresh();
  setTimeout(poll, 2000);
}

poll();
