// Network settings in the existing project-qos/config_for wire format.
(() => {
  "use strict";
  const MAX = 4294967295, RATE_MAX = 10000000;
  const TBUF = 10485.76, TBURST = 2621.44; // microseconds
  const clone = value => value == null ? value : JSON.parse(JSON.stringify(value));
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const integer = (n, low, high) => Number.isInteger(n) && low <= n && n <= high;
  const nf = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 6, useGrouping: true});
  const fmt = n => Number.isFinite(n) ? nf.format(n) : "—";
  const dec = (n, places) => Number.isFinite(n) ? n.toFixed(places).replace(".", ",") : "—";
  const relabel = (text, unit) => text == null ? "—" : fmt(text) + " " + unit;
  const queues = cfg => cfg?.queue_limits ?? (cfg?.queue_limit_bytes == null ? [] :
    Array.from({length: 4}, () => ({unit: "bytes", limit: cfg.queue_limit_bytes})));
  const strict = cfg => cfg?.strict_bands ?? Number(Boolean(cfg?.priority_goose));

  // Both operands are decimal rationals. Work in hundredths of a microsecond
  // so an exact integer result never rounds up one extra byte at a boundary.
  function bytesAt(us, kbps) {
    const ticks = Math.round(us * 100);
    if (!Number.isSafeInteger(ticks) || ticks <= 0 || !integer(kbps, 1, RATE_MAX)) return NaN;
    return Number((BigInt(ticks) * BigInt(kbps) + 799999n) / 800000n);
  }
  function timeFor(limit, kbps) {
    if (!integer(limit, 1, MAX) || !integer(kbps, 1, RATE_MAX)) return null;
    if (limit === bytesAt(TBUF, kbps)) return TBUF;
    // (limit-1)*8000 < us*kbps <= limit*8000. Pick the first 10-us step.
    const step = Number(BigInt(limit - 1) * 800n / BigInt(kbps)) + 1;
    return bytesAt(step * 10, kbps) === limit ? step * 10 : null;
  }
  function detectGroups(cfg) {
    const leaves = queues(cfg);
    const equal = leaves.length > 0 && leaves.every(q => q.unit === leaves[0].unit && q.limit === leaves[0].limit);
    const timeUs = equal && leaves.length === 4 && leaves[0].unit === "bytes" ? timeFor(leaves[0].limit, cfg.limit_kbps) : null;
    const target = bytesAt(TBURST, cfg.limit_kbps);
    return {manualBuffer: timeUs == null, manualBurst: !(cfg.htb?.burst_bytes === target && cfg.htb?.cburst_bytes === target),
      timeUs: timeUs ?? TBUF, linked: equal};
  }
  function setBuffer(cfg, us) {
    const limit = bytesAt(us, cfg.limit_kbps);
    cfg.queue_limits = queues(cfg).map(() => ({unit: "bytes", limit: Number.isFinite(limit) ? limit : null}));
    delete cfg.queue_limit_bytes;
  }
  function setBurst(cfg) {
    const bytes = bytesAt(TBURST, cfg.limit_kbps);
    const limit = Number.isFinite(bytes) ? bytes : null;
    cfg.htb = {...cfg.htb, burst_bytes: limit, cburst_bytes: limit};
  }
  function changeRate(cfg, kbps, state) {
    cfg.limit_kbps = kbps;
    if (!state.manualBuffer) setBuffer(cfg, state.timeUs);
    if (!state.manualBurst) setBurst(cfg);
  }
  function restoreAuto(cfg, state) {
    if (queues(cfg).length === 4) {
      state.manualBuffer = false;
      state.linked = true;
      if (!(state.timeUs > 0)) state.timeUs = TBUF;
      setBuffer(cfg, state.timeUs);
    }
    state.manualBurst = false;
    setBurst(cfg);
  }
  function shares(cfg) {
    const weights = cfg.ets_quanta_bytes || [];
    if (!weights.length || !weights.every(q => integer(q, 1, MAX))) return [];
    const total = weights.reduce((sum, q) => sum + q, 0);
    return weights.map(q => q / total * 100);
  }
  function validate(cfg) {
    const issues = [], leaves = queues(cfg), n = leaves.length, s = strict(cfg);
    if (!integer(cfg?.limit_kbps, 1, RATE_MAX)) issues.push("Скорость рабочего выхода — 0,001–10 000 Мбит/с, шаг 0,001 Мбит/с.");
    if (!integer(n, 1, 16) || !integer(s, 0, n)) issues.push("Доступны 1–16 очередей, число строгих — от 0 до числа очередей.");
    for (const [i, q] of leaves.entries())
      if (!["bytes", "packets"].includes(q.unit) || !integer(q.limit, 1, MAX))
        issues.push("Q" + i + " — задайте новый лимит от 1 до " + fmt(MAX) + (q.unit === "packets" ? " пакетов." : " Б."));
    if (cfg?.queue_limit_bytes != null && !integer(cfg.queue_limit_bytes, 2048, 16777216))
      issues.push("Общий прежний лимит — 2 048–16 777 216 Б.");
    for (const [key, val] of Object.entries(cfg?.htb || {}))
      if (!integer(val, 1, MAX)) issues.push(key + " — допустимо 1–" + fmt(MAX) + " Б.");
    if ((cfg?.ets_quanta_bytes || []).length !== n-s ||
        !cfg?.ets_quanta_bytes?.every(q => integer(q, 1, MAX))) issues.push("Квант каждой нестрогой полосы — 1–" + fmt(MAX) + " Б.");
    if (cfg?.pcp_to_queue?.length !== 8 || !cfg.pcp_to_queue.every(q => integer(q, 0, n-1)))
      issues.push("PCP 0–7 должны указывать существующую очередь.");
    return issues;
  }
  // Restore operational settings without discarding the port's identity or model passport.
  function fromProfile(cfg, profile) {
    const next = clone(profile);
    for (const key of ["port", "profile_id", "media", "speed_mbps"])
      if (cfg?.[key] != null) next[key] = cfg[key];
    if (Object.hasOwn(cfg || {}, "priority_goose")) next.priority_goose = strict(next) > 0;
    return next;
  }
  function portState(row) {
    return row?.verified !== true || row?.drift?.length ? "drift" : row.exception ? "exception" : "ok";
  }
  function networkBadge(rows) {
    if (!Array.isArray(rows) || !rows.length) return "Нет данных о выходах";
    const counts = {ok: 0, exception: 0, drift: 0};
    rows.forEach(row => counts[portState(row)]++);
    return [counts.ok + "/" + rows.length + " OK", counts.exception && counts.exception + " искл.",
      counts.drift && counts.drift + " drift"].filter(Boolean).join(" + ");
  }
  function diff(before, after, object = "") {
    const rows = [];
    function add(label, a, b, format = String) {
      if (!same(a, b)) rows.push({object, parameter: label, before: a == null ? "—" : format(a), after: b == null ? "—" : format(b)});
    }
    const rate = value => relabel(value / 1000, "Мбит/с"), bytes = value => relabel(value, "Б");
    add("Скорость портов", before?.limit_kbps, after?.limit_kbps, rate);
    const a = queues(before), b = queues(after);
    add("Количество очередей", a.length, b.length);
    add("Очередей со строгим приоритетом", strict(before), strict(after));
    for (let i = 0; i < Math.max(a.length, b.length); i++) {
      const unit = u => u === "bytes" ? "буфер в байтах" : "буфер в пакетах";
      add("Дисциплина Q" + i, a[i]?.unit, b[i]?.unit, unit);
      if (!same(a[i]?.limit, b[i]?.limit) || (a[i] && b[i] && a[i].unit !== b[i].unit)) {
        const label = q => q ? relabel(q.limit, q.unit === "bytes" ? "Б" : "пак.") : "—";
        rows.push({object, parameter: "Буфер очереди Q" + i, before: label(a[i]), after: label(b[i])});
      }
      add("Квант очереди Q" + i, before?.ets_quanta_bytes?.[i-strict(before)], after?.ets_quanta_bytes?.[i-strict(after)], bytes);
    }
    for (const [key, name] of [["burst_bytes", "Допустимая микропачка (burst)"], ["cburst_bytes", "Предельная микропачка (cburst)"],
      ["quantum_bytes", "Квант ограничителя"]]) add(name, before?.htb?.[key], after?.htb?.[key], bytes);
    for (let i = 0; i < 8; i++) add("Очередь для PCP " + i, before?.pcp_to_queue?.[i], after?.pcp_to_queue?.[i], q => "Q" + q);
    add("Режим точных измерений", before?.offload_profile ?? false, after?.offload_profile ?? false,
      val => val === "measurement" ? "включён" : "выключен");
    const tagsPolicy = obj => obj?.offload_profile === "measurement" ? "always" : "исходная настройка порта";
    add("Метки при VLAN 0 (priority-tags)", tagsPolicy(before), tagsPolicy(after));
    for (const [key, name] of [["default_queue", "Очередь по умолчанию"], ["untagged_goose_queue", "GOOSE без метки"],
      ["tagged_goose_queue", "GOOSE с меткой"]]) add(name, before?.[key] ?? null, after?.[key] ?? null, q => "Q" + q);
    add("Способ управления очередями", before?.backend, after?.backend,
      v => v === "tc-ets" ? "дисциплины Linux" : "политика коммутатора");
    return rows;
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function button(label, fn) {
    const b = el("button", "gs-net-button", label);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }
  function field(parent, name, control, hint) {
    const label = el("label", "gs-net-field");
    const caption = el("span", "gs-net-caption", name);
    if (hint) {
      const help = el("span", "gs-net-help", "?");
      help.title = hint;
      help.tabIndex = 0;
      help.setAttribute("aria-label", hint);
      caption.append(help);
    }
    control.setAttribute("aria-label", name);
    label.append(caption, control);
    parent.append(label);
    return label;
  }
  function number(value, key, digits = null) {
    const input = el("input");
    input.type = "text";
    input.inputMode = digits === 0 ? "numeric" : "decimal";
    input.dataset.net = key;
    input.autocomplete = "off";
    input.value = value == null ? "" : digits != null && digits > 0 ? dec(value, digits) : String(value).replace(".", ",");
    return input;
  }
  function parsed(input) {
    const val = input.value.trim().replace(",", ".");
    return /^\d+(?:\.\d+)?$/.test(val) && Number.isFinite(Number(val)) ? Number(val) : null;
  }
  function options(entries, value, fn) {
    const select = el("select");
    for (const [v, text] of entries) select.add(new Option(text, String(v)));
    select.value = String(value);
    select.onchange = () => fn(select.value);
    return select;
  }
  function gridRow(tr, children) {
    for (const item of children) {
      const td = el("td");
      if (item instanceof Node) td.append(item);
      else td.textContent = item ?? "—";
      tr.append(td);
    }
    return tr;
  }
  function table(parent, headers) {
    const t = el("table", "gs-net-table"), head = el("thead"), row = el("tr"), body = el("tbody");
    headers.forEach(h => row.append(el("th", "", h)));
    head.append(row);
    t.append(head, body);
    parent.append(t);
    return body;
  }
  function notice(host, text) {
    const n = el("p", "gs-net-warning", text);
    n.setAttribute("role", "status");
    host.append(n);
    return n;
  }
  function editor(host, opts) {
    let cfg = clone(opts.config);
    if (!cfg) {
      host.replaceChildren(el("p", "", "Заданный профиль для этого объекта отсутствует."));
      return;
    }
    const ui = opts.uiState || {};
    const state = ui.groups || (ui.groups = detectGroups(cfg));
    const section = el("div", "gs-net");
    host.replaceChildren(section);
    let updates, errorsNode;
    const validMs = (bytes, places = 4) => Number.isFinite(bytes) && cfg.limit_kbps > 0
      ? dec(bytes * 8 / cfg.limit_kbps, places) + " мс" : "—";

    function notify(input) {
      const issues = validate(cfg);
      if (state.rateInvalid) issues.push("Введите скорость 0,1–10 000 Мбит/с с шагом 0,1 Мбит/с.");
      if (state.bufferInvalid) {
        const max = cfg.limit_kbps > 0 ? fmt(Math.floor(MAX * 800 / cfg.limit_kbps) / 100) : "—";
        issues.push("Буфер при текущей скорости — от 0,01 до " + max + " мс с шагом 0,01 мс.");
      }
      updates.forEach(render => render(input));
      errorsNode.replaceChildren(...issues.map(msg => el("div", "", msg)));
      errorsNode.hidden = !issues.length;
      opts.onChange?.(clone(cfg), issues);
    }
    function replace(profile) {
      if (!profile) return;
      cfg = fromProfile(cfg, profile);
      Object.assign(state, detectGroups(cfg), {bufferInvalid:false, rateInvalid:false, disciplineChanged:false});
      draw();
      notify();
    }
    function materialize() {
      if (!cfg.queue_limits) {
        cfg.queue_limits = queues(cfg).map(q => ({...q}));
        delete cfg.queue_limit_bytes;
      }
      return cfg.queue_limits;
    }
    function bindNumber(parent, label, key, read, write, digits = 0, hint = "") {
      const input = number(read(), key, digits);
      const wrapper = field(parent, label, input, hint);
      input.oninput = () => { write(parsed(input)); notify(input); };
      updates.push(source => {
        if (source !== input) {
          const value = read();
          input.value = value == null ? "" : digits > 0 ? dec(value, digits) : String(value).replace(".", ",");
        }
      });
      return {input, wrapper};
    }
    function bindText(parent, tag, cls, read) {
      const out = el(tag, cls);
      parent.append(out);
      updates.push(() => { out.textContent = read(); });
      return out;
    }
    function displayedTime() {
      if (!state.manualBuffer) return state.timeUs == null ? null : state.timeUs / 1000;
      const leaves = queues(cfg);
      if (!leaves.length || !leaves.every(q => q.unit === "bytes" && q.limit === leaves[0].limit) ||
          !Number.isFinite(leaves[0].limit) || !(cfg.limit_kbps > 0)) return null;
      return leaves[0].limit * 8 / cfg.limit_kbps;
    }
    function model(parent) {
      const knobs = el("div", "gs-net-knobs");
      parent.append(knobs);
      const rate = bindNumber(knobs, "Скорость портов, Мбит/с", "rate", () => cfg.limit_kbps == null ? null : cfg.limit_kbps / 1000, value => {
        const kbps = value == null ? null : Number((value * 1000).toFixed(7));
        state.rateInvalid = !integer(kbps, 100, RATE_MAX) || kbps % 100 !== 0;
        changeRate(cfg, kbps, state);
      }, null, "Максимальная пропускная способность на выходе каждого рабочего порта коммутатора (Мбит/с).");
      const speeds = el("div", "gs-net-presets");
      for (const speed of [10, 100]) speeds.append(button(String(speed), () => {
        state.rateInvalid = false;
        changeRate(cfg, speed * 1000, state);
        notify();
      }));
      rate.wrapper.append(speeds);
      const buffer = bindNumber(knobs, "Буфер очередей, мс", "buffer-ms", displayedTime, value => {
        const hundredths = value == null ? null : Number((value * 100).toFixed(7));
        state.timeUs = Number.isSafeInteger(hundredths) && hundredths > 0 ? hundredths * 10 : null;
        const limit = bytesAt(state.timeUs, cfg.limit_kbps);
        state.bufferInvalid = !integer(limit, 1, MAX);
        setBuffer(cfg, state.timeUs);
        state.disciplineChanged = false;
      }, 2, "Общий лимит времени для байтовых очередей. Введённое значение задаёт одинаковые байтовые буферы для всех полос.");
      buffer.input.placeholder = "Индивидуальные лимиты";
      bindText(buffer.wrapper, "small", "gs-net-calculated", () => {
        const leaves = queues(cfg), first = leaves[0];
        if (!first || !leaves.every(q => same(q, first))) return "Индивидуальные лимиты по полосам";
        if (!Number.isFinite(first.limit)) return "Введите лимит буфера";
        if (first.unit === "packets") return fmt(first.limit) + " пак. · время зависит от размера кадра";
        return fmt(first.limit) + " Б / " + fmt(Math.round(first.limit / 1024 * 10) / 10) + " КБ";
      });
      const columns = el("div", "gs-net-model-grid");
      const priorities = el("section", "gs-net-priorities"), classifier = el("section", "gs-net-classification");
      columns.append(priorities, classifier);
      parent.append(columns);
      priorities.append(el("h4", "", "Очереди и доли полосы"));
      queues(cfg).forEach((_, i) => {
        const row = el("div", "gs-net-priority");
        row.append(el("strong", "gs-net-q", "Q" + i));
        if (i < strict(cfg)) {
          const label = i === 0 ? "Критичный трафик — немедленная передача" : "Строгий приоритет";
          const caption = el("span", "", label);
          caption.title = "В эталоне Q0 имеет буфер 131 072 Б при 100 Мбит/с (10,49 мс). Это больше бюджета 3 мс для типа 1A P2/P3 при самоперегрузке Q0.";
          row.append(caption);
        } else {
          bindText(row, "span", "", () => {
            const value = shares(cfg)[i - strict(cfg)];
            return Number.isFinite(value) ? dec(value, 1) + "% остатка полосы" : "Доля пока не определена";
          });
        }
        priorities.append(row);
      });
      priorities.append(el("small", "", "Доли гарантированы от остатка полосы после передачи критичного трафика при конкуренции очередей."));
      classifier.append(el("h4", "", "Классификация 802.1p"));
      const map = el("div", "gs-net-pcp");
      classifier.append(map);
      for (let pcp = 0; pcp < 8; pcp++) {
        const row = el("label", "gs-net-pcp-row");
        const select = options(queues(cfg).map((_, i) => [i, "Q" + i]), cfg.pcp_to_queue?.[pcp], value => {
          cfg.pcp_to_queue[pcp] = Number(value);
          notify();
        });
        select.setAttribute("aria-label", "PCP " + pcp);
        row.append(el("span", "", "PCP " + pcp + (pcp === 4 ? " · GOOSE" : pcp === 0 ? " · фон" : "")), select);
        if (pcp === 0 || pcp === 4) row.dataset.traffic = pcp === 4 ? "goose" : "background";
        map.append(row);
      }
      bindText(parent, "p", "gs-net-serialization", () =>
        "T_ser на L1 (+24 Б) · фон 1500 Б: " + validMs(1500 + 24) + " · командный GOOSE 129 Б: " + validMs(129 + 24));
    }

    function bufferControls(parent) {
      const panel = el("section", "gs-net-card"), choice = el("label", "gs-net-check");
      panel.append(el("h4", "", "Буфер очередей"), choice);
      const toggle = el("input");
      toggle.type = "checkbox"; toggle.dataset.net = "equal"; toggle.checked = state.linked;
      choice.append(toggle, document.createTextNode("Одинаковый буфер для всех полос"));
      toggle.onchange = () => {
        const leaves = materialize();
        if (toggle.checked && leaves.length) {
          const previous = leaves.map(q => q.unit);
          const first = leaves[0];
          cfg.queue_limits = leaves.map((_, i) => ({unit:first.unit, limit:previous[i] !== first.unit ? null : first.limit}));
          if (previous.some(u => u !== first.unit)) {
            cfg.queue_limits.forEach(q => { q.limit = null; });
            state.disciplineChanged = true;
          }
        }
        state.linked = toggle.checked;
        state.manualBuffer = true;
        state.bufferInvalid = false;
        draw(); notify();
      };
      const entry = (index, common) => {
        const key = common ? "common" : "q" + index, leaves = queues(cfg);
        const row = el("div", "gs-net-buffer-row"), caption = common ? "Все полосы" : "Q" + index;
        panel.append(row);
        const unit = options([["bytes", "bfifo (байты)"], ["packets", "pfifo (пакеты)"]], leaves[index].unit, value => {
          materialize().forEach((q, i) => {
            if (common || i === index) { q.unit = value; q.limit = null; }
          });
          state.manualBuffer = true;
          state.bufferInvalid = false;
          state.disciplineChanged = true;
          draw(); notify();
        });
        unit.dataset.net = key + "-unit";
        field(row, caption + " · дисциплина", unit);
        updates.push(() => { unit.value = queues(cfg)[index]?.unit; });
        const limit = bindNumber(row, caption + " · лимит", key + "-limit", () => queues(cfg)[index]?.limit, val => {
          materialize().forEach((q, i) => { if (common || i === index) q.limit = val; });
          state.manualBuffer = true;
          state.bufferInvalid = false;
        });
        bindText(limit.wrapper, "small", "", () => {
          const leaf = queues(cfg)[index];
          return leaf.unit === "bytes" ? "T_buf · " + validMs(leaf.limit) : "Время зависит от размера кадра";
        });
      };
      if (state.linked && queues(cfg).length) entry(0, true);
      else queues(cfg).forEach((_, i) => entry(i, false));
      if (state.disciplineChanged) notice(panel, "При применении смена дисциплины пересоздаст qdisc. Лимит в новых единицах нужно задать явно.");
      parent.append(panel);
    }
    function implementation(parent) {
      const disclosure = el("details", "gs-net-details");
      disclosure.dataset.net = "tc";
      disclosure.open = ui.open === true;
      disclosure.ontoggle = () => { if (disclosure.isConnected) ui.open = disclosure.open; };
      const summary = el("summary", "gs-net-summary");
      summary.append(el("strong", "", "Параметры Linux tc и offload"));
      const chip = bindText(summary, "span", "gs-net-chip", () => {
        const groups = [state.manualBuffer && "буфер", state.manualBurst && "burst"].filter(Boolean);
        return groups.length ? "Реализация tc: изменена вручную (" + groups.join(", ") + ")" : "Реализация tc: авто";
      });
      chip.dataset.net = "chip";
      updates.push(() => { chip.dataset.manual = String(state.manualBuffer || state.manualBurst); });
      const auto = button("Вернуть авторасчёт", event => {
        event.preventDefault();
        event.stopPropagation();
        ui.open = disclosure.open;
        restoreAuto(cfg, state);
        state.bufferInvalid = false; state.disciplineChanged = false;
        draw(); notify();
      });
      auto.dataset.net = "auto";
      updates.push(() => { auto.disabled = !state.manualBuffer && !state.manualBurst; });
      const headline = el("div", "gs-net-disclosure-head");
      headline.append(disclosure, auto);
      parent.append(headline);
      disclosure.append(summary);
      const details = el("div", "gs-net-implementation"), columns = el("div", "gs-net-impl-grid");
      if (opts.portInfo) details.append(el("small","gp-muted",opts.portInfo.system));
      disclosure.append(details); details.append(columns);
      bufferControls(columns);
      const htb = el("section", "gs-net-card");
      htb.append(el("h4", "", "HTB burst / cburst"));
      columns.append(htb);
      for (const [key, title] of [["burst_bytes", "HTB burst, Б"], ["cburst_bytes", "HTB cburst, Б"]]) {
        const out = bindNumber(htb, title, key, () => cfg.htb?.[key], value => {
          cfg.htb = {...cfg.htb, [key]:value}; state.manualBurst = true;
        });
        bindText(out.wrapper, "small", "", () => "T_" + key.split("_")[0] + " · " + validMs(cfg.htb?.[key]));
      }
      const queueArea = el("section", "gs-net-card");
      const heading = el("div", "gs-net-controls"), count = queues(cfg).length, s = strict(cfg);
      heading.append(el("h4", "", "Планировщик ETS"));
      const strictSelect = options(Array.from({length:count+1}, (_,i) => [i,i]), s, value => {
        const n = Number(value), old = cfg.ets_quanta_bytes || [];
        cfg.strict_bands = n; cfg.priority_goose = n > 0;
        cfg.ets_quanta_bytes = Array.from({length:count-n}, (_,i) => old[i + n - s] ?? opts.standard?.ets_quanta_bytes?.at(-1) ?? null);
        draw(); notify();
      });
      field(heading, "Строгих полос", strictSelect);
      queueArea.append(heading); details.append(queueArea);
      const tableBody = table(queueArea, ["Полоса", "Квант DRR, Б", "Доля остатка"]);
      for (let i=0; i<count; i++) {
        let quantum = "— (строгий приоритет)";
        const share = el("span");
        if (i >= s) {
          quantum = number(cfg.ets_quanta_bytes?.[i-s], "q" + i + "-quantum", 0);
          quantum.setAttribute("aria-label", "Q" + i + " квант DRR, Б");
          quantum.oninput = () => { cfg.ets_quanta_bytes[i-s] = parsed(quantum); notify(quantum); };
        }
        updates.push(() => { const val = shares(cfg)[i-s]; share.textContent = Number.isFinite(val) ? dec(val, 1) + "%" : "—"; });
        tableBody.append(gridRow(el("tr"), ["Q" + i, quantum, share]));
      }
      const measuring = options([["measurement","Измерительный · 5 флагов off, priority-tags=always"], ["","Только обработка VLAN"]],
        cfg.offload_profile || "", val => {cfg.offload_profile = val || null; notify();});
      measuring.disabled = Boolean(opts.portScope);
      const modeLabel = field(details, "Профиль offload", measuring);
      if (opts.portScope) modeLabel.append(el("small", "", "Для индивидуального профиля рабочего выхода требуется измерительный режим."));
      notice(details, "При непрерывном трафике в строгих полосах очереди DRR могут лишиться пропускной способности (starvation).");
      const raw = el("details", "gs-net-raw"), json = el("pre");
      raw.dataset.net="raw"; raw.open=ui.raw === true;
      raw.ontoggle=()=>{ if (raw.isConnected) ui.raw=raw.open; };
      raw.append(el("summary", "", "Сырой JSON сетевого профиля"), json);
      updates.push(() => { json.textContent = JSON.stringify(cfg, null, 2); });
      details.append(raw);
    }
    function draw() {
      const previous = section.querySelector("[data-net=tc]");
      if (previous) ui.open = previous.open;
      updates = [];
      errorsNode = el("div", "gs-net-errors");
      errorsNode.hidden = true;
      section.replaceChildren();
      model(section);
      const actions = el("div", "gs-net-actions");
      if (opts.standard) actions.append(button("Сбросить к стандарту", () => replace(opts.standard)));
      if (opts.exception && opts.common) actions.append(button("Вернуть к общему профилю", () => replace(opts.common)));
      section.append(actions);
      implementation(section);
      section.append(errorsNode);
      updates.forEach(render => render());
    }
    draw();
  }
  function facts(host, {rows = [], profiles = [], baseline, onBaseline, counters, stand, matrix}) {
    const root = el("div", "gs-net"), scope = new Set(rows.map(r => r.port));
    const portCell = row => {
      const t = (globalThis.GooseTopology || require("./stand-topology.js")).port(stand,row.port,matrix || {ports:rows});
      const box = el("span","gs-port-caption",t.label);
      box.append(el("small","gp-muted",t.system));
      return box;
    };
    const latest = counters?.ports || {};
    const buttonRow = el("div", "gs-net-actions"), frozen = counters?.paused || !counters?.ports;
    const capture = button("Зафиксировать начало дельты", () => {
      const snapshot = Object.fromEntries(Object.entries(latest).filter(([port]) => scope.has(port)));
      onBaseline?.(clone(snapshot));
    });
    capture.disabled = frozen;
    buttonRow.append(capture);
    if (baseline) buttonRow.append(button("Сбросить отсчёт", () => onBaseline?.(null)));
    root.append(buttonRow);
    const flags = table(root, ["Выход", "rxvlan", "txvlan", "gro", "tso", "gso", "priority-tags", "Port.qos", "OpenFlow"]);
    for (const row of rows) {
      const actual = row.status || {}, off = actual.kernel?.offload || {};
      const read=(value,expected,source) => window.GooseUI.Reading({value,expected,source,reason:"источник недоступен",
        state:value == null ? "missing" : expected != null && value !== expected ? "drift" : "fact"});
      const measurement=row.config?.offload_profile==="measurement";
      const values = ["rx","tx","gro","tso","gso"].map(key => read(typeof off[key]?.enabled === "boolean" ?
        (off[key].enabled ? "on" : "off") : null,measurement?"off":null,"ethtool -k · "+row.port));
      const flows = actual.openflow_rules, flow = actual.openflow_normal ? "actions=NORMAL" : "unknown / drift";
      const rule = el("span", "", flow);
      rule.title = Array.isArray(flows) ? flows.join("\n") : String(flows ?? "");
      flags.append(gridRow(el("tr"), [portCell(row), ...values, read(actual.effective?.ovs_priority_tags?.value,measurement?"always":null,"OVSDB · Port.other_config"),
        read(actual.ovs_qos == null ? null : JSON.stringify(actual.ovs_qos),measurement?"[]":null,"OVSDB · Port.qos"), rule]));
    }
    root.append(el("h4", "", "Загрузка выхода на L1"));
    const loadTable = table(root, ["Выход", "100 мс", "1 с", "С начала опроса"]);
    for (const row of rows) {
      const windows = latest[row.port]?.tx_l1 || {};
      const capacity = row.status?.effective?.rate_bps?.value;
      const cells = ["100ms","1s","mean"].map(key => {
        const w = windows[key];
        if (!w || !Number.isFinite(w.bps)) return "—";
        const cell = el("span","",fmt(w.bps / 1e6)+" Мбит/с"+
          (capacity > 0 ? " · "+fmt(w.bps * 100 / capacity)+" %" : ""));
        cell.title = "Интервал "+fmt(w.interval_ns / 1e6)+" мс · "+fmt(w.tx_bytes)+" Б + 24 Б × "+fmt(w.tx_packets)+" кадров";
        return cell;
      });
      loadTable.append(gridRow(el("tr"), [portCell(row), ...cells]));
    }
    root.append(el("h4", "", "Счётчики рабочих выходов"));
    const traffic = table(root, ["Выход", "Полоса", "Байты", "Кадры", "Сбросы"]);
    for (const row of rows) {
      const port = row.port, current = latest[port], base = baseline?.[port];
      const bands = current?.queues || {};
      for (const key of Object.keys(bands).sort((a,b) => Number(a.slice(1))-Number(b.slice(1)))) {
        const countersAt = bands[key], initial = base?.queues?.[key];
        const numbers = ["bytes", "packets", "drops"].map(k => {
          const value = countersAt[k], old = initial?.[k];
          if (!Number.isFinite(value)) return "unknown";
          if (!baseline) return fmt(value);
          if (!Number.isFinite(old) || value < old) return fmt(value) + " · Δ неизвестна";
          return fmt(value) + " · Δ " + fmt(value-old);
        });
        traffic.append(gridRow(el("tr"), [portCell(row), key, ...numbers]));
      }
      if (!Object.keys(bands).length) traffic.append(gridRow(el("tr"), [portCell(row), "—", "unknown", "unknown", "unknown"]));
    }
    const passport = el("section", "gs-net-passport");
    passport.append(el("h4", "", "Паспорт модели · только чтение"));
    const records = table(passport, ["Выход", "Модель", "Прошивка", "Среда", "Паспортная скорость"]);
    for (const row of rows) {
      const cfg = row.config || {}, model = profiles?.find(x => x.id === cfg.profile_id);
      records.append(gridRow(el("tr"), [portCell(row), model?.model || cfg.profile_id || "unknown",
        model?.firmware || "unknown", cfg.media || "unknown", cfg.speed_mbps == null ? "unknown" : relabel(cfg.speed_mbps, "Мбит/с")]));
    }
    root.append(passport);
    host.replaceChildren(root);
  }
  const api = {editor, facts, detectGroups, changeRate, restoreAuto, shares, diff, validate, networkBadge, portState, fromProfile};
  globalThis.GooseStandNetwork = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
