(() => {
  "use strict";
  const endpoint = document.currentScript?.dataset.panelApi || "http://127.0.0.1:3082";
  const projectPattern = /\/project\/([0-9a-f-]{36})(?:\/|$)/i;
  const labels = {waiting: "Ожидание", active: "Актуальна", expired: "Истекла"};
  const panButton = "button.pan-button";
  const activeSelection = "button.selection-button.mat-primary";
  const activeLinkTool = 'button[mattooltip="Add a link"].mat-primary';
  const svgNamespace = "http://www.w3.org/2000/svg";
  const rateFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1, minimumFractionDigits: 1});
  const linkModels = new WeakMap();
  const cards = new Set();
  let activeCard;
  let cardLayer;
  let cardProject;
  let canvasDrag;
  let observedMap;
  let mapScale;
  let layoutFrame;
  let hoveredLink;
  let tooltip;
  let deviceStatuses = {};
  let addDeviceButton;
  let addDeviceForm;
  let configButton;
  let graphButton;
  let configuredNodes = [];

  function svgElement(tag, attrs) {
    const item = document.createElementNS(svgNamespace, tag);
    for (const [name, value] of Object.entries(attrs)) item.setAttribute(name, value);
    return item;
  }

  function overlaps(a, b) {
    return a.left < b.right + 4 && a.right > b.left - 4 && a.top < b.bottom + 4 && a.bottom > b.top - 4;
  }

  function layoutLabels(map) {
    const occupied = [...map.querySelectorAll("g.node_body, g.link rect[class^='status_']")]
      .map(item => item.getBoundingClientRect());
    for (const label of map.querySelectorAll(".gp-link-label")) {
      const path = label.parentElement.querySelector("path.ethernet_link");
      const matrix = path?.getScreenCTM();
      if (!matrix) continue;
      const length = path.getTotalLength();
      const scaleX = Math.hypot(matrix.a, matrix.b);
      const scaleY = Math.hypot(matrix.c, matrix.d);
      if (scaleY < 0.65 || length * scaleX < 45) {
        label.setAttribute("visibility", "hidden");
        continue;
      }
      const rect = label.firstElementChild;
      const halfWidth = Number(rect.getAttribute("width")) / 2;
      const halfHeight = Number(rect.getAttribute("height")) / 2;
      const start = path.getPointAtLength(0);
      const end = path.getPointAtLength(length);
      const dx = end.x - start.x;
      const dy = end.y - start.y;
      const normalX = dy * (dx < 0 ? -1 : 1) / length;
      const normalY = -Math.abs(dx) / length;
      const offset = Math.abs(normalX) * halfWidth + Math.abs(normalY) * halfHeight + 5;
      let placement;
      for (const [fraction, side] of [[0.5, 1], [0.4, 1], [0.6, 1], [0.5, -1], [0.3, 1], [0.7, 1], [0.4, -1], [0.6, -1]]) {
        const anchor = path.getPointAtLength(length * fraction);
        const x = anchor.x + side * normalX * offset;
        const y = anchor.y + side * normalY * offset;
        const center = new DOMPoint(x, y).matrixTransform(matrix);
        const box = {left: center.x - halfWidth * scaleX, right: center.x + halfWidth * scaleX,
          top: center.y - halfHeight * scaleY, bottom: center.y + halfHeight * scaleY};
        if (occupied.some(item => overlaps(box, item))) continue;
        occupied.push(box);
        placement = `translate(${x} ${y})`;
        break;
      }
      label.setAttribute("visibility", placement ? "visible" : "hidden");
      if (placement) label.setAttribute("transform", placement);
    }
  }

  function requestLayout() {
    if (layoutFrame) return;
    layoutFrame = requestAnimationFrame(() => {
      layoutFrame = undefined;
      if (observedMap?.isConnected) layoutLabels(observedMap);
      positionPanel();
    });
  }

  const geometry = new MutationObserver(changes => {
    const scale = observedMap.querySelector("g.canvas")?.getAttribute("transform")?.match(/scale\([^)]*\)/)?.[0];
    let linksMoved = false;
    for (const {target} of changes) {
      if (!target.matches("path.ethernet_link") || !target.isConnected) continue;
      target.parentElement.querySelector(".gp-link-hit")?.setAttribute("d", target.getAttribute("d"));
      linksMoved = true;
    }
    if (scale !== mapScale || linksMoved) requestLayout();
    else if (changes.some(({target}) => target.matches("g.canvas, g.node_body"))) requestLayout();
    mapScale = scale;
  });
  window.addEventListener("resize", requestLayout);
  window.addEventListener("scroll", positionPanel, {capture: true, passive: true});

  function mapMatrix() {
    return observedMap?.querySelector("g.canvas")?.getScreenCTM();
  }

  function mapPoint(x, y) {
    const matrix = mapMatrix();
    if (!matrix) return;
    const point = new DOMPoint(x, y).matrixTransform(matrix.inverse());
    if (Number.isFinite(point.x) && Number.isFinite(point.y)) return point;
  }

  function positionPanel() {
    if (!cards.size) return;
    const matrix = mapMatrix();
    if (!matrix) return;
    const scale = Math.hypot(matrix.a, matrix.b);
    if (!scale) return;
    cardLayer.style.setProperty("--gp-map-scale", scale);
    for (const {panel, point} of cards) {
      if (!point) continue;
      const screen = new DOMPoint(point.x, point.y).matrixTransform(matrix);
      panel.style.left = screen.x + "px";
      panel.style.top = screen.y + "px";
    }
  }

  function saveCards() {
    if (!cardProject) return;
    try {
      const layout = [...cards].map(({kind, id, point, graph, configure, flow, editor}) =>
        ({kind, id, point: point && {x: point.x, y: point.y}, graph, configure, flow, editor}));
      localStorage.setItem("goose-lab-cards:" + cardProject, JSON.stringify(layout));
    } catch {
      // The canvas remains usable when browser storage is unavailable.
    }
  }

  function focusCard(card) {
    activeCard = card;
    let layer = 1;
    for (const item of cards) item.panel.style.zIndex = item === card ? cards.size : layer++;
  }

  function mountCard(card, header) {
    const {panel} = card;
    if (!cardLayer) {
      cardLayer = element("div", "gp-canvas-cards");
      document.body.append(cardLayer);
    }
    cardLayer.append(panel);
    panel.classList.add("gp-canvas-card");
    header.classList.add("gp-card-handle");
    if (!card.point) {
      const map = observedMap.getBoundingClientRect();
      const node = card.kind === "node"
        ? observedMap.querySelector('g.node[node_id="' + card.id + '"] .node_body')?.getBoundingClientRect() : null;
      const top = Math.max(108, map.top + 8);
      const left = Math.max(76, map.left + 8);
      const right = Math.min(window.innerWidth - 8, map.right - 8);
      const bottom = Math.min(window.innerHeight - 8, map.bottom - 8);
      const matrix = mapMatrix();
      const scale = matrix ? Math.hypot(matrix.a, matrix.b) : 1;
      const width = panel.offsetWidth * scale;
      const occupied = [...cards].map(item => item.panel.getBoundingClientRect());
      const nodes = [...observedMap.querySelectorAll("g.node_body")].map(item => item.getBoundingClientRect());
      const candidates = [];
      const height = Math.min(Math.max(panel.offsetHeight, card.configure ? 465 : 360) * scale,
        Math.max(140, bottom - top));
      if (node) {
        const nearTop = Math.max(top, Math.min(node.top, bottom - height));
        candidates.push([node.right + 12, nearTop], [node.left - width - 12, nearTop]);
      }
      for (let y = top; y <= Math.max(top, bottom - 110); y += 45)
        for (let x = left; x <= Math.max(left, right - width); x += 45) candidates.push([x, y]);
      const score = ([x, y]) => {
        const box = {left: x, right: x + width, top: y, bottom: y + height};
        return 1000 * (x < left || box.right > right || y < top || box.bottom > bottom) +
          10 * occupied.filter(item => overlaps(box, item)).length + nodes.filter(item => overlaps(box, item)).length;
      };
      const [x, y] = candidates.reduce((best, candidate) => score(candidate) < score(best) ? candidate : best);
      card.point = mapPoint(x, y);
    }
    cards.add(card);
    focusCard(card);
    positionPanel();
    panel.addEventListener("pointerdown", () => focusCard(card));
    header.addEventListener("pointerdown", event => {
      if (event.button !== 0 || event.target.closest("button")) return;
      const start = mapPoint(event.clientX, event.clientY);
      if (!start || !card.point) return;
      event.preventDefault();
      const x = start.x - card.point.x;
      const y = start.y - card.point.y;
      header.setPointerCapture(event.pointerId);
      header.onpointermove = move => {
        if (move.pointerId !== event.pointerId) return;
        const point = mapPoint(move.clientX, move.clientY);
        if (!point) return;
        card.point = {x: point.x - x, y: point.y - y};
        positionPanel();
      };
      header.onlostpointercapture = () => {
        header.onpointermove = null;
        saveCards();
      };
    });
  }

  function closeCard(card) {
    if (!cards.delete(card)) return;
    clearTimeout(card.timer);
    card.panel.remove();
    if (activeCard === card) activeCard = [...cards].at(-1);
    saveCards();
  }

  function loadCards(project) {
    cardProject = project;
    let layout;
    try {
      layout = JSON.parse(localStorage.getItem("goose-lab-cards:" + project) || "[]");
    } catch { return; }
    if (!Array.isArray(layout)) return;
    for (const item of layout) {
      if (!item || !Number.isFinite(item.point?.x) || !Number.isFinite(item.point?.y)) continue;
      if (item.kind === "graph") openGraphs(project, undefined, item);
      else if (item.kind === "node" && configuredNodes.some(node => node.id === item.id))
        openPanel(project, "node", item.id, item.configure === true, item);
    }
  }

  function linkLabelText(model) {
    const rate = index => model.rates ? rateFormat.format(model.rates[index] * 1000) : "—";
    const speed = model.show_rate ? `↑${rate(0)} ↓${rate(1)} кбит/с` : "";
    const datasets = model.show_datasets && model.datasets.length ? `${model.datasets.length} пот.` : "";
    return [speed, datasets].filter(Boolean).join(" · ");
  }

  function hideTooltip() {
    hoveredLink = undefined;
    if (tooltip) tooltip.hidden = true;
  }

  function updateTooltip(link, model) {
    if (link !== hoveredLink || !tooltip) return;
    if (!model?.show_datasets) {
      hideTooltip();
      return;
    }
    const names = [...new Set(model.datasets.map(item => item.go_id || item.dataset))].sort();
    tooltip.replaceChildren(element("strong", "", "GOOSE на линии"),
      ...names.slice(0, 5).map(name => element("div", "", name)));
    if (!names.length) tooltip.append(element("div", "", "Свежих кадров нет"));
    if (names.length > 5) tooltip.append(element("div", "", `Ещё ${names.length - 5} · открой карточку линии`));
  }

  document.addEventListener("pointermove", event => {
    const link = event.target.closest?.("svg#map g.link[link_id]");
    const model = link && linkModels.get(link);
    if (event.buttons || !model?.show_datasets || document.querySelector(activeLinkTool)) {
      hideTooltip();
      return;
    }
    if (!tooltip) {
      tooltip = element("div", "gp-link-tooltip");
      tooltip.setAttribute("role", "tooltip");
      document.body.append(tooltip);
    }
    if (hoveredLink !== link) {
      hoveredLink = link;
      updateTooltip(link, model);
    }
    tooltip.hidden = false;
    const {offsetWidth: width, offsetHeight: height} = tooltip;
    const left = Math.min(event.clientX + 14, window.innerWidth - width - 8);
    const top = event.clientY > height + 16 ? event.clientY - height - 12 : event.clientY + 16;
    tooltip.style.transform = `translate(${Math.max(8, left)}px, ${top}px)`;
  });
  document.addEventListener("pointerout", event => { if (!event.relatedTarget) hideTooltip(); });
  window.addEventListener("blur", hideTooltip);

  function drawLinkLabels(map, telemetry) {
    map.classList.add("gp-compact");
    for (const link of map.querySelectorAll("g.link[link_id]")) {
      const path = link.querySelector("path.ethernet_link");
      if (!path) continue;
      if (!path.parentElement.querySelector(".gp-link-hit")) {
        const hit = svgElement("path", {class: "gp-link-hit", "aria-hidden": "true", d: path.getAttribute("d")});
        path.before(hit);
      }
      const model = telemetry[link.getAttribute("link_id")];
      linkModels.set(link, model);
      updateTooltip(link, model);
      const summary = model ? linkLabelText(model) : "";
      let label = path.parentElement.querySelector(".gp-link-label");
      if (!summary) {
        label?.remove();
        continue;
      }
      if (!label) {
        label = svgElement("g", {class: "gp-link-label", visibility: "hidden"});
        path.parentElement.append(label);
      }
      if (label.dataset.content !== summary) {
        const text = svgElement("text", {"text-anchor": "middle", "dominant-baseline": "central"});
        text.textContent = summary;
        label.replaceChildren(text);
        const {width, height} = text.getBBox();
        label.prepend(svgElement("rect", {x: -width / 2 - 4, y: -height / 2 - 1,
          width: width + 8, height: height + 2, rx: 4}));
        label.dataset.content = summary;
      }
    }
    requestLayout();
  }

  function drawNodeStatuses(map, states) {
    for (const node of map.querySelectorAll("g.node[node_id]")) {
      const status = states[node.getAttribute("node_id")];
      const text = node.querySelector("text.label");
      if (!text) continue;
      let dot = node.querySelector(".gp-node-status");
      if (!status) {
        dot?.remove();
        continue;
      }
      const textMatrix = text.getScreenCTM();
      const nodeMatrix = node.getScreenCTM();
      if (!textMatrix || !nodeMatrix) continue;
      if (!dot) {
        dot = svgElement("circle", {class: "gp-node-status", r: 4});
        node.append(dot);
      }
      const box = text.getBBox();
      const anchor = new DOMPoint(box.x - 8, box.y + box.height / 2)
        .matrixTransform(textMatrix).matrixTransform(nodeMatrix.inverse());
      dot.setAttribute("cx", anchor.x);
      dot.setAttribute("cy", anchor.y);
      dot.dataset.status = status;
      dot.setAttribute("aria-label", {running: "В работе", starting: "Запускается", off: "Выключен"}[status]);
    }
  }

  function linkMenu(path, x, y) {
    hideTooltip();
    path.dispatchEvent(new MouseEvent("contextmenu", {bubbles: true, cancelable: true, button: 2, clientX: x, clientY: y}));
  }

  document.addEventListener("contextmenu", event => {
    if (!event.target.matches?.("path.gp-link-hit")) return;
    const path = event.target.parentElement.querySelector("path.ethernet_link");
    if (!path) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const {clientX, clientY} = event;
    setTimeout(() => { if (path.isConnected) linkMenu(path, clientX, clientY); }, 0);
  }, true);

  async function refreshMap() {
    try {
      const project = window.location.pathname.match(projectPattern);
      const map = project && document.querySelector("svg#map");
      if (map !== observedMap) {
        geometry.disconnect();
        if (map) geometry.observe(map, {subtree: true, attributes: true, attributeFilter: ["d", "transform"]});
        hideTooltip();
        addDeviceButton?.remove();
        addDeviceForm?.remove();
        configButton?.remove();
        graphButton?.remove();
        if (cardProject && project?.[1] !== cardProject) {
          cardProject = undefined;
          for (const card of cards) closeCard(card);
        }
        addDeviceButton = addDeviceForm = undefined;
        configButton = undefined;
        configuredNodes = [];
        observedMap = map;
        deviceStatuses = {};
      }
      if (!map || document.hidden) return;
      let data;
      try {
        data = await call(endpoint + "/panel/" + project[1] + "/map");
      } catch {
        data = {};
      }
      if (map.isConnected && window.location.pathname.match(projectPattern)?.[1] === project[1]) {
        deviceStatuses = data.nodes || {};
        if (data.config_nodes) configuredNodes = data.config_nodes;
        if (data.nodes && !addDeviceButton) setupAddDevice(project[1], map);
        if (data.config_nodes && !cardProject) loadCards(project[1]);
        positionPanel();
        drawLinkLabels(map, data);
        drawNodeStatuses(map, deviceStatuses);
      }
    } finally {
      setTimeout(refreshMap, 1500);
    }
  }

  function element(tag, className, value) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (value !== undefined) item.textContent = value;
    return item;
  }

  function drawTraffic(chart, data, metric) {
    const left = 48, right = 350, top = 8, bottom = 68;
    const values = data.samples.flatMap(sample => sample[metric] || []).filter(Number.isFinite);
    const peak = Math.max(1, ...values);
    const exponent = 10 ** Math.floor(Math.log10(peak));
    const scale = Math.ceil(peak / exponent) * exponent;
    chart.replaceChildren();
    function label(x, y, caption, anchor) {
      const text = svgElement("text", {x, y, "text-anchor": anchor});
      text.textContent = caption;
      chart.append(text);
    }
    for (const fraction of [0, 0.5, 1]) {
      const y = bottom - (bottom - top) * fraction;
      chart.append(svgElement("line", {x1: left, x2: right, y1: y, y2: y, class: "gp-chart-grid"}));
      label(left - 6, y + 3, rateFormat.format(scale * fraction), "end");
    }
    label(left, 87, `−${data.window_s} с`, "start");
    label((left + right) / 2, 87, `−${data.window_s / 2} с`, "middle");
    label(right, 87, "сейчас", "end");
    for (const direction of [0, 1]) {
      let drawing = false;
      let path = "";
      for (const sample of data.samples) {
        const value = sample[metric]?.[direction];
        if (!Number.isFinite(value)) {
          drawing = false;
          continue;
        }
        const x = right - (right - left) * (data.now - sample.at) / data.window_s;
        const y = bottom - (bottom - top) * value / scale;
        const dot = `${x.toFixed(2)} ${y.toFixed(2)}`;
        path += drawing ? `L${dot} ` : `M${dot} h0.01 `;
        drawing = true;
      }
      chart.append(svgElement("path", {d: path, class: `gp-chart-series gp-series-${direction}`}));
    }
    const latest = data.samples.at(-1);
    return latest && data.now - latest.at <= 6 ? latest[metric] : undefined;
  }

  function openGraphs(project, link, layout = {}) {
    const panel = element("aside", "gp-panel gp-graphs");
    panel.setAttribute("aria-label", "Графики трафика");
    const header = element("header", "gp-head");
    const close = element("button", "gp-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Закрыть графики");
    header.append(element("h2", "", "Графики трафика"), close);
    const body = element("div", "gp-body");
    const label = element("label", "gp-field");
    const picker = element("select");
    label.append(element("span", "", "Линия к OVS"), picker);
    const settings = element("details", "gp-graph-settings");
    const metricLabel = element("label", "gp-field");
    const metricPicker = element("select");
    metricPicker.replaceChildren(...[["all", "Все метрики"], ["speed", "Скорость"],
      ["packets", "Пакеты в секунду"], ["drops", "Локальные дропы"]]
      .map(([key, title]) => new Option(title, key)));
    metricLabel.append(element("span", "", "Показывать"), metricPicker);
    const windowLabel = element("label", "gp-field");
    const windowPicker = element("select");
    windowPicker.replaceChildren(...[30, 60, 120].map(seconds => new Option(seconds + " с", seconds)));
    windowLabel.append(element("span", "", "Окно"), windowPicker);
    settings.append(element("summary", "", "Настройки графика"), metricLabel, windowLabel);
    const status = element("p", "gp-muted", "Загрузка…");
    const legend = element("div", "gp-chart-legend");
    legend.append(element("span", "gp-chart-key gp-series-0", "Устройство → OVS"),
      element("span", "gp-chart-key gp-series-1", "OVS → устройство"));
    body.append(label, settings, status);
    const plots = element("div");
    plots.hidden = true;
    plots.append(legend);
    const charts = new Map();
    for (const [key, title] of [["speed", "Скорость · кбит/с"], ["packets", "Пакеты · пак/с"],
        ["drops", "Локальные дропы TAP · за интервал"]]) {
      const section = element("section", "gp-chart");
      const row = element("div", "gp-chart-heading");
      const values = element("span", "gp-chart-values");
      const chart = svgElement("svg", {viewBox: "0 0 360 90", role: "img", "aria-label": title});
      row.append(element("h3", "", title), values);
      section.append(row, chart);
      plots.append(section);
      charts.set(key, {chart, values, section});
    }
    body.append(plots);
    panel.append(header, body);
    const graph = {link: layout.graph?.link || link || null,
      metric: layout.graph?.metric || "all", window: Number(layout.graph?.window) || 120};
    const card = {panel, kind: "graph", point: layout.point, graph};
    mountCard(card, header);
    if (!layout.point) saveCards();
    metricPicker.value = graph.metric;
    windowPicker.value = graph.window;
    let version = 0;
    let latest;
    close.onclick = () => closeCard(card);
    function draw() {
      if (!latest) return;
      const window = Math.min(graph.window, latest.window_s);
      const data = {...latest, window_s: window, samples: latest.samples.filter(sample => sample.at >= latest.now - window)};
      for (const [metric, {chart, values, section}] of charts) {
        section.hidden = graph.metric !== "all" && graph.metric !== metric;
        if (section.hidden) continue;
        const last = drawTraffic(chart, data, metric);
        const display = index => Number.isFinite(last?.[index]) ? rateFormat.format(last[index]) : "—";
        values.textContent = `↑ ${display(0)}  ↓ ${display(1)}`;
      }
    }
    function applyOptions() {
      graph.metric = metricPicker.value;
      graph.window = Number(windowPicker.value);
      draw();
      saveCards();
    }
    metricPicker.onchange = windowPicker.onchange = applyOptions;
    picker.onchange = () => {
      graph.link = picker.value;
      latest = undefined;
      saveCards();
      plots.hidden = true;
      status.textContent = "Загрузка…";
      update();
    };
    async function update() {
      clearTimeout(card.timer);
      const request = ++version;
      try {
        const query = graph.link ? "?" + new URLSearchParams({link: graph.link}) : "";
        const data = await call(`${endpoint}/panel/${project}/metrics${query}`, undefined, AbortSignal.timeout(5000));
        if (!cards.has(card) || request !== version) return;
        if (JSON.stringify(data.links) !== picker.dataset.links) {
          picker.replaceChildren(...data.links.map(item => new Option(`${item.name} ↔ OVS · ${item.tap}`, item.id)));
          picker.dataset.links = JSON.stringify(data.links);
        }
        if (graph.link !== data.link) {
          graph.link = data.link;
          saveCards();
        }
        picker.value = graph.link || "";
        picker.disabled = !graph.link;
        plots.hidden = !graph.link;
        status.textContent = !graph.link ? "В проекте нет линий к OVS."
          : data.samples.at(-1)?.speed ? "Весь трафик TAP" : "Ожидание измерений TAP…";
        latest = data;
        draw();
      } catch (error) {
        if (request === version) {
          plots.hidden = true;
          status.textContent = "Измерения недоступны. " + error.message;
        }
      }
      if (cards.has(card) && request === version) card.timer = setTimeout(update, 2000);
    }
    update();
  }

  function setupAddDevice(project, map) {
    addDeviceButton = element("button", "gp-add-device", "+ GOOSE");
    addDeviceButton.type = "button";
    addDeviceButton.setAttribute("aria-label", "Добавить GOOSE-устройство");
    addDeviceButton.onclick = () => {
      if (addDeviceForm) {
        addDeviceForm.remove();
        addDeviceForm = undefined;
        return;
      }
      const form = element("form", "gp-create gp-panel");
      form.setAttribute("aria-label", "Новое GOOSE-устройство");
      const body = element("div", "gp-body gp-form-fields");
      const name = field(body, "Имя устройства", "", () => {});
      name.required = true;
      name.pattern = "[a-z][a-z0-9\\-]{0,23}";
      const adapters = field(body, "Адаптеры Ethernet", 1, () => {}, "number");
      adapters.min = 1;
      adapters.max = 99;
      adapters.step = 1;
      adapters.required = true;
      const message = element("div", "gp-result");
      message.setAttribute("role", "status");
      const button = element("button", "gp-primary", "Добавить устройство");
      button.type = "submit";
      body.append(button, message);
      form.append(body);
      document.body.append(form);
      addDeviceForm = form;
      name.focus();
      form.onsubmit = async event => {
        event.preventDefault();
        const matrix = map.querySelector("g.canvas")?.getScreenCTM();
        if (!matrix) return;
        const point = new DOMPoint(window.innerWidth * 0.43, window.innerHeight * 0.45).matrixTransform(matrix.inverse());
        button.disabled = true;
        message.textContent = "Создание…";
        try {
          const result = await call(endpoint + "/panel/" + project + "/devices", {
            name: name.value, adapters: adapters.valueAsNumber, x: Math.round(point.x), y: Math.round(point.y),
          }, AbortSignal.timeout(40000));
          deviceStatuses[result.node_id] = "off";
          message.textContent = "Устройство добавлено. Подключите eth0 на схеме.";
        } catch (error) {
          message.textContent = error.message;
        } finally {
          button.disabled = false;
        }
      };
    };
    document.body.append(addDeviceButton);
    configButton = element("button", "gp-add-device gp-config-entry", "Конфигурация");
    configButton.type = "button";
    configButton.onclick = () => {
      const node = configuredNodes.find(item => item.id === activeCard?.id) || configuredNodes[0];
      if (node) openPanel(project, "node", node.id, true);
    };
    document.body.append(configButton);
    graphButton = element("button", "gp-add-device gp-graph-entry", "+ График");
    graphButton.type = "button";
    graphButton.onclick = () => openGraphs(project);
    document.body.append(graphButton);
  }

  function list(parent, title, rows) {
    const section = element("section", "gp-section");
    section.append(element("h3", "", title));
    const details = element("dl", "gp-list");
    for (const [label, value] of rows) {
      details.append(element("dt", "", label), element("dd", "", value));
    }
    section.append(details);
    parent.append(section);
  }

  function choice(values, current) {
    const select = element("select");
    for (const value of values) select.append(new Option(value, value));
    select.value = current;
    return select;
  }

  function field(parent, title, value, onChange, type = "text") {
    const control = Array.isArray(type) ? choice(type, value) : element("input");
    if (!Array.isArray(type)) {
      control.type = type;
      if (type === "number") control.step = "any";
      if (type === "checkbox") control.checked = value;
      else control.value = Array.isArray(value) ? value.join(", ") : value ?? "";
    }
    const label = element("label", "gp-field");
    label.append(element("span", "", title), control);
    parent.append(label);
    control.oninput = () => onChange(type === "checkbox" ? control.checked :
      type === "number" ? (control.value === "" ? null : control.valueAsNumber) : control.value);
    return control;
  }

  function editField(parent, title, target, key, change, type) {
    return field(parent, title, target[key], value => {
      target[key] = value;
      change();
    }, type);
  }

  function section(parent, title) {
    const details = element("details", "gp-form-section");
    const fields = element("div", "gp-form-fields");
    details.append(element("summary", "", title), fields);
    parent.append(details);
    return fields;
  }

  function numberList(value) {
    return value.trim() ? value.split(",").map(item => {
      const entry = item.trim();
      return /^\d+$/.test(entry) ? Number(entry) : entry;
    }) : [];
  }

  function renderDraft(parent, model, config, change, catalogUrl) {
    parent.replaceChildren();
    if (model.kind === "link") {
      editField(parent, "Показывать скорость", config, "show_rate", change, "checkbox");
      for (const stream of model.initial.streams) {
        field(parent, stream, config.streams.includes(stream), enabled => {
          config.streams = enabled ? [...config.streams, stream] : config.streams.filter(name => name !== stream);
          change();
        }, "checkbox");
      }
      return;
    }
    if (model.kind === "ovs") {
      const portEditor = element("div", "gp-form-fields");
      portEditor.dataset.editor = "ports";
      const mirrorEditor = element("div", "gp-form-fields");
      mirrorEditor.dataset.editor = "mirror";
      for (const [name, port] of Object.entries(config.ports)) {
        const fields = section(portEditor, name);
        const vlan = element("div", "gp-form-fields");
        const modes = ["access", "trunk", "native-tagged", "native-untagged"];
        if (!modes.includes(port.mode)) modes.push(port.mode);
        field(fields, "Режим порта", port.mode, mode => {
          port.mode = mode;
          port.tag = mode === "trunk" ? null : port.tag ?? 1;
          if (mode === "access") port.trunks = [];
          renderVlan();
          change();
        }, modes);
        function renderVlan() {
          vlan.replaceChildren();
          if (port.mode !== "trunk") editField(vlan, "VID", port, "tag", change, "number");
          if (port.mode !== "access") field(vlan, "Trunk VID · через запятую, пусто для всех", port.trunks, text => {
            port.trunks = numberList(text);
            change();
          });
        }
        fields.append(vlan);
        renderVlan();
        if (port.rate !== null) {
          editField(fields, "Входной лимит, кбит/с · 0 без лимита", port, "rate", change, "number");
          editField(fields, "Burst, кбит", port, "burst", change, "number");
        }
      }
      const mirrorSettings = element("div", "gp-form-fields");
      field(mirrorEditor, "Зеркалирование", config.mirror !== null, enabled => {
        config.mirror = enabled ? {output: "", sources: []} : null;
        renderMirror();
        change();
      }, "checkbox");
      function renderMirror() {
        mirrorSettings.replaceChildren();
        const mirror = config.mirror;
        if (!mirror) return;
        const ports = Object.keys(config.ports).sort();
        const sources = element("div", "gp-form-fields");
        function renderSources() {
          sources.replaceChildren(element("span", "", "Источники · вход и выход"));
          for (const port of ports) {
            const control = field(sources, port, mirror.sources.includes(port), checked => {
              mirror.sources = checked ? [...mirror.sources, port] : mirror.sources.filter(name => name !== port);
              change();
            }, "checkbox");
            control.disabled = port === mirror.output;
          }
        }
        field(mirrorSettings, "Порт назначения", mirror.output, output => {
          mirror.output = output;
          mirror.sources = mirror.sources.filter(name => name !== output);
          renderSources();
          change();
        }, ["", ...ports]);
        renderSources();
        mirrorSettings.append(sources, element("p", "gp-muted", "Порт назначения используется только для зеркалирования."));
      }
      mirrorEditor.append(mirrorSettings);
      renderMirror();
      parent.append(portEditor, mirrorEditor);
      return;
    }
    const publications = element("div", "gp-form-fields");
    publications.dataset.editor = "publisher";
    const subscriptions = element("div", "gp-form-fields");
    subscriptions.dataset.editor = "subscriber";
    const catalogState = element("p", "gp-result");
    catalogState.setAttribute("role", "status");
    const addPublication = element("button", "gp-secondary", "+ Публикация");
    const addSubscription = element("button", "gp-secondary", "Добавить подписку");
    const refresh = element("button", "gp-secondary", "Обновить потоки");
    const picker = element("select");
    const pickerLabel = element("label", "gp-field");
    pickerLabel.append(element("span", "", "Поток издателя"), picker);
    addPublication.disabled = picker.disabled = addSubscription.disabled = true;
    let catalog;
    let choices = [];
    let loading = false;

    function updateChoices() {
      choices = (catalog?.streams || []).filter(stream => stream.publisher !== config.device.device_id &&
        !config.subscriptions.some(item => item.stream_id === stream.stream_id));
      picker.replaceChildren(new Option(choices.length ? "Выберите поток" : "Доступных потоков нет", ""),
        ...choices.map((stream, index) => new Option(`${stream.stream_id} · ${stream.publisher}`, String(index))));
      picker.disabled = !choices.length || config.subscriptions.length >= 64;
      addSubscription.disabled = true;
      addPublication.disabled = !catalog || config.publications.length >= 64;
    }

    async function refreshCatalog() {
      if (loading) return false;
      loading = refresh.disabled = true;
      catalogState.textContent = "";
      try {
        catalog = await call(catalogUrl, undefined, AbortSignal.timeout(12000));
        updateChoices();
        return true;
      } catch (error) {
        catalogState.textContent = "Каталог потоков недоступен. " + error.message;
        return false;
      } finally {
        loading = refresh.disabled = false;
      }
    }

    function streamSection(stream, publication, expand = false) {
      const collection = publication ? config.publications : config.subscriptions;
      const group = publication ? publications : subscriptions;
      const caption = publication ? "Публикация" : "Подписка";
      const fields = section(group, caption + " · " + stream.stream_id);
      const outline = fields.parentElement;
      const remove = element("button", "gp-secondary gp-remove", "Удалить " + (publication ? "публикацию" : "подписку"));
      remove.onclick = () => {
        collection.splice(collection.indexOf(stream), 1);
        outline.remove();
        change();
        updateChoices();
      };
      outline.open = expand;
      if (!publication) {
        const schema = element("div");
        const sync = element("button", "gp-secondary", "Обновить из каталога");
        const renderSchema = () => {
          schema.replaceChildren();
          list(schema, stream.publisher, stream.dataset.map(item => [item.name, item.type]));
        };
        sync.onclick = async () => {
          if (!await refreshCatalog()) return;
          const source = catalog?.streams.find(item => item.stream_id === stream.stream_id && item.publisher === stream.publisher);
          if (!source) {
            catalogState.textContent = "Исходная публикация не найдена.";
            return;
          }
          Object.assign(stream, structuredClone(source));
          renderSchema();
          change();
        };
        renderSchema();
        fields.append(schema, sync, remove);
        return;
      }
      const dataset = section(fields, "DataSet");
      dataset.parentElement.open = expand;
      const datasetRows = element("div", "gp-form-fields");
      const addField = element("button", "gp-secondary", "+ Поле DataSet");
      const deleteFields = new Set();
      dataset.append(datasetRows, addField);
      function fieldButtons() {
        addField.disabled = stream.dataset.length >= 64;
        for (const button of deleteFields) button.disabled = stream.dataset.length <= 1;
      }
      function signalSection(signal, open = false) {
        const row = section(datasetRows, signal.name);
        const signalOutline = row.parentElement;
        signalOutline.open = open;
        editField(row, "Имя поля", signal, "name", () => {
          signalOutline.querySelector("summary").textContent = signal.name || "Поле";
          change();
        });
        const initial = element("div", "gp-form-fields");
        function renderInitial() {
          initial.replaceChildren();
          editField(initial, "Начальное значение", signal, "initial", change,
            signal.type === "BOOLEAN" ? "checkbox" : "number");
        }
        field(row, "Тип поля", signal.type, type => {
          signal.type = type;
          signal.initial = type === "BOOLEAN" ? false : 0;
          renderInitial();
          change();
        }, ["BOOLEAN", "INT32", "FLOAT32"]);
        const deleteField = element("button", "gp-secondary gp-remove", "Удалить поле");
        deleteField.onclick = () => {
          stream.dataset.splice(stream.dataset.indexOf(signal), 1);
          deleteFields.delete(deleteField);
          signalOutline.remove();
          fieldButtons();
          change();
        };
        deleteFields.add(deleteField);
        row.append(initial, deleteField);
        renderInitial();
      }
      for (const signal of stream.dataset) signalSection(signal);
      fieldButtons();
      addField.onclick = () => {
        let index = 1;
        while (stream.dataset.some(item => item.name === "field_" + index)) index++;
        const signal = {name: "field_" + index, type: "BOOLEAN", initial: false};
        stream.dataset.push(signal);
        signalSection(signal, true);
        fieldButtons();
        change();
      };
      const advanced = section(fields, "Параметры GOOSE");
      editField(advanced, "ID потока", stream, "stream_id", () => {
        outline.querySelector("summary").textContent = caption + " · " + stream.stream_id;
        change();
      });
      for (const [label, key, type] of [
          ["APPID", "appid", "number"], ["MAC получателя", "destination_mac"], ["GoCB reference", "gocb_ref"],
          ["DataSet reference", "dataset_ref"], ["GoID", "go_id"], ["confRev", "conf_rev", "number"],
      ]) editField(advanced, label, stream.goose, key, change, type);
      const vlan = stream.goose.vlan;
      editField(advanced, "Добавлять VLAN-тег", vlan, "enabled", change, "checkbox");
      editField(advanced, "VID", vlan, "vid", change, "number");
      editField(advanced, "PCP", vlan, "pcp", change, "number");
      const timing = stream.goose.timing;
      editField(advanced, "TAL, мс", timing, "tal_ms", change, "number");
      editField(advanced, "Период в установившемся режиме, мс", timing, "steady_interval_ms", change, "number");
      field(advanced, "Интервалы повторов, мс · через запятую", timing.retransmission_intervals_ms, text => {
        timing.retransmission_intervals_ms = numberList(text);
        change();
      });
      fields.append(remove);
    }
    for (const stream of config.publications) streamSection(stream, true);
    for (const stream of config.subscriptions) streamSection(stream, false);
    addPublication.onclick = () => {
      const device = config.device.device_id;
      let index = 1;
      while (config.publications.some(stream => stream.stream_id === `${device}.stream-${index}`
        || stream.goose.gocb_ref === `${device}/LLN0$GO$gcb${index}`
        || stream.goose.dataset_ref === `${device}/LLN0$DataSet${index}`)) index++;
      const occupied = new Set([...catalog.streams, ...config.publications, ...config.subscriptions].map(item => item.goose.appid));
      let appid = 1100;
      while (appid <= 65535 && occupied.has(appid)) appid++;
      if (appid > 65535) {
        catalogState.textContent = "Нет свободных APPID.";
        return;
      }
      const stream = structuredClone(catalog.template);
      stream.publisher = device;
      stream.stream_id = `${device}.stream-${index}`;
      stream.goose.appid = appid;
      stream.goose.go_id = stream.stream_id;
      stream.goose.gocb_ref = `${device}/LLN0$GO$gcb${index}`;
      stream.goose.dataset_ref = `${device}/LLN0$DataSet${index}`;
      stream.dataset = [{name: "field_1", type: "BOOLEAN", initial: false}];
      config.publications.push(stream);
      streamSection(stream, true, true);
      change();
      updateChoices();
    };
    picker.onchange = () => { addSubscription.disabled = !picker.value; };
    addSubscription.onclick = () => {
      const stream = structuredClone(choices[Number(picker.value)]);
      config.subscriptions.push(stream);
      streamSection(stream, false, true);
      change();
      updateChoices();
    };
    refresh.onclick = refreshCatalog;
    const publisherList = element("div", "gp-form-fields");
    publisherList.dataset.editor = "publisher";
    publisherList.append(publications, addPublication);
    const subscriberList = element("div", "gp-form-fields");
    subscriberList.dataset.editor = "subscriber";
    subscriberList.append(subscriptions, pickerLabel, addSubscription, refresh);
    parent.append(publisherList, subscriberList, catalogState);
    return refreshCatalog;
  }

  function renderSummary(panel, model) {
    const rows = [];
    if (model.kind === "device") {
      const subscriptions = model.telemetry?.subscriptions || [];
      const total = model.initial.subscriptions.length;
      rows.push(["Узел", {started: "Запущен", suspended: "Приостановлен", stopped: "Остановлен"}[model.status] || model.status]);
      rows.push(["Свежие подписки", model.telemetry?.available ?
        `${subscriptions.filter(item => item.status === "active").length} из ${total}` : "Нет телеметрии"]);
      rows.push(["Публикации", model.initial.publications.length]);
    } else if (model.kind === "ovs") {
      const modes = {};
      for (const port of model.ports) modes[port.mode] = (modes[port.mode] || 0) + 1;
      rows.push(["Порты", model.ports.length],
        ...Object.entries(modes).map(([mode, count]) => [mode, count]));
      if (model.initial.mirror) rows.push(["Зеркало", model.initial.mirror.output]);
    } else {
      const rate = index => model.rates ? rateFormat.format(model.rates[index] * 1000) : "—";
      rows.push(["Порты", model.ends.map(end => end.port).join(" ↔ ")],
        ["Скорость", `→${rate(0)} ←${rate(1)} кбит/с`],
        ["Захват", model.capturing ? "Идёт" : "Остановлен"]);
    }
    const details = element("dl", "gp-list gp-summary");
    for (const [label, value] of rows) details.append(element("dt", "", label), element("dd", "", value));
    panel.replaceChildren(details);
  }

  function renderFlow(panel, model, key) {
    panel.replaceChildren();
    const streams = model.initial[key];
    if (!streams.length) panel.append(element("p", "gp-muted",
      key === "publications" ? "Нет настроенных публикаций." : "Нет настроенных подписок."));
    const live = new Map((model.telemetry?.[key] || []).map(item => [item.stream, item]));
    for (const stream of streams) {
      const entry = live.get(stream.stream_id);
      const state = element("section", "gp-field-summary");
      const suffix = entry?.status === "expired" ? " · устарело" : entry?.status !== "active" ? " · ожидание" : "";
      state.append(element("div", "gp-stream-title", stream.stream_id + suffix));
      const values = element("dl", "gp-list gp-field-values");
      for (const field of stream.dataset) {
        const value = entry?.values?.[field.name];
        values.append(element("dt", "", field.name),
          element("dd", "", value === undefined ? "—" : typeof value === "boolean" ? Number(value) : value));
      }
      state.append(values);
      panel.append(state);
    }
  }

  function renderDetails(panel, model) {
    panel.replaceChildren();
    if (model.kind === "device") {
      const telemetry = model.telemetry;
      const entries = [["Узел GNS3", model.status === "started" ? "Запущен" : "Остановлен"]];
      if (telemetry?.available) entries.push(["Запуск приложения", telemetry.run]);
      else entries.push(["Телеметрия", telemetry?.reason || "Ожидание данных"]);
      list(panel, "Состояние", entries);
      for (const item of telemetry?.subscriptions || []) {
        const rows = [["Статус", labels[item.status] || item.status]];
        if (item.age_ms !== null) rows.push(["Последний кадр", (item.age_ms / 1000).toFixed(1) + " с назад"]);
        if (item.tal_ms !== null) rows.push(["TAL", item.tal_ms + " мс"]);
        if (item.st !== null && item.sq !== null) rows.push(["stNum / sqNum", item.st + " / " + item.sq]);
        for (const [name, value] of Object.entries(item.values)) rows.push([name, String(value) + (item.status === "active" ? "" : " · устарело")]);
        list(panel, item.stream, rows);
      }
      for (const publication of model.initial.publications) {
        list(panel, "Публикация · " + publication.stream_id,
          publication.dataset.map(item => [item.name, item.type + " · начальное " + String(item.initial)]));
      }
      return;
    }
    if (model.kind === "ovs") {
      for (const port of model.ports) {
        const rows = [["Режим", port.mode]];
        if (port.tag !== null) rows.push(["Access VID", port.tag]);
        rows.push(["Trunk VID", port.trunks.length ? port.trunks.join(", ") : port.mode === "trunk" ? "Все VLAN" : "—"]);
        if (port.rate !== null) rows.push(["Вход, кбит/с", port.rate || "Без лимита"]);
        list(panel, port.name, rows);
      }
      return;
    }
    list(panel, "Подключение", model.ends.map((end, index) => [index ? "Конец B" : "Конец A", end.name + " · " + end.port]));
    const formatted = index => model.rates ? (model.rates[index] * 1000).toFixed(2) + " кбит/с" : "Нет данных за полное окно";
    list(panel, "Скорость · окно 5 с", [["A → B", formatted(0)], ["B → A", formatted(1)]]);
    if (model.initial.streams.length) {
      list(panel, "Настроенные потоки", model.initial.streams.map((name, index) => [String(index + 1), name]));
    }
    if (model.datasets?.length) {
      list(panel, "DataSet в кадрах на линии", model.datasets.map(item => [item.go_id || "DataSet", item.dataset]));
    }
  }

  async function call(url, data, signal) {
    const options = {signal};
    if (data !== undefined) Object.assign(options, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
    });
    const response = await fetch(url, options);
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(result.error || ("HTTP " + response.status));
      error.status = response.status;
      throw error;
    }
    return result;
  }

  function openPanel(project, kind, id, configure = false, layout = {}) {
    const current = [...cards].find(card => card.kind === kind && card.id === id);
    if (current) {
      focusCard(current);
      if (configure) {
        current.configure = true;
        if (current.model) current.showView("draft");
      }
      return;
    }
    hideTooltip();
    const panel = element("aside", "gp-panel");
    if (configure) panel.classList.add("gp-config-workspace");
    panel.setAttribute("aria-label", "Параметры элемента");
    const header = element("header", "gp-head");
    const caption = element("div", "gp-caption");
    const eyebrow = element("div", "gp-eyebrow", "Параметры элемента");
    const heading = element("h2", "", "Загрузка…");
    const close = element("button", "gp-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Закрыть панель");
    close.onclick = () => {
      if (!state.dirty || window.confirm("Закрыть несохранённый черновик?")) closeCard(state);
    };
    caption.append(eyebrow, heading);
    header.append(caption, close);
    const overviewButton = element("button", "gp-back", "← Схема");
    overviewButton.hidden = true;
    const workspace = element("div", "gp-workspace-nav");
    workspace.hidden = true;
    const targetLabel = element("label", "gp-field");
    const targetPicker = element("select");
    targetLabel.append(element("span", "", "Элемент схемы"), targetPicker);
    const editorTabs = element("div", "gp-editor-tabs");
    workspace.append(targetLabel, editorTabs);
    const draftButton = element("button", "gp-secondary", "Настроить");
    draftButton.disabled = true;
    const warning = element("div", "gp-notice");
    warning.hidden = true;
    warning.setAttribute("role", "status");
    const overview = element("div", "gp-body");
    const summary = element("div");
    const flowTabs = element("div", "gp-editor-tabs gp-flow-tabs");
    flowTabs.hidden = true;
    flowTabs.setAttribute("role", "group");
    flowTabs.setAttribute("aria-label", "Состояния полей GOOSE");
    const flowContent = element("div");
    const flowButtons = new Map();
    for (const [key, label] of [["publications", "Публикации"], ["subscriptions", "Прием"]]) {
      const button = element("button", "gp-editor-tab", label);
      button.type = "button";
      button.onclick = () => {
        state.flow = key;
        updateFlow(state.model);
        saveCards();
      };
      flowTabs.append(button);
      flowButtons.set(key, button);
    }
    function updateFlow(data) {
      for (const [key, button] of flowButtons) button.setAttribute("aria-pressed", String(state.flow === key));
      renderFlow(flowContent, data, state.flow);
    }
    const details = element("details", "gp-overview-details");
    const detailBody = element("div");
    details.append(element("summary", "", "Подробности"), detailBody);
    details.hidden = true;
    const gatewaySection = element("section", "gp-gateway");
    gatewaySection.hidden = true;
    const gatewayStatus = element("dl", "gp-list gp-summary");
    const gatewayFiles = element("div", "gp-gateway-files");
    const gatewayInput = element("input");
    gatewayInput.type = "file";
    gatewayInput.accept = ".xml,text/xml,application/xml";
    gatewayInput.multiple = true;
    gatewayInput.setAttribute("aria-label", "Файлы NodeSet2");
    const gatewayUpload = element("button", "gp-secondary", "Загрузить NodeSet2");
    gatewayUpload.type = "button";
    const gatewayStart = element("button", "gp-primary", "Запустить");
    const gatewayStop = element("button", "gp-secondary", "Остановить");
    const gatewayRestart = element("button", "gp-secondary", "Перезапустить");
    const gatewayClear = element("button", "gp-secondary", "Удалить все");
    const gatewayActions = element("div", "gp-actions");
    gatewayActions.append(gatewayStart, gatewayStop, gatewayRestart, gatewayClear);
    const gatewayMessage = element("p", "gp-result");
    gatewayMessage.setAttribute("role", "status");
    const gatewayDetails = element("details", "gp-overview-details");
    gatewayDetails.open = true;
    const gatewayLog = element("pre", "gp-gateway-log");
    gatewayDetails.append(element("summary", "", "Журнал конвертера"), gatewayLog);
    gatewaySection.append(element("h3", "", "GOOSE → OPC UA"), gatewayStatus, gatewayInput,
      gatewayUpload, gatewayFiles, gatewayActions, gatewayMessage, gatewayDetails);
    overview.append(summary, flowTabs, flowContent, gatewaySection, details);
    const footer = element("div", "gp-panel-footer");
    const datasetButton = element("button", "gp-primary", "Изменить значения");
    datasetButton.hidden = true;
    footer.append(datasetButton);
    footer.append(draftButton);
    const nodeActions = element("div", "gp-node-actions");
    nodeActions.hidden = true;
    const lifecycle = Object.entries({start: "Старт", stop: "Стоп", reload: "Перезапуск"}).map(([action, label]) => {
      const button = element("button", "gp-secondary", label);
      button.onclick = () => changeTopology({action});
      nodeActions.append(button);
      return [action, button];
    });
    const nodeMessage = element("p", "gp-result gp-node-message");
    nodeMessage.setAttribute("role", "status");
    nodeActions.append(nodeMessage);
    const captureFeedback = element("div", "gp-capture-feedback");
    captureFeedback.hidden = true;
    captureFeedback.setAttribute("role", "status");
    const panelUrl = endpoint + "/panel/" + project + "/" + kind + "/" + id;
    let capture, download, wireshark, graphs;
    let capturePending = false;
    let captureGeneration = 0;

    function showCapture(model) {
      if (!capture) return;
      capture.hidden = model.capturing;
      capture.disabled = capturePending;
      download.hidden = wireshark.hidden = !model.capturing;
      const args = new URLSearchParams({
        protocol: window.location.protocol.slice(0, -1),
        project_id: project, link_id: id, project: document.title,
        name: model.ends.map(end => end.name).join("-"),
      });
      wireshark.href = "gns3+pcap://" + window.location.host + "/?" + args;
    }

    if (kind === "link") {
      graphs = element("button", "gp-secondary", "Графики");
      graphs.hidden = true;
      graphs.onclick = () => openGraphs(project, id);
      capture = element("button", "gp-primary", "Начать захват");
      capture.disabled = true;
      capture.onclick = async () => {
        capturePending = capture.disabled = true;
        captureFeedback.hidden = false;
        captureFeedback.textContent = "Запускаю захват…";
        try {
          const result = await call(panelUrl + "/capture", {});
          if (!result.capturing) throw new Error("GNS3 не подтвердил запуск.");
          captureGeneration++;
          state.model.capturing = true;
          renderSummary(summary, state.model);
          captureFeedback.textContent = "Захват запущен.";
        } catch (error) {
          captureFeedback.textContent = "Захват не запущен. " + error.message;
        } finally {
          capturePending = false;
          showCapture(state.model);
        }
      };
      wireshark = element("a", "gp-primary", "Wireshark");
      wireshark.hidden = true;
      wireshark.onclick = () => {
        captureFeedback.hidden = false;
        captureFeedback.textContent = "Если Wireshark не открылся, скачай PCAP.";
      };
      download = element("a", "gp-secondary", "PCAP");
      download.href = panelUrl + "/pcap";
      download.hidden = true;
      download.title = "Скачать текущий захват для Wireshark";
      footer.append(capture, wireshark, download, graphs);
    }
    const draft = element("div", "gp-body gp-editor");
    draft.hidden = true;
    draft.append(element("p", "gp-muted", "Черновик проекта. Действующие настройки показаны в обзоре."));
    const code = element("textarea", "gp-json");
    code.setAttribute("aria-label", "JSON черновика");
    code.spellcheck = false;
    code.hidden = true;
    const form = element("div", "gp-form-fields");
    const adapterGroup = element("div", "gp-adapter-group gp-form-fields");
    adapterGroup.dataset.editor = "node";
    adapterGroup.hidden = true;
    const adapter = field(adapterGroup, "Адаптеры Ethernet", 1, () => {}, "number");
    adapter.min = 1;
    adapter.max = 99;
    adapter.step = 1;
    const saveAdapters = element("button", "gp-secondary", "Сохранить адаптеры");
    const adapterHint = element("p", "gp-muted", "Остановите узел, чтобы изменить адаптеры.");
    saveAdapters.onclick = () => changeTopology({adapters: adapter.valueAsNumber});
    const adapterMessage = element("p", "gp-result");
    adapterMessage.setAttribute("role", "status");
    adapterGroup.append(saveAdapters, adapterHint, adapterMessage);
    const format = element("button", "gp-secondary gp-format", "Редактировать JSON");
    format.type = "button";
    format.setAttribute("aria-pressed", "false");
    const actions = element("div", "gp-actions");
    const check = element("button", "gp-secondary", "Проверить");
    const save = element("button", "gp-primary", "Сохранить черновик");
    const applyConfig = element("button", "gp-secondary", "Применить конфигурацию");
    applyConfig.hidden = true;
    applyConfig.onclick = () => {
      if (state.dirty) {
        message.textContent = "Сначала сохраните черновик.";
        return;
      }
      changeTopology({apply_config: state.revision});
    };
    const message = element("p", "gp-result");
    message.setAttribute("role", "status");
    const applyOvs = element("button", "gp-primary", "Применить к OVS");
    const refreshOvs = element("button", "gp-secondary", "Перечитать OVS");
    applyOvs.hidden = refreshOvs.hidden = true;
    actions.append(check, save, applyConfig, applyOvs, refreshOvs);
    draft.append(adapterGroup, form, code, format, actions, message);
    const datasetEditor = element("div", "gp-body gp-editor");
    datasetEditor.hidden = true;
    const datasetFields = element("div", "gp-form-fields");
    const datasetValues = element("div", "gp-form-fields");
    const selectStream = element("select");
    const streamLabel = element("label", "gp-field");
    streamLabel.append(element("span", "", "Публикация"), selectStream);
    const datasetActions = element("div", "gp-actions");
    const applyDataset = element("button", "gp-primary", "Применить DataSet");
    const readDataset = element("button", "gp-secondary", "Обновить");
    const datasetStatus = element("p", "gp-result");
    datasetStatus.setAttribute("role", "status");
    datasetFields.append(streamLabel, datasetValues);
    datasetActions.append(applyDataset, readDataset);
    datasetEditor.append(datasetFields, datasetActions, datasetStatus);
    panel.append(header, overviewButton, workspace, warning, overview, nodeActions, footer, captureFeedback, draft, datasetEditor);
    const state = {
      panel, kind, id, dirty: false, editVersion: 0, model: undefined, revision: 0,
      url: panelUrl, configure, point: layout.point, editor: layout.editor,
      flow: layout.flow === "subscriptions" ? layout.flow : "publications",
    };
    mountCard(state, header);
    if (!layout.point) {
      saveCards();
      close.focus();
    }

    let refreshStreams;
    let editor = "publisher";
    function showTargets() {
      const nodes = configuredNodes.some(item => item.id === id) ? configuredNodes :
        [...configuredNodes, {id, name: state.model.title}];
      const signature = JSON.stringify(nodes.map(item => [item.id, item.name]));
      if (state.targetSignature === signature) return;
      targetPicker.replaceChildren(...nodes.map(item => new Option(item.name, item.id)));
      targetPicker.value = id;
      state.targetSignature = signature;
    }
    function showSection() {
      if (state.model?.kind === "link") return;
      for (const child of form.children) {
        if (child.dataset.editor) child.hidden = child.dataset.editor !== editor;
      }
      if (state.model?.kind === "device") adapterGroup.hidden = editor !== "node";
      for (const button of editorTabs.querySelectorAll("button"))
        button.setAttribute("aria-pressed", String(button.dataset.editor === editor));
    }

    function initWorkspace(model) {
      if (model.kind === "link") return;
      showTargets();
      targetPicker.onchange = () => {
        openPanel(project, "node", targetPicker.value, true);
        targetPicker.value = id;
      };
      const editors = model.kind === "ovs"
        ? [["ports", "Порты и VLAN"], ["mirror", "Зеркалирование"]]
        : [["publisher", "Издатель"], ["subscriber", "Подписчик"], ["node", "Устройство"]];
      editor = editors.some(([key]) => key === state.editor) ? state.editor : editors[0][0];
      editorTabs.replaceChildren(...editors.map(([key, title]) => {
        const button = element("button", "gp-editor-tab", title);
        button.dataset.editor = key;
        button.onclick = () => {
          state.editor = editor = key;
          saveCards();
          showSection();
          if (key === "subscriber" || key === "publisher") refreshStreams?.();
        };
        return button;
      }));
    }

    const showView = view => {
      const editing = view !== "overview";
      const configuring = view === "draft" && kind === "node";
      draft.hidden = view !== "draft";
      datasetEditor.hidden = view !== "dataset";
      overview.hidden = footer.hidden = editing;
      nodeActions.hidden = editing || state.model?.kind !== "device";
      if (editing) captureFeedback.hidden = true;
      overviewButton.hidden = !editing;
      workspace.hidden = !configuring;
      if (configuring) showTargets();
      panel.classList.toggle("gp-editing", editing);
      panel.classList.toggle("gp-config-workspace", configuring);
      state.configure = configuring;
      saveCards();
      (editing ? overviewButton : draftButton).focus();
      if (view === "draft") refreshStreams?.();
    };

    state.showView = showView;

    let topologyBusy = false;
    let topologyGeneration = 0;
    function showTopology(model) {
      if (model.kind !== "device") return;
      const stopped = model.status === "stopped";
      for (const [action, button] of lifecycle) {
        button.disabled = topologyBusy || (action === "start" ? model.status === "started" :
          action === "stop" ? stopped : model.status !== "started");
      }
      saveAdapters.disabled = adapter.disabled = topologyBusy || !stopped;
      applyConfig.disabled = topologyBusy || !stopped;
      datasetButton.disabled = model.status !== "started";
      adapterHint.hidden = stopped;
    }
    async function changeTopology(command) {
      if (topologyBusy) return;
      const configured = command.apply_config !== undefined;
      const status = command.action ? nodeMessage : configured ? message : adapterMessage;
      if (command.adapters !== undefined && !adapter.reportValidity()) return;
      status.textContent = "Выполняется…";
      topologyBusy = true;
      showTopology(state.model);
      try {
        const node = await call(state.url + "/topology", command, AbortSignal.timeout(65000));
        if (!cards.has(state)) return;
        topologyGeneration++;
        state.model.status = node.status;
        state.model.adapters = node.properties.adapters;
        if (node.status !== "started") state.model.telemetry = null;
        adapter.value = state.model.adapters;
        renderSummary(summary, state.model);
        status.textContent = command.action ? "Команда выполнена." :
          configured ? "Конфигурация сохранена для следующего запуска." : "Адаптеры сохранены.";
      } catch (error) {
        status.textContent = error.message;
      } finally {
        topologyBusy = false;
        showTopology(state.model);
      }
    }
    overviewButton.onclick = () => showView("overview");
    draftButton.onclick = () => showView("draft");
    let dataset;
    let datasetBusy = false;

    function renderDataset(data) {
      dataset = data;
      datasetValues.replaceChildren();
      for (const [index, item] of data.fields.entries()) {
        field(datasetValues, item.name + " · " + item.type, data.values[index],
          value => { data.values[index] = value; }, item.type === "BOOLEAN" ? "checkbox" : "number");
      }
    }

    function datasetMessage(text, error = false) {
      datasetStatus.textContent = text;
      datasetStatus.className = error ? "gp-result gp-error" : "gp-result";
    }

    async function runDatasetCommand(write) {
      if (datasetBusy || (write && !dataset)) return;
      datasetBusy = true;
      const stream = selectStream.value;
      const values = dataset;
      if (!write) {
        dataset = undefined;
        datasetValues.replaceChildren();
      }
      selectStream.disabled = readDataset.disabled = applyDataset.disabled = true;
      for (const input of datasetValues.querySelectorAll("input")) input.disabled = true;
      datasetMessage(write ? "Применение…" : "Чтение значений…");
      try {
        const signal = AbortSignal.timeout(20000);
        const result = write
          ? await call(state.url + "/dataset", {stream, run: values.run, revision: values.revision, values: values.values}, signal)
          : await call(state.url + "/dataset?stream=" + encodeURIComponent(stream), undefined, signal);
        if (!cards.has(state)) return;
        renderDataset(result);
        datasetMessage(write && result.revision !== values.revision
          ? "Значения применены · ревизия " + result.revision : "Ревизия " + result.revision);
      } catch (error) {
        const uncertain = !error.status || error.status >= 500;
        if (write && uncertain) dataset = undefined;
        datasetMessage(write && uncertain ? "Нет подтверждения. Нажмите «Обновить» и сверите значения."
          : error.name === "TimeoutError" ? "Время ожидания ответа истекло." : error.message, true);
      } finally {
        datasetBusy = false;
        selectStream.disabled = readDataset.disabled = false;
        applyDataset.disabled = !dataset;
        for (const input of datasetValues.querySelectorAll("input")) input.disabled = false;
      }
    }

    datasetButton.onclick = () => {
      showView("dataset");
      runDatasetCommand(false);
    };
    selectStream.onchange = readDataset.onclick = () => runDatasetCommand(false);
    applyDataset.onclick = () => runDatasetCommand(true);
    let gatewayBusy = false;
    function renderGateway(data) {
      const rows = [
        ["Состояние", data.running ? `Работает · PID ${data.pid}` : "Остановлен"],
        ["Endpoint", data.endpoint],
        ["Захват", data.capture_iface],
        ["Адрес OPC UA", data.bridge_address || "не назначен"],
        ["NodeSet2", String(data.nodesets.length)],
      ];
      if (!data.available) rows.push(["Готовность", "Runtime или Python не найдены"]);
      gatewayStatus.replaceChildren();
      for (const [label, value] of rows) gatewayStatus.append(element("dt", "", label), element("dd", "", value));
      gatewayFiles.replaceChildren();
      if (!data.nodesets.length) {
        gatewayFiles.append(element("p", "gp-muted", "NodeSet2 не загружен."));
      }
      for (const file of data.nodesets) {
        const row = element("div", "gp-gateway-file");
        const remove = element("button", "gp-remove", "×");
        remove.type = "button";
        remove.title = "Удалить NodeSet2";
        remove.onclick = () => gatewayRun("remove_nodeset", {identifier: file.id},
          `NodeSet2 «${file.name}» удалён.`);
        row.append(element("span", "", `${file.name} · ${(file.bytes / 1024).toFixed(1)} КБ`), remove);
        gatewayFiles.append(row);
      }
      gatewayStart.disabled = gatewayBusy || !data.available || data.running;
      gatewayStop.disabled = gatewayBusy || !data.running;
      gatewayRestart.disabled = gatewayBusy || !data.available;
      gatewayClear.disabled = gatewayBusy || !data.nodesets.length;
      gatewayUpload.disabled = gatewayBusy || !gatewayInput.files.length;
      gatewayInput.disabled = gatewayBusy;
      gatewayLog.textContent = data.log || "Журнал пуст.";
    }
    async function gatewayRun(action, extra, success) {
      if (gatewayBusy) return false;
      gatewayBusy = true;
      gatewayMessage.className = "gp-result";
      gatewayMessage.textContent = "Выполняется…";
      for (const control of [gatewayInput, gatewayUpload, gatewayStart, gatewayStop, gatewayRestart, gatewayClear]) {
        control.disabled = true;
      }
      try {
        const result = await call(state.url + "/gateway", {action, ...extra}, AbortSignal.timeout(60000));
        if (!cards.has(state)) return false;
        state.model.gateway = result;
        renderGateway(result);
        gatewayMessage.className = "gp-result gp-ok";
        gatewayMessage.textContent = success;
        return true;
      } catch (error) {
        gatewayMessage.className = "gp-result gp-error";
        gatewayMessage.textContent = error.name === "TimeoutError" ? "Время ожидания ответа истекло." : error.message;
        return false;
      } finally {
        gatewayBusy = false;
        if (state.model?.gateway) renderGateway(state.model.gateway);
      }
    }
    function fileBase64(buffer) {
      const bytes = new Uint8Array(buffer);
      const parts = [];
      for (let index = 0; index < bytes.length; index += 32768) {
        parts.push(String.fromCharCode(...bytes.subarray(index, index + 32768)));
      }
      return btoa(parts.join(""));
    }
    gatewayUpload.onclick = async () => {
      const files = [...gatewayInput.files];
      if (!files.length) return;
      for (const file of files) {
        if (file.size > 8 * 1024 * 1024) {
          gatewayMessage.className = "gp-result gp-error";
          gatewayMessage.textContent = `Файл «${file.name}» больше 8 МиБ.`;
          return;
        }
        const content = fileBase64(await file.arrayBuffer());
        if (!await gatewayRun("upload_nodeset", {name: file.name, content},
          `NodeSet2 «${file.name}» загружен.`)) return;
      }
      gatewayInput.value = "";
    };
    gatewayInput.onchange = () => {
      gatewayUpload.disabled = !gatewayInput.files.length;
    };
    gatewayStart.onclick = () => gatewayRun("start", {}, "Конвертер запущен.");
    gatewayStop.onclick = () => gatewayRun("stop", {}, "Конвертер остановлен.");
    gatewayRestart.onclick = () => gatewayRun("restart", {}, "Конвертер перезапущен.");
    gatewayClear.onclick = () => {
      if (window.confirm("Удалить все загруженные NodeSet2?")) {
        gatewayRun("clear_nodesets", {}, "Все NodeSet2 удалены.");
      }
    };
    details.ontoggle = () => {
      if (details.open && state.model) renderDetails(detailBody, state.model);
    };
    code.oninput = () => { state.dirty = true; state.editVersion++; message.textContent = ""; };
    const showForm = () => {
      const config = JSON.parse(code.value);
      refreshStreams = renderDraft(form, state.model, config, () => {
        code.value = JSON.stringify(config, null, 2);
        code.oninput();
      }, endpoint + "/panel/" + project + "/streams");
      showSection();
      if (!draft.hidden) refreshStreams?.();
    };
    let ovsBusy = false;
    async function ovsOperation(write) {
      if (ovsBusy) return;
      if (!write && state.dirty && !window.confirm("Заменить несохранённые параметры текущей конфигурацией OVS?")) return;
      ovsBusy = true;
      applyOvs.disabled = refreshOvs.disabled = format.disabled = check.disabled = true;
      form.inert = true;
      code.readOnly = true;
      message.className = "gp-result";
      message.textContent = write ? "Применение параметров…" : "Чтение параметров моста…";
      try {
        const result = write
          ? await call(state.url + "/ovs", {config: JSON.parse(code.value), revision: state.ovsRevision}, AbortSignal.timeout(16000))
          : await call(state.url, undefined, AbortSignal.timeout(16000));
        if (!cards.has(state)) return;
        state.ovsRevision = result.ovs_revision;
        state.dirty = false;
        code.value = JSON.stringify(result.initial, null, 2);
        showForm();
        message.className = "gp-result gp-ok";
        message.textContent = write ? "Параметры применены к OVS." : "Параметры OVS обновлены.";
      } catch (error) {
        message.className = "gp-result gp-error";
        message.textContent = error.message;
      } finally {
        ovsBusy = false;
        form.inert = false;
        code.readOnly = false;
        applyOvs.disabled = refreshOvs.disabled = format.disabled = check.disabled = false;
      }
    }
    applyOvs.onclick = () => ovsOperation(true);
    refreshOvs.onclick = () => ovsOperation(false);
    format.onclick = async () => {
      if (code.hidden) {
        form.hidden = true;
        code.hidden = false;
        format.textContent = "Вернуться к форме";
        format.setAttribute("aria-pressed", "true");
        code.focus();
        return;
      }
      check.disabled = save.disabled = format.disabled = true;
      code.readOnly = true;
      try {
        const config = JSON.parse(code.value);
        const result = await call(state.url, {config, validate_only: true});
        if (result.errors?.length) throw new Error(result.errors.slice(0, 8).join("\n"));
        showForm();
        message.textContent = "";
        form.hidden = false;
        code.hidden = true;
        format.textContent = "Редактировать JSON";
        format.setAttribute("aria-pressed", "false");
      } catch (error) {
        message.className = "gp-result gp-error";
        message.textContent = error.message;
      } finally {
        code.readOnly = false;
        check.disabled = save.disabled = format.disabled = false;
      }
    };
    const submit = async validateOnly => {
      check.disabled = save.disabled = format.disabled = true;
      const editVersion = state.editVersion;
      try {
        const config = JSON.parse(code.value);
        const result = await call(state.url, {config, revision: state.revision, validate_only: validateOnly});
        if (result.errors?.length) throw new Error(result.errors.slice(0, 8).join("\n"));
        if (!validateOnly) {
          state.revision = result.revision;
          state.dirty = state.editVersion !== editVersion;
        }
        if (state.editVersion !== editVersion) return;
        message.className = "gp-result gp-ok";
        message.textContent = validateOnly ? "Проверка пройдена." : "Черновик сохранён · ревизия " + state.revision;
      } catch (error) {
        message.className = "gp-result gp-error";
        message.textContent = error.message;
      } finally {
        check.disabled = save.disabled = format.disabled = false;
      }
    };
    check.onclick = () => submit(true);
    save.onclick = () => submit(false);

    async function update() {
      if (!cards.has(state)) return;
      if (overview.hidden && state.model) {
        state.timer = setTimeout(update, 1500);
        return;
      }
      try {
        const generation = captureGeneration;
        const topologyVersion = topologyGeneration;
        const data = await call(state.url, undefined, AbortSignal.timeout(5000));
        if (!cards.has(state)) return;
        if (generation !== captureGeneration) data.capturing = state.model.capturing;
        if (topologyVersion !== topologyGeneration) {
          state.timer = setTimeout(update, 1500);
          return;
        }
        heading.textContent = data.title;
        eyebrow.textContent = {device: "GOOSE-устройство", ovs: "Коммутатор · " + data.bridge, link: "Связь GNS3"}[data.kind];
        if (!state.model) {
          code.value = JSON.stringify(data.kind === "ovs" ? data.initial : data.draft.config, null, 2);
          state.revision = data.draft.revision;
          state.model = data;
          initWorkspace(data);
          if (data.kind === "ovs") {
            state.ovsRevision = data.ovs_revision;
            save.hidden = true;
            applyOvs.hidden = refreshOvs.hidden = false;
            draft.firstElementChild.textContent = "Изменения вступают в силу после применения к мосту OVS.";
          }
          showForm();
          draftButton.disabled = false;
          if (data.kind === "device") {
            nodeActions.hidden = false;
            applyConfig.hidden = false;
            adapter.value = data.adapters;
          }
          if (state.configure) showView("draft");
        }
        if (data.kind === "device") {
          const streams = data.initial.publications.map(item => item.stream_id);
          const key = JSON.stringify(streams);
          if (state.publicationKeys !== key) {
            const selectedStream = selectStream.value;
            selectStream.replaceChildren(...streams.map(stream => new Option(stream, stream)));
            if (streams.includes(selectedStream)) selectStream.value = selectedStream;
            state.publicationKeys = key;
          }
          datasetButton.hidden = !streams.length;
        }
        renderSummary(summary, data);
        gatewaySection.hidden = !(data.kind === "device" && data.title === "goose-04");
        if (!gatewaySection.hidden && data.gateway) renderGateway(data.gateway);
        if (graphs) graphs.hidden = !data.tap;
        flowTabs.hidden = data.kind !== "device";
        if (data.kind === "device") updateFlow(data);
        if (capture && !data.capturing && state.model?.capturing) captureFeedback.hidden = true;
        showCapture(data);
        showTopology(data);
        details.hidden = false;
        if (details.open) renderDetails(detailBody, data);
        state.model = data;
        warning.hidden = true;
      } catch (error) {
        warning.hidden = false;
        warning.textContent = "Данные недоступны. " + error.message;
      }
      if (cards.has(state)) state.timer = setTimeout(update, 1500);
    }
    update();
  }

  document.addEventListener("dblclick", event => {
    const project = window.location.pathname.match(projectPattern);
    const target = event.target instanceof Element && event.target.closest("svg g.node[node_id], svg g.link[link_id]");
    if (!project || !target) return;
    const node = target.getAttribute("node_id");
    if (node && target.textContent.trim().startsWith("goose-monitor")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    openPanel(project[1], node ? "node" : "link", node || target.getAttribute("link_id"), Boolean(node));
  }, true);

  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || document.querySelector(activeLinkTool)) return;
    const project = window.location.pathname.match(projectPattern);
    const target = event.target.closest?.("svg#map g.node[node_id]");
    const id = target?.getAttribute("node_id");
    const name = target?.textContent.trim();
    if (project && id && (deviceStatuses[id] || name === "OVS" || name?.startsWith("goose-device-")
        || target.querySelector('image[href*="goose-plc.svg"]')))
      openPanel(project[1], "node", id);
  });

  let lastWheelZoom = -Infinity;
  document.addEventListener("wheel", event => {
    if (!observedMap?.isConnected || !event.ctrlKey || !event.deltaY ||
        !event.target.closest?.("svg#map, .gp-canvas-card")) return;
    const button = document.querySelector(event.deltaY < 0 ? 'button[mattooltip="Zoom in"]' : 'button[mattooltip="Zoom out"]');
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    const now = performance.now();
    if (now - lastWheelZoom < 65) return;
    lastWheelZoom = now;
    button.click();
  }, {capture: true, passive: false});
  document.addEventListener("mousedown", event => {
    if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        !projectPattern.test(window.location.pathname)) return;
    const target = event.target;
    if (!(target instanceof Element) || !target.matches("svg#map, svg#map > rect")) return;
    if (document.documentElement.style.cursor === "crosshair" || document.querySelector(activeLinkTool)) return;
    const selection = document.querySelector(activeSelection);
    const pan = document.querySelector(panButton);
    if (!selection || !pan) return;

    const map = target.closest("svg#map");
    canvasDrag = {map, selection};
    map.classList.add("gp-grabbing");
    // Switch before the map's native mousedown handler starts tracking motion.
    pan.click();
  }, true);
  function finishCanvasDrag(event) {
    if (!canvasDrag || (event.type === "mouseup" && event.button !== 0)) return;
    const {map, selection} = canvasDrag;
    canvasDrag = undefined;
    map.classList.remove("gp-grabbing");
    // Let the native map finish its mouseup handler before restoring selection.
    setTimeout(() => { if (selection.isConnected) selection.click(); }, 0);
  }
  window.addEventListener("mouseup", finishCanvasDrag, true);
  window.addEventListener("blur", finishCanvasDrag);
  refreshMap();
})();
