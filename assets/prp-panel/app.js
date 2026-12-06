"use strict";

const find = (id) => document.getElementById(id);
const form = find("start-form");
const loadOptions = find("load-options");
const start = find("start");
const stop = find("stop");
const refreshButton = find("refresh");
const runStatus = find("run-status");
const errorMessage = find("error");
const historyRows = find("history-rows");
const runBase = "./api/prp/runs";
const profileNames = {none: "Без фона", a: "LAN A", ab: "LAN A+B"};
const statusNames = {
  queued: "В очереди", preparing: "Подготовка", running: "Идёт прогон",
  finalizing: "Сохранение захвата", analyzing: "Обработка результатов",
  complete: "Завершён", failed: "Ошибка прогона", stopped: "Остановлен",
};
const checkNames = {
  passed: "Порог соблюдён", failed: "Порог нарушен", unverified: "Наблюдение неполное",
  not_applicable: "Неприменимо",
};
const checkKeys = ["schedule_1_ms", "logical_100_ms_all_subscribers", "changed_state_tt6_3_ms_all_subscribers"];
const numberFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
const dateFormat = new Intl.DateTimeFormat("ru-RU", {dateStyle: "short", timeStyle: "medium"});

let snapshot = null;
let request = null;
let action = null;
let timer = null;
let errorSource = null;
let rowsKey = null;

function setText(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

function showError(message, source = null) {
  setText(errorMessage, message || "");
  errorMessage.hidden = !message;
  errorSource = message ? source : null;
}

async function api(path, data, signal) {
  const options = {cache: "no-store", credentials: "same-origin", signal};
  if (data !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json", "X-GOOSE-Action": "1"};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) {
    const detail = result?.error || result?.message;
    throw new Error(typeof detail === "string" ? detail : `Ответ панели HTTP ${response.status}.`);
  }
  return result;
}

function modeValue() {
  return form.elements.namedItem("mode").value;
}

function renderProfile() {
  const nominal = snapshot?.nominalRateMbps;
  const rate = typeof nominal === "number" && Number.isFinite(nominal)
    ? `${numberFormat.format(nominal)} Мбит/с` : "10 Мбит/с";
  const descriptions = {
    none: "Фон выключен на обеих LAN.",
    a: `LAN A · задано ${rate}. LAN B · без фона.`,
    ab: `Задано по ${rate} на каждой LAN.`,
  };
  setText(find("profile-details"), descriptions[modeValue()] || "");
}

function renderControls() {
  const active = snapshot?.active;
  loadOptions.disabled = !snapshot || Boolean(action || active);
  start.disabled = loadOptions.disabled;
  refreshButton.disabled = Boolean(request || action);
  stop.hidden = !active || snapshot.capabilities?.stop !== true;
  stop.disabled = Boolean(action) || active?.stop_requested === true;
  if (action === "start") {
    setText(runStatus, "Отправляем запрос на запуск.");
  } else if (action === "stop" || active?.stop_requested) {
    setText(runStatus, "Запрошена остановка прогона.");
  } else if (active) {
    const status = statusNames[active.status] || "Идёт прогон";
    setText(runStatus, [status, profileNames[active.mode], active.message].filter(Boolean).join(" · "));
  } else if (snapshot) {
    setText(runStatus, "Можно запустить новый прогон.");
  } else {
    setText(runStatus, request ? "Получаем состояние стенда." : "Состояние стенда недоступно.");
  }
  renderProfile();
}

function node(tag, value) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  return item;
}

function checkCell(check) {
  const cell = node("td");
  if (!check) {
    cell.textContent = "—";
    return cell;
  }
  const description = checkNames[check.status] || "Порог не проверен";
  const counter = [check.on_time, check.eligible].every(Number.isSafeInteger) && check.eligible > 0
    ? `${check.on_time}/${check.eligible}` : "";
  const unknown = Number.isSafeInteger(check.unknown) && check.unknown > 0;
  const display = counter && (unknown || check.status === "unverified") ? `${counter} · неполно` : counter;
  const value = node("span", display || description);
  value.className = "result";
  value.dataset.status = check.status;
  value.title = unknown ? `${description}. Без подтверждения: ${check.unknown}.` : description;
  if (counter) value.setAttribute("aria-label", `${counter}. ${value.title}`);
  cell.append(value);
  return cell;
}

function modeCell(run) {
  const cell = node("td", profileNames[run.mode] || "—");
  const measured = ["a", "b"].flatMap((lane) => {
    const value = run.background?.[lane];
    return typeof value === "number" && Number.isFinite(value)
      ? [`${lane.toUpperCase()} ${numberFormat.format(value)}`] : [];
  });
  if (measured.length) {
    const rates = node("span", `${measured.join(" · ")} Мбит/с`);
    rates.className = "load-measured";
    rates.title = "Измеренная фоновая нагрузка";
    cell.append(rates);
  }
  return cell;
}

function runPath(id) {
  return typeof id === "string" && /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$/.test(id)
    ? `${runBase}/${encodeURIComponent(id)}` : null;
}

function historyRow(run) {
  const row = node("tr");
  const created = typeof run.created_at === "number"
    ? new Date(run.created_at < 1e12 ? run.created_at * 1000 : run.created_at)
    : new Date(run.created_at ?? "");
  const time = node("td", Number.isNaN(created.valueOf()) ? "—" : dateFormat.format(created));
  const status = node("td", statusNames[run.status] || "—");
  if (run.message) {
    const details = node("span", run.message);
    details.className = "run-details";
    status.append(details);
  }
  const archive = node("td", "—");
  const path = runPath(run.id);
  if (run.archive === true && path) {
    const link = node("a", "Скачать ZIP");
    link.className = "download";
    link.href = `${path}/archive`;
    archive.replaceChildren(link);
  }
  row.append(time, modeCell(run), status, ...checkKeys.map((key) => checkCell(run.checks?.[key])), archive);
  return row;
}

function renderHistory() {
  const history = snapshot?.runs || [];
  const active = snapshot?.active;
  const runs = active ? [active, ...history.filter((run) => run.id !== active.id)] : history;
  const serialized = JSON.stringify(runs);
  if (serialized === rowsKey) return;
  rowsKey = serialized;
  historyRows.replaceChildren(...runs.map(historyRow));
  find("history-empty").hidden = runs.length > 0;
  if (!runs.length) setText(find("history-empty"), snapshot ? "Сохранённых прогонов пока нет." : "История недоступна.");
  find("history-table").hidden = runs.length === 0;
}

function renderScenario() {
  const {project, scenario} = snapshot;
  if (project?.name) setText(find("project-name"), project.name);
  if (typeof project?.url === "string") {
    try {
      const url = new URL(project.url, location.origin);
      if (url.origin === location.origin || (["http:", "https:"].includes(url.protocol)
          && ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname))) {
        find("project-link").href = url.href;
        find("project-link").hidden = window.parent !== window;
      }
    } catch (error) {
      if (!(error instanceof TypeError)) throw error;
    }
  }
  if (scenario && Number.isSafeInteger(scenario.steps)) {
    const pieces = [scenario.name, `Шагов — ${scenario.steps}`].filter(Boolean);
    if (Number.isFinite(scenario.active_after_last_change_ms) && Number.isFinite(scenario.capture_tail_ms)) {
      const seconds = (duration) => numberFormat.format(duration / 1000);
      pieces.push(`После последнего шага ${seconds(scenario.active_after_last_change_ms)} с работы и ${seconds(scenario.capture_tail_ms)} с дозаписи`);
    }
    setText(find("scenario-details"), pieces.join(". ") + ".");
  }
}

function applySnapshot(value) {
  if (!Array.isArray(value.runs)) throw new Error("Панель вернула некорректный список прогонов.");
  snapshot = value;
  renderScenario();
  renderHistory();
}

function scheduleRefresh() {
  clearTimeout(timer);
  if (!action) timer = setTimeout(refresh, snapshot?.active ? 1500 : 8000);
}

async function refresh() {
  if (request || action) return;
  clearTimeout(timer);
  const current = new AbortController();
  request = current;
  const timeout = setTimeout(() => current.abort("timeout"), 8000);
  renderControls();
  try {
    const value = await api("./api/prp/state", undefined, current.signal);
    if (!current.signal.aborted) {
      applySnapshot(value);
      if (errorSource === "status") showError("");
    }
  } catch (error) {
    if (current.signal.reason !== "superseded") {
      const message = current.signal.aborted ? "Панель не успела ответить." : error.message;
      if (errorSource !== "action") showError(`Не удалось обновить состояние. ${message}`, "status");
      if (!snapshot) setText(find("history-empty"), "История недоступна.");
    }
  } finally {
    clearTimeout(timeout);
    if (request === current) request = null;
    renderControls();
    scheduleRefresh();
  }
}

async function submit(kind, path, data) {
  if (action) return;
  clearTimeout(timer);
  request?.abort("superseded");
  request = null;
  showError("");
  action = kind;
  renderControls();
  const current = new AbortController();
  const timeout = setTimeout(() => current.abort(), 15000);
  try {
    const {run} = await api(path, data, current.signal);
    if (run && snapshot) {
      const finished = ["complete", "failed", "stopped"].includes(run.status);
      const runs = finished ? [run, ...snapshot.runs.filter((item) => item.id !== run.id)] : snapshot.runs;
      applySnapshot({...snapshot, active: finished ? null : run, runs});
      renderControls();
    }
  } catch (error) {
    const message = current.signal.aborted ? "Ответ не получен. Проверьте состояние прогона." : error.message;
    showError(message, "action");
  } finally {
    clearTimeout(timeout);
    action = null;
    await refresh();
  }
}

form.addEventListener("change", renderProfile);
form.addEventListener("submit", (event) => {
  event.preventDefault();
  const mode = modeValue();
  if (!start.disabled && Object.hasOwn(profileNames, mode)) void submit("start", runBase, {mode});
});
stop.addEventListener("click", () => {
  const path = runPath(snapshot?.active?.id);
  if (path && !stop.disabled && !stop.hidden) void submit("stop", `${path}/stop`, {});
});
refreshButton.addEventListener("click", () => void refresh());
void refresh();
