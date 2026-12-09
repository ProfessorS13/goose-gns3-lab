/* Shared DOM controls for the engineering workspace. */
(() => {
  "use strict";
  function node(tag, cls, value) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (value !== undefined) n.textContent = String(value);
    return n;
  }
  function StatusBadge({ok, total, reason = "Состояние ещё не прочитано"}) {
    const known = Number.isSafeInteger(total) && total > 0 && Number.isSafeInteger(ok) && ok >= 0 && ok <= total;
    const state = !known ? "missing" : ok === total ? "fact" : "drift";
    const badge = node("span", "gu-badge", !known ? "—" : ok === total ? `${ok}/${total} OK` : `${total-ok}/${total} drift`);
    badge.dataset.state = state;
    badge.title = known ? `Подтверждено выходов: ${ok} из ${total}` : reason;
    return badge;
  }
  function Reading({value, state = "intent", expected, source, reason}) {
    const missing = state === "missing" || value == null;
    const rendered = missing ? "— " + (reason || "источник ещё не вернул значение")
      : state === "drift" ? `${expected} → ${value}` : state === "fact" ? "✓ " + value : value;
    const reading = node("span", "gu-value", rendered);
    reading.dataset.state = missing ? "missing" : state;
    reading.title = source || "";
    return reading;
  }
  function KeyValueRow({name, value, state = "intent", expected, source, reason}) {
    const reading = Reading({value,state,expected,source,reason});
    const row = node("div", "gu-row");
    row.dataset.state = reading.dataset.state;
    const provenance = node("small", "gu-source", source || "");
    provenance.title = source || "";
    row.append(node("span", "gu-key", name), reading, provenance);
    return row;
  }
  const phaseLabels = {settle_s:"Подготовка",measure_s:"Измерение",rx_tail_s:"Дозапись RX",cooldown_s:"Выдержка"};
  function PhaseTimeline(timing) {
    const group = node("ol", "gu-phases");
    group.setAttribute("aria-label", "Фазы прогона");
    for (const [phase, label] of Object.entries(phaseLabels)) {
      const seconds = timing?.[phase], part = node("li", "gu-phase");
      part.dataset.phase = phase;
      part.append(node("span", "", label), node("strong", "", Number.isFinite(seconds) ? seconds.toLocaleString("ru-RU") + " с" : "—"));
      group.append(part);
    }
    return group;
  }
  function PairMatrix(pairs) {
    const table = node("table", "gu-table");
    const headings = node("tr");
    for (const name of ["Издатель → подписчик", "Поток", "≤3 мс", "≤10 мс", "≤20 мс", "≤100 мс"]) headings.append(node("th", "", name));
    const head = node("thead"); head.append(headings); table.append(head);
    const body = node("tbody");
    for (const pair of pairs) {
      const row = node("tr");
      row.append(node("th", "", `${pair.publisher} → ${pair.subscriber}`), node("td", "", pair.stream || "—"));
      for (const threshold of [3,10,20,100]) {
        const count = pair.delivered_by_ms?.[threshold];
        const value = Number.isFinite(count) && Number.isFinite(pair.tx) ? `${count}/${pair.tx}` : pair.timeliness?.[threshold];
        const cell = node("td", "", value == null ? "—" : value);
        cell.title = value == null ? "В отчёте нет измерения для этого порога" : "Доставка в заданный срок";
        row.append(cell);
      }
      body.append(row);
    }
    table.append(body);
    return table;
  }
  function ConfirmDialog({title, message, lock, onConfirm, onCancel}) {
    const dialog = node("dialog", "gu-confirm"), cancel = node("button", "", "Отмена"), confirm = node("button", "gu-primary", "Подтвердить");
    dialog.setAttribute("aria-label", title);
    const owner = lock?.owner || lock?.holders?.map(h => h.pid ?? h).join(", ");
    const known = lock?.status_known === true;
    const label = !known ? "Состояние блокировки неизвестно" : lock.blocked ? `Занята · ${owner || lock.reason || "владелец неизвестен"}` : "Свободна";
    confirm.disabled = !known || lock.blocked !== false;
    cancel.type = confirm.type = "button";
    cancel.onclick = () => dialog.close();
    confirm.onclick = () => { if (!confirm.disabled) { dialog.close("confirmed"); onConfirm?.(); } };
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (dialog.returnValue !== "confirmed") onCancel?.();
    }, {once:true});
    const actions = node("footer");
    actions.append(cancel, confirm);
    dialog.append(node("h2", "", title), node("p", "", message), KeyValueRow({name:"measurement.lock",value:label,state:known?"fact":"missing",reason:label,source:"/proc/locks"}), actions);
    document.body.append(dialog);
    dialog.showModal();
    return dialog;
  }
  function visiblePoll({read, update, active = () => false, allowed = () => true, signal, onError}) {
    let timer, pending, disposed = false;
    const eligible = () => !disposed && !signal?.aborted && document.visibilityState === "visible" && allowed();
    function cancel() {
      clearTimeout(timer);
      pending?.abort();
      pending = undefined;
    }
    async function run() {
      if (!eligible() || pending) return;
      const slot = pending = new AbortController();
      let delay = 30000;
      try {
        const data = await read(slot.signal);
        if (!slot.signal.aborted && eligible()) {
          await update(data);
          if (active(data)) delay = 2000;
        }
      } catch (error) {
        if (!slot.signal.aborted && eligible()) onError?.(error);
      } finally {
        if (pending === slot) {
          pending = undefined;
          if (eligible()) timer = setTimeout(run, delay);
        }
      }
    }
    function visibility() { cancel(); if (eligible()) void run(); }
    function dispose() {
      if (disposed) return;
      disposed = true; cancel();
      document.removeEventListener("visibilitychange", visibility);
      signal?.removeEventListener("abort", dispose);
    }
    document.addEventListener("visibilitychange", visibility);
    signal?.addEventListener("abort", dispose, {once:true});
    void run();
    return dispose;
  }
  function utilizationSeries(sample) {
    if (sample?.status !== "available" || !(sample.limit_bps > 0)) return [null, null];
    return [sample.tx_bps, sample.tx_l2_bps].map(rate => Number.isFinite(rate) ? 100 * rate / sample.limit_bps : null);
  }
  async function standSnapshot(read, showSnapshot) {
    function missing(error) {
      if (error.status !== 404) throw error;
      return {ports:[], profiles:[], preflight:{passed:false, violations:[error.message]}};
    }
    const [stand, first] = await Promise.all([read("/stand"),read("/project-qos?mode="+(showSnapshot?"summary":"full")).catch(missing)]);
    if (showSnapshot) showSnapshot(first,stand);
    const matrix = showSnapshot && !first.ports ? await read("/project-qos?mode=full").catch(missing) : first;
    return {stand,matrix};
  }
  const api = {StatusBadge, KeyValueRow, Reading, PhaseTimeline, PairMatrix, ConfirmDialog, visiblePoll, utilizationSeries, standSnapshot};
  if (typeof window !== "undefined") window.GooseUI = api;
  if (typeof module !== "undefined") module.exports = api;
})();
