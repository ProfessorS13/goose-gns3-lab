(() => {
  "use strict";
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {bindKernelLink, kernelReading, manualBar, manualDatasetPayload};
    return;
  }
  if (window.gooseLabPanelInitialized) return;
  window.gooseLabPanelInitialized = true;
  const endpoint = document.currentScript?.dataset.panelApi || "http://127.0.0.1:3082";
  const projectPattern = /\/project\/([0-9a-f-]{36})(?:\/|$)/i;
  function ovsProject() {
    if (window.gooseLabApplication && !window.gooseLabApplication.isOvsProject()) return null;
    return window.location.pathname.match(projectPattern);
  }
  const labels = {waiting: "Ожидание", active: "Актуальна", expired: "Истекла"};
  const panButton = "button.pan-button";
  const activeSelection = "button.selection-button.mat-primary";
  const activeLinkTool = 'button[mattooltip="Add a link"].mat-primary';
  const svgNamespace = "http://www.w3.org/2000/svg";
  const rateFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1, minimumFractionDigits: 1});
  const linkModels = new WeakMap();
  let kernelStand, kernelCounters, kernelMatrix, kernelInventoryAt = 0, kernelMatrixAt = 0;
  let kernelDock;
  const cards = new Set();
  const metricRequests = new Map();
  const metricLayouts = new Map();
  const metricHistories = new Map();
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
  let addSwitchButton;
  let addSwitchForm;
  let configButton;
  let graphButton;
  let trafficTableButton;
  let inspector;
  let nodeDock;
  let workspace;
  let visibleReads = new AbortController();
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      visibleReads.abort();
      if (workspace) workspace.lock = undefined;
      metricRequests.clear();
    } else visibleReads = new AbortController();
  });
  let panelNotice;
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
      if (!placement && label.closest(".gp-kernel-link")) {
        const mid = path.getPointAtLength(length/2);
        placement = `translate(${mid.x + normalX*offset} ${mid.y + normalY*offset})`;
      }
      label.setAttribute("visibility", placement ? "visible" : "hidden");
      if (placement) label.setAttribute("transform", placement);
    }
  }

  function requestLayout() {
    if (layoutFrame) return;
    layoutFrame = requestAnimationFrame(() => {
      layoutFrame = undefined;
      if (observedMap?.isConnected) {
        positionKernelLinks(observedMap);
        layoutLabels(observedMap);
      }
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
    else if (changes.some(({target}) => target.matches("g.canvas, g.node, g.node_body"))) requestLayout();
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
    const viewport = observedMap.getBoundingClientRect();
    for (const card of cards) {
      const {panel, point, size} = card;
      if (!point) continue;
      const screen = new DOMPoint(point.x, point.y).matrixTransform(matrix);
      panel.style.setProperty("--gp-card-width", size.width ? size.width + "px" : "");
      panel.style.setProperty("--gp-card-height", size.height ? size.height + "px" : "");
      const right = Math.min(viewport.right, window.innerWidth) - 8;
      const bottom = Math.min(viewport.bottom, window.innerHeight) - 8;
      const left = Math.max(viewport.left, 0);
      const top = Math.max(viewport.top, 100);
      const visibleAnchor = screen.x >= left && screen.x < right && screen.y >= top && screen.y < bottom;
      const zoom = size.auto
        ? Math.max(0.7, Math.min(scale, (visibleAnchor ? right - screen.x : right - left) / panel.offsetWidth))
        : scale * size.zoom;
      panel.style.setProperty("--gp-card-scale", zoom);
      panel.style.setProperty("--gp-card-fit-height", size.auto
        ? Math.max(150, (visibleAnchor ? bottom - screen.y : bottom - top) / zoom) + "px" : "");
      panel.style.left = (size.auto && visibleAnchor
        ? Math.max(left, Math.min(screen.x, right - panel.offsetWidth * zoom)) : screen.x) + "px";
      panel.style.top = (size.auto && visibleAnchor
        ? Math.max(top, Math.min(screen.y, bottom - panel.offsetHeight * zoom)) : screen.y) + "px";
    }
  }

  function saveCards() {
    if (!cardProject) return;
    try {
      const layout = [...cards].map(({kind, id, point, graph, trafficLink, configure, flow, editor, size}) =>
        ({kind, id, point: point && {x: point.x, y: point.y}, graph, trafficLink, configure, flow, editor, size}));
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

  let fitButton;
  function fitWorkspace(includeCards) {
    const map = observedMap;
    const canvas = map?.querySelector("g.canvas");
    // GNS3 Web 2.2 binds its map context to the SVG canvas through D3.
    const context = canvas?.__data__;
    const nativeZoom = ["Reset zoom", "Zoom out"].map(label => document.querySelector(`button[mattooltip="${label}"]`));
    if (!context?.transformation || typeof context.getZeroZeroTransformationPoint !== "function"
        || nativeZoom.some(button => !button)) {
      throw new Error("Обзор недоступен в этой версии GNS3 Web.");
    }
    const matrix = mapMatrix();
    const mapMatrixInverse = map.getScreenCTM()?.inverse();
    if (!matrix || !mapMatrixInverse) throw new Error("Карта ещё загружается.");
    const inverse = matrix.inverse();
    const items = [...canvas.querySelectorAll("g.node[node_id], g.drawing[drawing_id]")].map(node => {
      const rect = node.getBoundingClientRect();
      const origin = new DOMPoint(rect.left, rect.top).matrixTransform(inverse);
      const end = new DOMPoint(rect.right, rect.bottom).matrixTransform(inverse);
      return {x: origin.x, y: origin.y, width: end.x - origin.x, height: end.y - origin.y, zoom: 1};
    });
    if (includeCards) {
      for (const {point, panel, size} of cards) {
        if (!point) continue;
        items.push({x: point.x, y: point.y, width: panel.offsetWidth, height: panel.offsetHeight,
          zoom: size.auto ? 1 : size.zoom, auto: size.auto});
      }
    }
    if (!items.length) return "Полотно пока пусто.";
    const viewport = map.getBoundingClientRect();
    const left = Math.max(78, viewport.left) + 16;
    const top = Math.max(106, viewport.top) + 16;
    const right = Math.min(window.innerWidth, viewport.right) - 16;
    const bottom = Math.min(window.innerHeight, viewport.bottom) - 16;
    function bounds(scale) {
      const zoom = item => item.auto ? Math.max(0.7, scale) : scale * item.zoom;
      return {
        left: Math.min(...items.map(item => item.x * scale)),
        top: Math.min(...items.map(item => item.y * scale)),
        right: Math.max(...items.map(item => item.x * scale + item.width * zoom(item))),
        bottom: Math.max(...items.map(item => item.y * scale + item.height * zoom(item))),
      };
    }
    let step = 10;
    let box;
    let fits;
    for (; step >= 1; step--) {
      box = bounds(step / 10);
      fits = box.right - box.left <= right - left && box.bottom - box.top <= bottom - top;
      if (fits) break;
    }
    nativeZoom[0].click();
    for (let index = 10; index > Math.max(1, step); index--) nativeZoom[1].click();
    const x = (left + right - box.left - box.right) / 2;
    const y = (top + bottom - box.top - box.bottom) / 2;
    const target = new DOMPoint(x, y).matrixTransform(mapMatrixInverse);
    const zero = context.getZeroZeroTransformationPoint();
    context.transformation.x = target.x - zero.x;
    context.transformation.y = target.y - zero.y;
    canvas.setAttribute("transform", `translate(${target.x}, ${target.y}) scale(${context.transformation.k})`);
    requestLayout();
    return fits ? "" : "Достигнут минимальный масштаб. Часть содержимого выходит за видимую область.";
  }

  function mountCard(card, header, savedSize = {}) {
    const {panel} = card;
    if (!cardLayer) {
      cardLayer = element("div", "gp-canvas-cards");
      document.body.append(cardLayer);
    }
    cardLayer.append(panel);
    panel.classList.add("gp-canvas-card");
    header.classList.add("gp-card-handle");
    card.size = {
      zoom: Number.isFinite(savedSize?.zoom) ? Math.max(0.6, Math.min(1.8, savedSize.zoom)) : 1,
      auto: savedSize?.auto === true,
      width: Number.isFinite(savedSize?.width) ? savedSize.width : null,
      height: Number.isFinite(savedSize?.height) ? savedSize.height : null,
      collapsed: savedSize?.collapsed === true,
    };
    addCardControls(card, header);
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

  function addCardControls(card, header) {
    const {panel, size} = card;
    const controls = element("div", "gp-card-controls");
    const button = (text, label, action) => {
      const control = element("button", "gp-card-button", text);
      control.type = "button";
      control.title = label;
      control.setAttribute("aria-label", label);
      control.onclick = action;
      controls.append(control);
      return control;
    };
    function refresh() {
      manual.textContent = Math.round(size.zoom * 100) + "%";
      auto.setAttribute("aria-pressed", String(size.auto));
      collapse.textContent = size.collapsed ? "▾" : "▴";
      collapse.setAttribute("aria-expanded", String(!size.collapsed));
      panel.classList.toggle("gp-collapsed", size.collapsed);
      positionPanel();
      saveCards();
    }
    function zoom(value) {
      size.auto = false;
      size.zoom = Math.max(0.6, Math.min(1.8, Math.round(value * 10) / 10));
      refresh();
    }
    button("−", "Уменьшить масштаб карточки", () => zoom(size.zoom - 0.1));
    const manual = button("100%", "Сбросить масштаб карточки", () => zoom(1));
    button("+", "Увеличить масштаб карточки", () => zoom(size.zoom + 0.1));
    const auto = button("Авто", "Подогнать карточку под видимую область", () => { size.auto = !size.auto; refresh(); });
    const collapse = button("▴", "Свернуть или развернуть карточку", () => { size.collapsed = !size.collapsed; refresh(); });
    controls.append(header.lastElementChild);
    header.append(controls);
    const grip = element("div", "gp-card-resize", "◢");
    grip.title = "Изменить ширину и высоту карточки";
    grip.setAttribute("aria-hidden", "true");
    panel.append(grip);
    grip.onpointerdown = event => {
      if (event.button !== 0) return;
      event.preventDefault();
      const scale = panel.getBoundingClientRect().width / panel.offsetWidth;
      const width = panel.offsetWidth, height = panel.offsetHeight;
      const x = event.clientX, y = event.clientY;
      grip.setPointerCapture(event.pointerId);
      grip.onpointermove = move => {
        if (move.pointerId !== event.pointerId) return;
        size.auto = false;
        size.width = Math.max(260, Math.min(1000, width + (move.clientX - x) / scale));
        size.height = Math.max(160, Math.min(1000, height + (move.clientY - y) / scale));
        positionPanel();
      };
      grip.onlostpointercapture = () => { grip.onpointermove = null; refresh(); };
    };
    manual.textContent = Math.round(size.zoom * 100) + "%";
    auto.setAttribute("aria-pressed", String(size.auto));
    collapse.textContent = size.collapsed ? "▾" : "▴";
    collapse.setAttribute("aria-expanded", String(!size.collapsed));
    panel.classList.toggle("gp-collapsed", size.collapsed);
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
      else if (item.kind === "traffic-table") openTrafficTable(item);
      else if (item.kind === "node" && configuredNodes.some(node => node.id === item.id))
        openPanel(project, "node", item.id, item.configure === true, item);
    }
  }

  function formatTraffic(value) {
    return Number.isFinite(value) ? rateFormat.format(value) : "—";
  }

  const deliveryPercentage = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 3});

  function formatMetric(metric, value) {
    if (!Number.isFinite(value)) return "—";
    if (metric === "receiver_unseen") return String(value);
    if (metric === "delivery_pct" || metric === "delivery_observed_pct") {
      if (value >= 99.9995 && value < 100) return "< 100";
      if (value > 0 && value < 0.0005) return "> 0";
      return deliveryPercentage.format(value);
    }
    return formatTraffic(value);
  }

  function archivedShare(net, field) {
    if (!net?.quality_ok || !(net.eligible > 0) || !Number.isFinite(net[field])) return "—";
    return formatMetric("delivery_pct", net[field] * 100);
  }

  function archivedUnseen(net) {
    if (!net?.quality_ok || !(net.eligible > 0) || !Number.isFinite(net.receiver_unseen)) return "—";
    const ratio = archivedShare(net, "receiver_unseen_ratio");
    const result = element("div", "", ratio === "—" ? String(net.receiver_unseen) : `${net.receiver_unseen} · ${ratio} %`);
    if (Number.isFinite(net.rx_followup_min_ms)) {
      const duration = formatTraffic(Math.floor(net.rx_followup_min_ms * 10) / 10);
      result.append(element("div", "", `Наблюдение ≥ ${duration} мс`));
    }
    return result;
  }

  function egressUsage(reading) {
    return reading?.status === "available" && Number.isFinite(reading.utilization_pct)
      ? reading.utilization_pct : null;
  }

  function egressDescription(reading) {
    const reasons = {no_egress_limit: "Выходной лимит выключен", limit_unverified: "Выходной лимит не подтверждён",
      counters_unavailable: "Счётчики TAP недоступны", discontinuous: "Нарушена непрерывность счётчиков или лимита"};
    const parts = [];
    if (egressUsage(reading) == null) parts.push(reasons[reading?.status] || "Нет измерения загрузки выхода");
    if (Number.isFinite(reading?.tx_bps)) parts.push(`TX ${formatTraffic(reading.tx_bps / 1000)} кбит/с`);
    if (Number.isFinite(reading?.avg_frame_bytes)) parts.push(`средний кадр ${formatTraffic(reading.avg_frame_bytes)} Б`);
    if (Number.isFinite(reading?.rx_bps)) parts.push(`RX ${formatTraffic(reading.rx_bps / 1000)} кбит/с`);
    if (reading?.limit_bps > 0) parts.push(`лимит ${formatTraffic(reading.limit_bps / 1000)} кбит/с`);
    return parts.join(" · ");
  }

  function archivedEgress(reading) {
    if (!reading) return "—";
    const details = element("details");
    const usage = egressUsage(reading);
    details.append(element("summary", "", usage == null ? "—" : `${formatTraffic(usage)} %`),
      element("small", "", egressDescription(reading)));
    const window = reading.window;
    if (reading.counter_scope === "active") details.append(element("p", "", "Снимки активной фазы"));
    if (window?.start_ns != null && window.end_ns != null) {
      details.append(element("p", "", `Интервал счётчиков TAP · ${window.start_ns} – ${window.end_ns} нс Unix UTC`));
    }
    if (Number.isFinite(window?.duration_s)) details.append(element("p", "", `Длительность по монотонным часам · ${window.duration_s} с`));
    return details;
  }

  function linkLabelText(model) {
    const rate = index => formatTraffic(model.sample?.speed?.[index]);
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

  function positionKernelLinks(map) {
    for (const group of map.querySelectorAll("g.gp-kernel-link")) {
      const matrix = group.getScreenCTM();
      if (!matrix) continue;
      const points = linkModels.get(group).ends.map(end => {
        const icon = map.querySelector(`g.node[node_id="${CSS.escape(end.node_id)}"] g.node_body image`);
        const transform = icon?.getScreenCTM();
        if (!transform) return null;
        const box = icon.getBBox();
        return new DOMPoint(box.x + box.width / 2, box.y + box.height / 2)
          .matrixTransform(transform).matrixTransform(matrix.inverse());
      });
      if (points.some(point => !point || !Number.isFinite(point.x) || !Number.isFinite(point.y))) {
        group.style.display = "none";
        continue;
      }
      group.style.display = "";
      const [a, b] = points;
      const d = `M${a.x},${a.y}L${b.x},${b.y}`;
      for (const path of group.querySelectorAll("path")) {
        if (path.getAttribute("d") !== d) path.setAttribute("d", d);
      }
    }
  }

  function bindKernelLink(group, currentEnds, open, toolActive) {
    function choose(event) {
      if (toolActive() || event.defaultPrevented) return;
      if (event.type === "click" && event.button !== 0) return;
      if (event.type === "keydown" && !["Enter", " "].includes(event.key)) return;
      const ends = currentEnds();
      if (ends?.length !== 2) return;
      event.preventDefault();
      event.stopPropagation();
      open(ends);
    }
    group.addEventListener("click", choose);
    group.addEventListener("keydown", choose);
  }

  function kernelReading(sample, port) {
    if (!sample || sample.paused) return {};
    const reading = sample.ports?.[port];
    return {bps:reading?.tx_l1?.["1s"]?.bps, carrier:reading?.carrier, queues:reading?.queues};
  }

  function drawKernelLinks(map, models) {
    const groups = new Map([...map.querySelectorAll("g.gp-kernel-link")]
      .map(group => [group.dataset.kernelPort, group]));
    const layer = map.querySelector("g.links");
    for (const model of models) {
      const ends = model.ends;
      if (ends?.length !== 2 || !layer) continue;
      const port = ends[0].tap;
      let group = groups.get(port);
      if (!group) {
        group = svgElement("g", {class:"gp-kernel-link", "data-kernel-port":port, tabindex:0, role:"button"});
        group.append(svgElement("path",{class:"ethernet_link gp-veth-stroke"}),
          svgElement("path",{class:"gp-link-hit","aria-hidden":"true"}));
        bindKernelLink(group, () => linkModels.get(group)?.ends, showKernelDock,
          () => Boolean(document.querySelector(activeLinkTool)));
        layer.append(group);
      }
      groups.delete(port);
      linkModels.set(group, {ends});
      group.setAttribute("aria-label", ends.map(e => e.name).join(" ↔ ") + " · Linux veth");
      group.setAttribute("aria-pressed", String(kernelDock?.port === port));
      const rates = ends.map(e => kernelReading(kernelCounters,e.tap).bps);
      const summary = kernelCounters?.paused ? "L1 · пауза" :
        "L1 ↑" + formatTraffic(rates[0] / 1000) + " ↓" + formatTraffic(rates[1] / 1000) + " кбит/с";
      drawRateLabel(group.querySelector(".ethernet_link"), null, summary);
    }
    for (const stale of groups.values()) stale.remove();
    if (kernelDock && !models.some(link=>link.ends?.[0]?.tap===kernelDock.port)) closeInspector();
  }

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
      drawRateLabel(path, model);
    }
    drawKernelLinks(map, kernelStand?.kernel_links || []);
    requestLayout();
  }

  function drawRateLabel(path, model, summary = model ? linkLabelText(model) : "") {
    let label = path.parentElement.querySelector(".gp-link-label");
    if (!summary) {
      label?.remove();
      return;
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
    if (event.target.closest(".gp-kernel-link")) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    const path = event.target.parentElement.querySelector("path.ethernet_link");
    if (!path) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const {clientX, clientY} = event;
    setTimeout(() => { if (path.isConnected) linkMenu(path, clientX, clientY); }, 0);
  }, true);

  function showKernelDock(ends) {
    const port = ends[0].tap;
    if (kernelDock?.port === port) return;
    if (inspector?.hasEdits?.() && !window.confirm("Закрыть несохранённый черновик?")) return;
    closeInspector();
    const panel = element("aside","gs-dock gs-kernel-dock");
    panel.setAttribute("aria-label","Межмостовой канал Linux veth");
    const header = element("header");
    const title = element("h2","","Межмостовой канал");
    const close = element("button","gs-kernel-close","×");
    close.setAttribute("aria-label","Закрыть карточку линии");
    close.onclick = closeInspector;
    header.append(title,close);
    const carrier = element("span");
    carrier.dataset.field = "carrier";
    const meta = element("p","gs-kernel-meta");
    meta.append("Linux veth (межмостовой) · carrier ",carrier);
    panel.append(header,meta);
    const sections = ends.map(end => {
      const section = element("section","gs-kernel-direction");
      section.dataset.port = end.tap;
      const heading = element("h3");
      const system = element("small");
      const facts = element("dl","gs-object-facts");
      const fields = {};
      for (const [key,label] of [["l1","TX L1 · 1 с"],["status","Профиль выхода"],["drops","Сбросы"]]) {
        fields[key] = element("dd");
        fields[key].dataset.field = key;
        facts.append(element("dt","",label),fields[key]);
      }
      const drops = Object.fromEntries(["Q0","Q1","Q2","Q3"].map(q => {
        const n = element("span");
        n.dataset.field = q;
        fields.drops.append(n);
        return [q,n];
      }));
      const configure = element("button","gs-kernel-configure","Настроить выход →");
      configure.onclick = () => requestWorkspacePage(workspaceUrl("stand", {labObject:end.node_id, labPort:end.tap}));
      section.append(heading,system,facts,configure);
      panel.append(section);
      return {port:end.tap,heading,system,fields,drops,configure};
    });
    const notice = element("p","gs-kernel-meta");
    panel.append(notice);
    kernelDock = {port,panel,carrier,sections,notice};
    document.body.append(panel);
    kernelMatrixAt = 0;
    observedMap?.querySelector(`g.gp-kernel-link[data-kernel-port="${CSS.escape(port)}"]`)?.setAttribute("aria-pressed","true");
    paintKernelDock();
  }

  function paintKernelDock() {
    if (!kernelDock || !kernelStand) return;
    const {sections,carrier,notice} = kernelDock;
    const bits = [];
    for (const section of sections) {
      const name = window.GooseTopology.port(kernelStand,section.port,kernelMatrix);
      const data = kernelReading(kernelCounters,section.port);
      const row = kernelMatrix?.ports?.find(p=>p.port===section.port);
      const state = row && window.GooseStandNetwork.portState(row);
      section.heading.textContent = name.label;
      section.system.textContent = name.system;
      section.fields.l1.textContent = Number.isFinite(data.bps) ? formatTraffic(data.bps/1000) + " кбит/с" : "—";
      section.fields.status.textContent = (!kernelCounters?.paused && {ok:"OK",exception:"Исключение",drift:"Drift"}[state]) || "—";
      section.fields.status.dataset.state = kernelCounters?.paused ? "" : state || "";
      for (const [q,label] of Object.entries(section.drops)) label.textContent = q + " " + (data.queues?.[q]?.drops ?? "—");
      bits.push(data.carrier ?? "—");
    }
    carrier.textContent = bits.join("/");
    notice.hidden = !kernelCounters?.paused;
    notice.textContent = kernelCounters?.reason || "Опрос приостановлен.";
  }

  async function refreshKernelData(request, isCurrent) {
    let stand = kernelStand;
    const now = Date.now();
    if (!stand || (!stand.kernel_links.length && now - kernelInventoryAt >= 10000)) {
      stand = await request("/stand");
      if (!isCurrent()) return;
      kernelStand = stand;
      kernelInventoryAt = now;
    }
    let counters = null;
    if (stand.kernel_links.length) {
      counters = await request("/stand-counters");
      if (!isCurrent()) return;
      if (!counters.paused && counters.topology_revision !== stand.topology_revision) {
        stand = await request("/stand");
        if (!isCurrent()) return;
        kernelInventoryAt = now;
        kernelMatrixAt = 0;
      }
    }
    kernelStand = stand;
    kernelCounters = counters;
    if (kernelDock && !counters?.paused && now - kernelMatrixAt >= 5000) {
      const matrix = await request("/project-qos");
      if (!isCurrent()) return;
      kernelMatrix = matrix;
      kernelMatrixAt = now;
    }
    paintKernelDock();
  }

  let liveMapSamples = {};
  async function refreshMap() {
    try {
      const project = ovsProject();
      const map = project && document.querySelector("svg#map");
      if (workspace && workspace.project !== project?.[1]) disposeWorkspace();
      if (map !== observedMap || (cardProject && cardProject !== project?.[1])) {
        geometry.disconnect();
        if (map) geometry.observe(map, {subtree: true, attributes: true, attributeFilter: ["d", "transform"]});
        hideTooltip();
        addDeviceButton?.remove();
        addDeviceForm?.remove();
        addSwitchButton?.remove();
        addSwitchForm?.remove();
        configButton?.remove();
        graphButton?.remove();
        trafficTableButton?.remove();
        trafficTableButton = undefined;
        closeInspector();
        panelNotice?.remove();
        panelNotice = undefined;
        fitButton?.remove();
        if (cardProject && project?.[1] !== cardProject) {
          cardProject = undefined;
          for (const card of cards) closeCard(card);
        }
        addDeviceButton = addDeviceForm = undefined;
        addSwitchButton = addSwitchForm = undefined;
        configButton = undefined;
        configuredNodes = [];
        observedMap = map;
        deviceStatuses = {};
        liveMapSamples = {};
        kernelStand = kernelCounters = kernelMatrix = undefined;
        kernelInventoryAt = kernelMatrixAt = 0;
        metricRequests.clear();
      }
      if (!map || document.hidden) return;
      if (!workspace) mountWorkspace(project[1], map);
      if (workspace.page !== "topology") return;
      if (nodeDock?.paused()) return;
      let data, lockKnown = false;
      try {
        const isCurrent = () => map.isConnected && ovsProject()?.[1] === project[1] &&
          (!workspace || ["topology","metrics"].includes(workspace.page));
        const request = path => call(endpoint + "/panel/" + project[1] + path, undefined, AbortSignal.timeout(8000));
        const lock = workspace.lock;
        if (!lock) return;
        lockKnown = lock.status_known === true;
        if (!isCurrent()) return;
        if (lock.status_known !== true || lock.blocked !== false) {
          kernelCounters = {paused:true,reason:lock.reason};
          kernelMatrixAt = 0;
          if (!workspace) mountWorkspace(project[1],map);
          drawKernelLinks(map,kernelStand?.kernel_links || []);
          paintKernelDock();
          return;
        }
        if (!workspace || workspace.page === "topology") {
          try { await refreshKernelData(request,isCurrent); }
          catch (error) {
            if (!isCurrent()) return;
            kernelCounters = {paused:true,reason:"Чтение ядерного канала недоступно. " + error.message};
            paintKernelDock();
          }
          if (!isCurrent()) return;
        }
        data = await request("/map");
      } catch (error) {
        if (!map.isConnected || ovsProject()?.[1] !== project[1]) return;
        if (!lockKnown) kernelCounters = {paused:true,reason:error.message};
        drawKernelLinks(map,kernelStand?.kernel_links || []);
        requestLayout();
        paintKernelDock();
        if (!panelNotice) {
          panelNotice = element("div", "gp-panel-notice");
          const text = element("span");
          text.setAttribute("role", "status");
          panelNotice.append(text);
          document.body.append(panelNotice);
        }
        const message = error.status === 404
          ? error.message
          : "Панель GOOSE временно недоступна. Проверяем подключение…";
        const text = panelNotice.firstElementChild;
        const button = panelNotice.querySelector("button");
        if (!button?.disabled && !panelNotice.dataset.activationError) text.textContent = message;
        if (error.canActivate && !button) {
          const activate = element("button", "gp-secondary", "Подключить GOOSE");
          activate.type = "button";
          const notice = panelNotice;
          activate.onclick = async () => {
            activate.disabled = true;
            delete notice.dataset.activationError;
            text.textContent = "Готовим коммутатор OVS и панель…";
            try {
              await call(`${endpoint}/panel/${project[1]}/activate`, {}, AbortSignal.timeout(70000));
              if (notice.isConnected) text.textContent = "GOOSE подключён. Загружаем панель…";
            } catch (activationError) {
              notice.dataset.activationError = "1";
              text.textContent = activationError.message;
              activate.disabled = false;
            }
          };
          notice.append(activate);
        }
        return;
      }
      if (map.isConnected && ovsProject()?.[1] === project[1]) {
        panelNotice?.remove();
        panelNotice = undefined;
        deviceStatuses = data.nodes || {};
        if (data.config_nodes) configuredNodes = data.config_nodes;
        if (data.nodes && !addDeviceButton) setupAddDevice(project[1], map);
        if (data.config_nodes && !cardProject) loadCards(project[1]);
        positionPanel();
        liveMapSamples = data;
        for (const [link, history] of metricHistories.get(project[1]) || []) {
          const sample = data[link]?.sample;
          recordMetricSamples(history, sample ? [sample] : [], data.delivery?.[link] || []);
        }
        if (data.nodes && !workspace) mountWorkspace(project[1], map);
        drawLinkLabels(map, data);
        drawNodeStatuses(map, deviceStatuses);
        for (const card of cards) card.updateTraffic?.();
      }
    } finally {
      setTimeout(refreshMap, 1000);
    }
  }

  function element(tag, className, value) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (tag === "select") item.classList.add("gp-select");
    if (value !== undefined) item.textContent = value;
    return item;
  }

  const chartTime = new Intl.DateTimeFormat("ru-RU", {hour: "2-digit", minute: "2-digit", second: "2-digit"});
  const chartTick = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});

  function sampleIndex(points, at) {
    let from = 0, to = points.length;
    while (from < to) {
      const middle = Math.floor((from + to) / 2);
      if (points[middle].at < at) from = middle + 1;
      else to = middle;
    }
    return from;
  }

  function recordMetricSamples(history, samples, pairs, changes) {
    function merge(points, incoming) {
      for (const sample of incoming) {
        if (!points.length || sample.at > points.at(-1).at) points.push(sample);
        else {
          const index = sampleIndex(points, sample.at);
          points.splice(index, Number(points[index].at === sample.at), sample);
        }
      }
    }
    merge(history.samples, samples);
    if (changes) merge(history.changes, changes);
    for (const {samples: points, latest, ...pair} of pairs) {
      if (!history.pairs.has(pair.id)) history.pairs.set(pair.id, {...pair, samples: []});
      const series = history.pairs.get(pair.id).samples;
      if (points) merge(series, points);
      if (latest) merge(series, [latest]);
    }
  }

  function visibleSamples(points, from, to) {
    const end = sampleIndex(points, to);
    return points.slice(sampleIndex(points, from), end + Number(points[end]?.at === to));
  }

  function plotPoints(samples, valueOf, xAt, discrete) {
    const points = [];
    let group;
    function flush() {
      if (!group) return;
      const extrema = [...new Set([group.first, group.min, group.max, group.last])];
      points.push(...extrema.sort((a, b) => a.at - b.at));
      group = undefined;
    }
    for (const sample of samples) {
      const value = valueOf(sample);
      const gap = !Number.isFinite(value) || (group && sample.at - group.last.at > 6);
      if (!discrete && gap) {
        flush();
        if (points.at(-1) != null) points.push(null);
      }
      if (!Number.isFinite(value)) continue;
      const column = Math.floor(xAt(sample.at));
      if (group && group.column !== column) flush();
      const point = {at: sample.at, value};
      if (!group) group = {column, first: point, last: point, min: point, max: point};
      else {
        group.last = point;
        if (value < group.min.value) group.min = point;
        if (value > group.max.value) group.max = point;
      }
    }
    flush();
    return points;
  }

  function drawTraffic(chart, data, metric, discrete = false, interactive = false) {
    const wide = chart.viewBox.baseVal.width > 360;
    const width = chart.viewBox.baseVal.width;
    const left = interactive || wide ? 70 : 48, right = width - (interactive ? 16 : 10);
    const top = interactive || wide ? 17 : 8, bottom = interactive ? 240 : wide ? 184 : 68;
    const tickY = bottom + (wide ? 23 : 19);
    let peak = 1;
    for (const sample of data.samples) {
      for (const value of sample[metric] || []) if (Number.isFinite(value)) peak = Math.max(peak, value);
    }
    const exponent = 10 ** Math.floor(Math.log10(peak));
    let scale = Math.ceil(peak / exponent) * exponent;
    if (metric === "delivery_pct" || metric === "delivery_observed_pct") scale = 100;
    if (metric === "egress_utilization_pct") scale = Math.max(100, scale);
    chart.replaceChildren();
    function label(x, y, caption, anchor) {
      const text = svgElement("text", {x, y, "text-anchor": anchor});
      text.textContent = caption;
      chart.append(text);
    }
    const yTicks = interactive ? 5 : 2;
    for (let tick = 0; tick <= yTicks; tick++) {
      const fraction = tick / yTicks;
      const y = bottom - (bottom - top) * fraction;
      chart.append(svgElement("line", {x1: left, x2: right, y1: y, y2: y, class: "gp-chart-grid"}));
      label(left - 6, y + 4, chartTick.format(scale * fraction), "end");
    }
    const xTicks = interactive ? Math.max(1, Math.min(12, Math.floor(data.window_s), Math.floor((right - left) / 85))) : 2;
    const xAt = at => right - (right - left) * (data.now - at) / data.window_s;
    const dateAt = at => new Date(data.wall_ms + (at - data.now) * 1000);
    for (let tick = 0; tick <= xTicks; tick++) {
      const remaining = data.window_s * (1 - tick / xTicks);
      const x = xAt(data.now - remaining);
      if (interactive) chart.append(svgElement("line", {x1: x, x2: x, y1: top, y2: bottom, class: "gp-chart-grid"}));
      label(x, tickY, interactive ? chartTime.format(dateAt(data.now - remaining))
        : remaining ? `−${remaining} с` : "сейчас", tick === 0 ? "start" : tick === xTicks ? "end" : "middle");
    }
    if (discrete) {
      for (const {at, value} of plotPoints(data.samples, sample => sample[metric]?.[0], xAt, true)) {
        const cx = xAt(at);
        const cy = bottom - (bottom - top) * value / scale;
        chart.append(svgElement("circle", {cx, cy, r: 2.4, class: "gp-delivery-point"}));
      }
    }
    if (metric === "egress_utilization_pct") {
      for (const limit of [95, 100]) {
        const y = bottom - (bottom - top) * limit / scale;
        chart.append(svgElement("line", {x1:left,x2:right,y1:y,y2:y,class:"gp-chart-limit","data-limit":limit}));
        label(right - 3, y - 2, limit + "%", "end");
      }
    }
    for (const direction of discrete ? [] : [0, 1]) {
      let drawing = false;
      let path = "";
      for (const point of plotPoints(data.samples, sample => sample[metric]?.[direction], xAt, false)) {
        if (!point) {
          drawing = false;
          continue;
        }
        const x = xAt(point.at);
        const y = bottom - (bottom - top) * point.value / scale;
        const dot = `${x.toFixed(2)} ${y.toFixed(2)}`;
        path += drawing ? `L${dot} ` : `M${dot} h0.01 `;
        drawing = true;
      }
      chart.append(svgElement("path", {d: path, class: `gp-chart-series gp-series-${direction}`}));
    }
    for (const mark of data.changes || []) {
      const x = xAt(mark.at);
      const marker = svgElement("line", {x1: x, y1: top, x2: x, y2: bottom, class: "gp-chart-change"});
      const title = svgElement("title", {});
      title.textContent = chartChangeLabel(mark, dateAt(mark.at));
      marker.append(title);
      chart.append(marker);
    }
    if (interactive) return {left, right, top, bottom, xAt, dateAt};
  }

  function chartChangeLabel(mark, date) {
    const target = [mark.node, mark.stream || (mark.kind === "config" ? "Конфигурация" : "DataSet")].filter(Boolean);
    if (mark.fields?.length) target.push([...new Set(mark.fields)].join(", "));
    target.push(({applied: "Применено", no_change: "Без изменений", rejected: "Отклонено",
      uncertain: "Результат не подтверждён"})[mark.status] || mark.status);
    return [chartTime.format(date), ...target].join(" · ");
  }

  function plotInspection(surface, chart, tooltip, metric, discrete, data, axes) {
    const points = data.samples.filter(point => point[metric]?.some(Number.isFinite));
    const cursor = svgElement("line", {y1: axes.top, y2: axes.bottom, class: "gp-chart-cursor"});
    cursor.style.display = "none";
    chart.append(cursor);
    const hide = () => { cursor.style.display = "none"; tooltip.hidden = true; };
    function show(event) {
      const bounds = chart.getBoundingClientRect();
      const x = (event.clientX - bounds.left) * chart.viewBox.baseVal.width / bounds.width;
      if (!points.length || x < axes.left || x > axes.right) return hide();
      const at = data.now - (axes.right - x) / (axes.right - axes.left) * data.window_s;
      const index = sampleIndex(points, at);
      const before = points[index - 1], after = points[index];
      const point = !after || (before && at - before.at <= after.at - at) ? before : after;
      const position = axes.xAt(point.at);
      cursor.setAttribute("x1", position);
      cursor.setAttribute("x2", position);
      cursor.style.display = "";
      const display = point[metric].map(value => formatMetric(metric, value));
      const time = chartTime.format(axes.dateAt(point.at));
      tooltip.textContent = discrete ? `${time} · ${display[0]}`
        : metric === "egress_utilization_pct" ? `${time} · L1 ${display[0]} % · L2 ${display[1]} % · ${egressDescription(point.egress)}`
        : `${time} · ↑ ${display[0]} · ↓ ${display[1]}`;
      tooltip.hidden = false;
      tooltip.style.left = Math.max(0, Math.min(surface.clientWidth - tooltip.offsetWidth, position + 10)) + "px";
    }
    surface.onpointermove = event => {
      surface.chartPointer = {clientX: event.clientX};
      show(surface.chartPointer);
    };
    surface.onpointerleave = () => {
      surface.chartPointer = null;
      hide();
    };
    if (surface.chartPointer) show(surface.chartPointer);
    else hide();
  }

  const trafficMetrics = [
    ["speed", "Скорость · кбит/с"], ["packets", "Пакеты · пак/с"], ["drops", "Локальные дропы TAP · за интервал"],
    ["egress_utilization_pct", "Загрузка выхода OVS · L1 / L2, %"],
  ];

  function trafficTableView() {
    const table = element("table", "gp-traffic-table gp-tap-table");
    const headerRow = table.createTHead().insertRow();
    for (const label of ["Метрика", "К OVS", "От OVS"]) {
      const heading = element("th", "", label);
      heading.scope = "col";
      headerRow.append(heading);
    }
    const tableBody = table.createTBody();
    const rows = new Map();
    for (const [key, title] of trafficMetrics) {
      const row = tableBody.insertRow();
      const heading = element("th", "", title);
      heading.scope = "row";
      row.append(heading);
      rows.set(key, [row.insertCell(), row.insertCell()]);
    }
    return {table, update(sample) {
      for (const [metric, cells] of rows) {
        if (metric === "egress_utilization_pct") {
          cells[0].textContent = "—";
          cells[1].textContent = formatTraffic(egressUsage(sample?.egress));
          cells[1].title = egressDescription(sample?.egress);
          continue;
        }
        cells.forEach((cell, index) => { cell.textContent = formatTraffic(sample?.[metric]?.[index]); });
      }
    }};
  }

  const deliveryMetrics = [
    ["delay_p95", "Задержка p95 · мкс", sample => sample?.delay?.p95_us],
    ["jitter_p95", "Джиттер p95 · мкс", sample => sample?.jitter?.p95_us],
    ["delivery_pct", "Приём на TAP ≤ 100 мс · %", sample => sample?.status === "ok" ? sample.delivery_pct : null],
    ["delivery_observed_pct", "Приём на TAP до конца наблюдения · %", sample => sample?.status === "ok" ? sample.delivery_observed_pct : null],
    ["receiver_unseen", "Без приёма на TAP до конца наблюдения · кадров",
      sample => ["ok", "no_frames"].includes(sample?.status) ? sample.receiver_unseen : null],
  ];

  function deliveryName(pair) {
    return `${pair.publisher} → ${pair.subscriber} · ${pair.stream}`;
  }

  function deliveryStatus(sample) {
    if (!sample || sample.status === "warming_up") return "Набор первого окна";
    if (sample.status === "clock_step") return "Скачок часов ВМ · повторный набор";
    if (sample.status === "capture_gap") return "Пауза захвата · повторный набор";
    if (sample.status === "capture_error") return "Ошибка захвата";
    if (sample.status === "no_window") return "Нет общей части захвата";
    if (sample.status === "invalid") {
      if (sample.capture_drops?.some(value => value === null || value > 0)) {
        const labels = {pcap_buffer: "буфер захвата", interface: "интерфейс", batch_limit: "лимит пачки"};
        const reasons = [];
        for (const [index, counters] of (sample.capture_drop_details || []).entries()) {
          if (!counters) continue;
          const positive = Object.entries(labels)
            .filter(([key]) => counters[key] > 0)
            .map(([key, label]) => `${label} ${counters[key]}`);
          if (positive.length) reasons.push(`${index === 0 ? "вход" : "выход"}: ${positive.join(", ")}`);
        }
        return ["Неполная запись", ...reasons].join(" · ");
      }
      if (sample.undecoded_goose?.some(Boolean)) return "Ошибка декодирования";
      if (sample.receiver_without_source) return `Выход без входной пары: ${sample.receiver_without_source}`;
      if (sample.receiver_ambiguous || sample.ambiguous) return "Неоднозначные совпадения";
      return "Обратный порядок меток";
    }
    if (sample.status === "no_frames") return "Нет кадров издателя";
    return `${sample.observed}/${sample.sent} кадров за ≤ 100 мс · окно ${formatTraffic(sample.window_s)} с`;
  }

  function applicationStatus(application) {
    const messages = {
      journal_unavailable: "Журнал подписчика недоступен",
      journal_warming: "Ожидание подтверждений журнала",
      clock_uncertain: "Часы захвата и журнала не согласованы",
      no_acceptance_evidence: "В журнале нет событий принятия",
      invalid_capture: "Сверка недоступна для этого окна",
    };
    const details = [];
    if (messages[application?.status]) details.push(messages[application.status]);
    if (application?.unconfirmed) details.push(`Без подтверждения: ${application.unconfirmed}`);
    if (application?.ambiguous) details.push(`Неоднозначно: ${application.ambiguous}`);
    const transitions = {
      SUBSCRIPTION_ACTIVATED: "Подписка активирована",
      SUBSCRIPTION_EXPIRED: "Истёк TAL",
      SUBSCRIPTION_RECOVERED: "Подписка восстановлена",
    };
    for (const name of new Set(application?.transitions?.map(event => event.event))) {
      if (transitions[name]) details.push(transitions[name]);
    }
    return details.join(" · ");
  }

  function deliveryTableView(detailed = false) {
    const section = element("section", "gp-delivery");
    const status = element("p", "gp-muted");
    const table = element("table", "gp-traffic-table gp-delivery-table");
    const header = table.createTHead().insertRow();
    const counters = detailed ? ["Пригодных TX", "RX ≤ 100 мс", "Подтверждено ПО"] : ["Пригодных TX / RX ≤ 100 мс / ПО"];
    const columns = ["Поток и пара", ...counters, ...deliveryMetrics.map(([, title]) => title)];
    if (detailed) columns.push("Качество");
    for (const label of columns) {
      const heading = element("th", "", label);
      heading.scope = "col";
      header.append(heading);
    }
    const body = table.createTBody();
    const tableScroll = element("div", "gp-table-scroll");
    tableScroll.append(table);
    section.append(element("h3", "", "Доставка GOOSE"), status, tableScroll);
    let previous;
    return {section, update(pairs) {
      const signature = JSON.stringify(pairs.map(({id, stream, publisher, subscriber, latest}) =>
        [id, stream, publisher, subscriber, latest]));
      if (signature === previous) return;
      previous = signature;
      table.hidden = !pairs.length;
      status.hidden = !!pairs.length;
      status.textContent = "Для линии нет настроенных пар издатель → подписчик.";
      body.replaceChildren();
      for (const pair of pairs) {
        const row = body.insertRow();
        const heading = element("th", "", pair.stream);
        heading.scope = "row";
        heading.title = deliveryName(pair);
        const sample = pair.latest;
        const app = sample?.application;
        heading.append(element("small", "", `${pair.publisher} → ${pair.subscriber}`));
        const detail = applicationStatus(app);
        if (!detailed) {
          if (sample?.status !== "ok") heading.append(element("small", "", deliveryStatus(sample)));
          if (detail) heading.append(element("small", "", detail));
        }
        row.append(heading);
        const networkValid = ["ok", "no_frames"].includes(sample?.status);
        let counts = networkValid ? [sample.sent, sample.observed, app?.confirmed ?? "—"] : ["—", "—", "—"];
        if (sample?.status === "invalid" && sample.receiver_without_source) {
          counts = [sample.sent, sample.observed, "—"];
        }
        const cells = (detailed ? counts : [counts.join(" / ")]).map(value => {
          const cell = row.insertCell();
          cell.textContent = value;
          return cell;
        });
        const countCell = cells.at(-1);
        countCell.title = "Пригодные кадры издателя / приём на TAP за 100 мс / подтверждения в журнале подписчика";
        if (app?.confirmed_by_run) {
          for (const [run, count] of Object.entries(app.confirmed_by_run)) countCell.title += `\n${run}: ${count}`;
        }
        for (const [metric, , value] of deliveryMetrics) row.insertCell().textContent = formatMetric(metric, value(sample));
        if (detailed) {
          const cell = row.insertCell();
          cell.textContent = cell.title = [deliveryStatus(sample), detail].filter(Boolean).join(" · ");
        }
      }
    }};
  }

  function openTrafficTable(layout = {}) {
    const title = "Таблица метрик";
    const panel = element("aside", "gp-panel gp-traffic-card");
    panel.setAttribute("aria-label", title);
    const header = element("header", "gp-head");
    const close = element("button", "gp-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Закрыть таблицу");
    header.append(element("h2", "", title), close);
    const body = element("div", "gp-body");
    const picker = element("select");
    const label = element("label", "gp-field");
    label.append(element("span", "", "Выходной порт OVS"), picker);
    const status = element("p", "gp-muted");
    const view = trafficTableView();
    const delivery = deliveryTableView();
    body.append(label, status, view.table, delivery.section);
    panel.append(header, body);
    const card = {panel, kind: "traffic-table", point: layout.point, trafficLink: layout.trafficLink || null};
    close.onclick = () => closeCard(card);
    picker.onchange = () => {
      card.trafficLink = picker.value;
      card.updateTraffic();
      saveCards();
    };
    card.updateTraffic = () => {
      const links = liveMapSamples.traffic_links || [];
      if (!card.trafficLink && links.length) {
        card.trafficLink = links[0].id;
        saveCards();
      }
      const current = links.find(link => link.id === card.trafficLink);
      const signature = JSON.stringify([links, current ? null : card.trafficLink]);
      if (signature !== picker.dataset.links) {
        picker.replaceChildren(...links.map(link => new Option(`${link.name} ↔ OVS · ${link.tap}`, link.id)));
        if (card.trafficLink && !current) picker.prepend(new Option("Выбранная линия недоступна", card.trafficLink));
        picker.dataset.links = signature;
      }
      picker.value = card.trafficLink || "";
      picker.disabled = !links.length;
      const sample = current ? liveMapSamples[current.id]?.sample : null;
      view.update(sample);
      delivery.update(current ? liveMapSamples.delivery?.[current.id] || [] : []);
      status.textContent = sample?.interval_s ? "Весь трафик TAP · интервал " + formatTraffic(sample.interval_s) + " с" :
        current ? "Ожидание измерений TAP…" : links.length ? "Выбери доступную линию." : "Нет доступных линий для измерения.";
    };
    mountCard(card, header, layout.size);
    card.updateTraffic();
    if (!layout.point) saveCards();
  }

  function openGraphs(project, link, layout = {}) {
    const host = layout.host;
    const panel = element(host ? "section" : "aside", host ? "gp-metric-card" : "gp-panel gp-graphs");
    panel.setAttribute("aria-label", "Графики трафика");
    const header = element("header", "gp-head");
    const close = element("button", "gp-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", host ? "Закрыть график" : "Закрыть графики");
    const title = element("h2", "", host ? "График трафика" : "Графики трафика");
    header.append(title, close);
    const body = element("div", "gp-body");
    const label = element("label", "gp-field");
    const picker = element("select");
    label.append(element("span", "", "Линия к OVS"), picker);
    const settings = element("details", "gp-graph-settings");
    const metricLabel = element("label", "gp-field");
    const metricPicker = element("select");
    metricPicker.replaceChildren(...[...(host ? [] : [["all", "Все метрики"]]), ...trafficMetrics, ...deliveryMetrics]
      .map(([key, title]) => new Option(title, key)));
    metricLabel.append(element("span", "", host ? "Метрика графика" : "Показывать"), metricPicker);
    const windowLabel = element("label", "gp-field");
    const windowPicker = element("select");
    windowPicker.replaceChildren(...[30, 60, 120].map(seconds => new Option(seconds + " с", seconds)));
    windowLabel.append(element("span", "", "Окно"), windowPicker);
    settings.append(element("summary", "", "Настройки графика"), metricLabel, windowLabel);
    const status = element("p", "gp-muted", "Загрузка…");
    const legend = element("div", "gp-chart-legend");
    legend.append(element("span", "gp-chart-key gp-series-0", "Устройство → OVS"),
      element("span", "gp-chart-key gp-series-1", "OVS → устройство"));
    const controls = element("div", "gp-metrics-controls");
    if (host) {
      controls.append(label, metricLabel);
      body.append(controls, status);
    } else body.append(label, settings, status);
    const plots = element("div");
    plots.hidden = true;
    plots.append(legend);
    const rangeBar = element("div", "gp-chart-range");
    const rangeField = element("div", "gp-chart-range-field");
    const track = element("div", "gp-chart-range-track");
    track.setAttribute("role", "group");
    track.setAttribute("aria-label", "Временной диапазон");
    const rail = element("div", "gp-chart-range-rail");
    const fill = element("div", "gp-chart-range-fill");
    rail.append(fill);
    track.append(rail);
    const handles = ["Начало интервала", "Конец интервала"].map(label => {
      const input = element("input");
      input.type = "range";
      input.min = 0;
      input.step = 1;
      input.setAttribute("aria-label", label);
      track.append(input);
      return input;
    });
    const rangeText = element("span", "gp-muted");
    const follow = element("button", "gp-secondary", "К прямому эфиру");
    follow.type = "button";
    rangeField.append(element("span", "", "Временной диапазон"), track);
    rangeBar.append(rangeField, rangeText, follow);
    if (host) plots.append(rangeBar);
    const earlier = element("button", "gp-secondary", "Загрузить более ранние замеры");
    earlier.type = "button";
    earlier.hidden = true;
    const markList = element("details", "gp-history-files");
    const markTitle = element("summary", "", "Изменения в интервале");
    const markRows = element("ul");
    markList.append(markTitle, markRows);
    markList.hidden = true;
    if (host) plots.append(earlier, markList);
    const trafficTable = element(host ? "section" : "details", "gp-metrics-readings");
    trafficTable.append(element(host ? "h2" : "summary", "", "Таблица метрик"));
    const tableView = trafficTableView();
    trafficTable.append(tableView.table);
    const deliveryTable = deliveryTableView(Boolean(host));
    trafficTable.append(deliveryTable.section);
    if (!host) plots.append(trafficTable);
    const pairLabel = element("label", "gp-field");
    const pairPicker = element("select");
    pairLabel.append(element("span", "", "Доставка GOOSE · поток и пара"), pairPicker);
    const deliveryInfo = element("p", "gp-muted");
    const charts = new Map();
    for (const [key, title] of [...trafficMetrics, ...deliveryMetrics]) {
      if (key === deliveryMetrics[0][0]) {
        if (host) controls.append(pairLabel);
        else plots.append(pairLabel);
        plots.append(deliveryInfo);
      }
      const section = element("section", "gp-chart");
      const row = element("div", "gp-chart-heading");
      const values = element("span", "gp-chart-values");
      const chart = svgElement("svg", {viewBox: host ? "0 0 720 272" : "0 0 360 90", role: "img", "aria-label": title});
      const surface = element("div", "gp-plot-surface");
      const tooltip = element("div", "gp-plot-tooltip");
      tooltip.hidden = true;
      surface.append(chart, tooltip);
      row.append(element("h3", "", title), values);
      section.append(row, surface);
      plots.append(section);
      charts.set(key, {chart, values, section, surface, tooltip});
    }
    if (host) plots.append(trafficTable);
    body.append(plots);
    panel.append(header, body);
    const graph = host ? layout.graph : {link: layout.graph?.link || link || null,
      metric: layout.graph?.metric || "all", window: Number(layout.graph?.window) || 120,
      pair: layout.graph?.pair || null};
    const interval = layout.interval || {};
    const card = {panel, kind: "graph", point: layout.point, graph};
    if (host) host.append(panel);
    else {
      mountCard(card, header, layout.size);
      if (!layout.point) saveCards();
    }
    const active = () => host ? panel.isConnected : cards.has(card);
    const remember = host ? layout.save : saveCards;
    metricPicker.value = graph.metric;
    if (!host) windowPicker.value = graph.window;
    let version = 0;
    let latest, plotHistory, timeDomain;
    let lastMarks;
    let plotWidth = 0, dragging;
    const observer = host ? new ResizeObserver(() => {
      const width = panel.clientWidth;
      if (width !== plotWidth) {
        plotWidth = width;
        draw();
      }
    }) : null;
    observer?.observe(panel);
    function dispose() {
      clearTimeout(card.timer);
      observer?.disconnect();
    }
    close.onclick = () => {
      if (host) {
        dispose();
        panel.remove();
        layout.remove?.();
      } else closeCard(card);
    };
    card.updateTraffic = draw;
    function moveBoundary(index, value) {
      if (!timeDomain) return;
      const {first, from, now, limit} = timeDomain;
      if (index === 0) interval.start = value <= 0 ? undefined : Math.min(first + value, now - 1);
      else interval.end = value >= limit ? undefined : Math.max(first + value, from + 1);
      draw();
    }
    function pointerValue(event) {
      const bounds = rail.getBoundingClientRect();
      return Math.round((event.clientX - bounds.left) / bounds.width * Number(handles[1].max));
    }
    handles.forEach((input, index) => {
      input.oninput = () => moveBoundary(index, input.valueAsNumber);
    });
    track.onpointerdown = event => {
      if (event.button !== 0 || !latest || !event.isPrimary) return;
      const value = pointerValue(event);
      const [first, last] = handles.map(input => input.valueAsNumber);
      const index = value <= (first + last) / 2 ? 0 : 1;
      dragging = index;
      track.setPointerCapture(event.pointerId);
      handles[index].focus({preventScroll: true});
      moveBoundary(index, value);
    };
    track.onpointermove = event => {
      if (dragging !== undefined && track.hasPointerCapture(event.pointerId)) {
        moveBoundary(dragging, pointerValue(event));
      }
    };
    track.onlostpointercapture = () => { dragging = undefined; };
    follow.onclick = () => {
      interval.end = undefined;
      draw();
    };
    earlier.onclick = () => loadHistory(plotHistory);
    async function loadHistory(history) {
      if (history.loading || (history.loaded && !history.before)) return;
      history.loading = true;
      const query = new URLSearchParams({link: graph.link});
      if (history.before) query.set("before", history.before);
      earlier.disabled = true;
      try {
        const data = await call(`${endpoint}/panel/${project}/metrics-history?${query}`, undefined, AbortSignal.timeout(7000));
        recordMetricSamples(history, data.samples, data.delivery, data.changes);
        history.before = data.before;
        history.loaded = true;
        history.error = false;
      } catch {
        history.error = true;
      } finally {
        history.loading = false;
        if (active() && plotHistory === history) draw();
      }
    }
    function draw() {
      const source = latest;
      if (!source) return;
      const liveSample = liveMapSamples[graph.link]?.sample;
      const availableEnd = Math.max(source.now, liveSample?.at ?? 0);
      const earliest = plotHistory ? Math.min(plotHistory.samples[0]?.at ?? Infinity,
        ...Array.from(plotHistory.pairs.values(), pair => pair.samples[0]?.at ?? Infinity)) : Infinity;
      const first = Math.floor(Math.min(earliest, availableEnd - 1));
      const now = host ? Math.max(first + 1, Math.min(interval.end ?? availableEnd, availableEnd)) : availableEnd;
      const from = host ? Math.min(now - 1, Math.max(first, interval.start ?? first))
        : now - Math.min(graph.window, source.window_s);
      const window = now - from;
      const within = point => point.at >= from && point.at <= now;
      const samples = host ? visibleSamples(plotHistory.samples, from, now)
        : source.samples.filter(point => within(point) && (!liveSample || point.at < liveSample.at));
      if (!host && liveSample && within(liveSample)) samples.push(liveSample);
      const sample = samples.at(-1);
      const baseWall = source.wall_ms ?? Date.now();
      const wall_ms = baseWall + (now - source.now) * 1000;
      const changes = host ? visibleSamples(plotHistory.changes, from, now) : [];
      const data = {now, window_s: window, samples, wall_ms, changes};
      if (host) {
        const limit = Math.ceil(availableEnd - first);
        timeDomain = {first, from, now, limit};
        const times = [chartTime.format(wall_ms - window * 1000), chartTime.format(wall_ms)];
        const offsets = [Math.round(from - first), interval.end === undefined ? limit : Math.round(now - first)];
        handles.forEach((input, index) => {
          input.max = limit;
          input.value = offsets[index];
          input.setAttribute("aria-valuetext", times[index]);
        });
        fill.style.insetInlineStart = (offsets[0] / limit * 100) + "%";
        fill.style.insetInlineEnd = ((limit - offsets[1]) / limit * 100) + "%";
        const live = interval.end === undefined;
        rangeText.textContent = times.join("–") + (live ? " · прямой эфир" : "");
        follow.disabled = live;
        title.textContent = `График · ${metricPicker.selectedOptions[0]?.textContent || "Трафик"}`;
        earlier.hidden = !plotHistory.before && !plotHistory.error;
        earlier.disabled = Boolean(plotHistory.loading);
        earlier.textContent = plotHistory.error ? "Повторить загрузку истории" : "Загрузить более ранние замеры";
        markList.hidden = !changes.length;
        const markKey = JSON.stringify(changes);
        if (markKey !== lastMarks) {
          lastMarks = markKey;
          markTitle.textContent = `Изменения в интервале (${changes.length})`;
          markRows.replaceChildren(...changes.map(mark => {
            const row = element("li");
            const link = element("a", "", chartChangeLabel(mark, wall_ms + (mark.at - now) * 1000));
            link.href = workspaceUrl("analysis", {labRun: mark.run, labTab: "changes"});
            link.onclick = async event => {
              if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              try {
                const {run} = await call(`${endpoint}/panel/${project}/scenario-runs`, undefined, AbortSignal.timeout(4000));
                if (!panel.isConnected) return;
                if (run?.id === mark.run && !run.archive) {
                  requestWorkspacePage(workspaceUrl("topology"));
                  return;
                }
              } catch { /* Archived runs can still be opened directly. */ }
              if (panel.isConnected) requestWorkspacePage(new URL(link.href));
            };
            row.append(link);
            return row;
          }));
        }
      }
      tableView.update(sample);
      const history = source.delivery || [];
      const livePairs = liveMapSamples.delivery?.[graph.link] ?? history;
      const current = host ? Array.from(plotHistory.pairs.values(), item => {
        const visible = visibleSamples(item.samples, from, now);
        return {...item, latest: visible.at(-1), visible};
      }) : livePairs.map(item => {
        const windows = history.find(point => point.id === item.id)?.samples || [];
        const points = new Map(windows.map(point => [point.at, point]));
        if (item.latest) points.set(item.latest.at, item.latest);
        const visible = [...points.values()].filter(within).sort((a, b) => a.at - b.at);
        return {...item, latest: visible.at(-1), visible};
      });
      deliveryTable.update(current);
      const pair = current.find(item => item.id === graph.pair) || current[0];
      const signature = JSON.stringify(current.map(item => [item.id, deliveryName(item)]));
      if (signature !== pairPicker.dataset.pairs) {
        pairPicker.replaceChildren(...current.map(item => new Option(deliveryName(item), item.id)));
        pairPicker.dataset.pairs = signature;
      }
      pairPicker.value = pair?.id || "";
      const showDelivery = graph.metric === "all" || deliveryMetrics.some(([key]) => key === graph.metric);
      pairLabel.hidden = !showDelivery || !pair;
      deliveryInfo.hidden = !showDelivery;
      const latestWindow = pair?.latest;
      deliveryInfo.textContent = pair ? deliveryStatus(latestWindow) :
        "Для линии нет настроенных пар издатель → подписчик.";
      legend.hidden = showDelivery && graph.metric !== "all";
      const utilization = graph.metric === "egress_utilization_pct";
      legend.firstElementChild.textContent = utilization ? "L1 · на проводе" : "Устройство → OVS";
      legend.lastElementChild.textContent = utilization ? "L2 · байты кадра" : "OVS → устройство";
      for (const [metric, {chart, values, section, surface, tooltip}] of charts) {
        const definition = deliveryMetrics.find(([key]) => key === metric);
        if (definition) {
          section.hidden = !pair || (graph.metric !== "all" && graph.metric !== metric);
          if (section.hidden) continue;
          const value = definition[2];
          const series = pair.visible
            .map(point => ({at: point.at, [metric]: [value(point)]}));
          render({...data, samples: series}, true);
          values.textContent = formatMetric(metric, value(latestWindow));
          continue;
        }
        section.hidden = graph.metric !== "all" && graph.metric !== metric;
        if (section.hidden) continue;
        if (metric === "egress_utilization_pct") {
          const series = samples.map(point => ({at: point.at, egress: point.egress, [metric]: globalThis.GooseUI.utilizationSeries(point.egress)}));
          render({...data, samples: series}, false);
          const [l1,l2] = globalThis.GooseUI.utilizationSeries(sample?.egress);
          const percent = v => v == null ? "—" : formatTraffic(v) + " %";
          values.textContent = ["L1 " + percent(l1), "L2 " + percent(l2), egressDescription(sample?.egress)].join(" · ");
        } else {
          render(data, false);
          values.textContent = `↑ ${formatTraffic(sample?.[metric]?.[0])}  ↓ ${formatTraffic(sample?.[metric]?.[1])}`;
        }
        function render(plot, discrete) {
          if (host) chart.setAttribute("viewBox", `0 0 ${Math.max(220, surface.clientWidth)} 272`);
          const axes = drawTraffic(chart, plot, metric, discrete, Boolean(host));
          if (axes) plotInspection(surface, chart, tooltip, metric, discrete, plot, axes);
        }
      }
      status.textContent = !graph.link ? "В проекте нет линий к OVS."
        : interval.end !== undefined ? "Просмотр истории · таблицы показывают последний замер в выбранном окне."
        : sample?.interval_s ? "Весь трафик TAP · интервал " + formatTraffic(sample.interval_s) + " с"
          : "Ожидание измерений TAP…";
    }
    metricPicker.onchange = () => {
      graph.metric = metricPicker.value;
      draw();
      remember();
    };
    windowPicker.onchange = () => {
      graph.window = Number(windowPicker.value);
      draw();
      remember();
    };
    pairPicker.onchange = () => {
      graph.pair = pairPicker.value;
      draw();
      remember();
    };
    picker.onchange = () => {
      graph.link = picker.value;
      latest = undefined;
      interval.start = interval.end = undefined;
      graph.pair = null;
      remember();
      plots.hidden = true;
      status.textContent = "Загрузка…";
      update();
    };
    async function update() {
      clearTimeout(card.timer);
      if (document.visibilityState !== "visible" || (!host && workspace && workspace.page !== "topology")) {
        card.timer = setTimeout(update, 2000);
        return;
      }
      const request = ++version;
      try {
        const query = graph.link ? "?" + new URLSearchParams({link: graph.link}) : "";
        const data = await requestMetrics(`${endpoint}/panel/${project}/metrics${query}`);
        if (!active() || request !== version) return;
        const unavailable = host && graph.link && data.link !== graph.link;
        const options = JSON.stringify([data.links, unavailable ? graph.link : null]);
        if (options !== picker.dataset.links) {
          picker.replaceChildren(...data.links.map(item => new Option(`${item.name} ↔ OVS · ${item.tap}`, item.id)));
          if (unavailable) picker.prepend(new Option("Выбранная линия недоступна", graph.link));
          picker.dataset.links = options;
        }
        if (!unavailable && graph.link !== data.link) {
          graph.link = data.link;
          remember();
        }
        picker.value = graph.link || "";
        picker.disabled = !data.links.length;
        plots.hidden = unavailable || !graph.link;
        latest = unavailable ? undefined : data;
        if (unavailable) status.textContent = "Выбранная линия недоступна.";
        else {
          if (host) {
            if (!metricHistories.has(project)) metricHistories.set(project, new Map());
            const lines = metricHistories.get(project);
            if (!lines.has(data.link)) lines.set(data.link, {samples: [], pairs: new Map(), changes: []});
            plotHistory = lines.get(data.link);
            recordMetricSamples(plotHistory, data.samples, data.delivery || [], data.changes);
            if (data.link && !plotHistory.loaded && !plotHistory.error) loadHistory(plotHistory);
          }
          draw();
        }
      } catch (error) {
        if (request === version) {
          plots.hidden = true;
          status.textContent = "Измерения недоступны. " + error.message;
        }
      }
      if (active() && request === version) card.timer = setTimeout(update, 2000);
    }
    update();
    if (host) return dispose;
  }

  function openMetrics(project, content) {
    const heading = element("header", "gp-metrics-head");
    const add = element("button", "gp-secondary", "+ График");
    const charts = element("div", "gp-metrics-grid gp-metrics-page");
    const active = new Set();
    const key = "goose-lab-metrics:" + project;
    const defaults = {link: null, metric: "egress_utilization_pct", pair: null};
    if (!metricLayouts.has(project)) {
      let saved;
      try {
        saved = JSON.parse(localStorage.getItem(key));
      } catch { /* A new layout is available if storage cannot be read. */ }
      const graphs = Array.isArray(saved) ? saved.filter(graph => graph && typeof graph === "object") : [defaults];
      metricLayouts.set(project, graphs.map(graph => ({
        graph: {
          link: typeof graph.link === "string" ? graph.link : defaults.link,
          metric: [...trafficMetrics, ...deliveryMetrics].some(([name]) => name === graph.metric)
            ? graph.metric : defaults.metric,
          pair: typeof graph.pair === "string" ? graph.pair : defaults.pair,
        },
        interval: {},
      })));
    }
    const items = metricLayouts.get(project);
    function save() {
      try {
        localStorage.setItem(key, JSON.stringify(items.map(item => item.graph)));
      } catch { /* The layout stays available during this browser session. */ }
    }
    function open(item) {
      const stop = openGraphs(project, null, {host: charts, ...item, save, remove: () => {
        active.delete(stop);
        items.splice(items.indexOf(item), 1);
        save();
      }});
      active.add(stop);
    }
    heading.append(element("h1", "gp-page-title", "Графики и таблицы метрик"), add);
    const recordings=element("details","gp-history-files"), records=element("div");
    recordings.append(element("summary","","Архив ручных записей"),records);
    const wanted=new URL(location.href).searchParams.get("labRun");
    const base=endpoint+"/panel/"+project, ctl=new AbortController();
    let historyReady=false, historyBusy=false;
    recordings.ontoggle=async()=>{
      if(!recordings.open || historyReady || historyBusy)return;
      historyBusy=true;
      try{
        const history=await call(base+"/history",undefined,ctl.signal);
        const rows=(history.scenario_runs || []).filter(r=>r.mode==="manual" && r.archive && r.artifact_schema_version==="1.1.0");
        if(ctl.signal.aborted)return;
        if(wanted)rows.sort((a,b)=>Number(b.id===wanted)-Number(a.id===wanted));
        records.replaceChildren(...rows.map(r=>{
          const item=element("p","gp-actions"), root=base+"/scenario-runs/"+encodeURIComponent(r.id);
          const json=element("a","gp-secondary","run.json"),zip=element("a","gp-secondary","ZIP");
          json.href=root+"/run.json";zip.href=root+"/archive";
          const date=Number.isFinite(r.started_ns) ? new Date(r.started_ns/1e6).toLocaleString("ru-RU") : r.id;
          item.append(element("span","",date+" · "+r.id.slice(0,8)),json,zip);
          return item;
        }));
        if(!rows.length)records.append(element("p","gp-muted","Нет ручных записей с артефактом версии 1.1.0."));
        historyReady=true;
      }catch(e){if(!ctl.signal.aborted)records.textContent=e.message;}finally{historyBusy=false;}
    };
    content.append(heading,recordings,charts);
    if(wanted)recordings.open=true;
    items.forEach(open);
    add.onclick = () => {
      const item = {graph: {...defaults}, interval: {}};
      items.push(item);
      open(item);
      save();
      charts.lastElementChild.querySelector("select")?.focus({preventScroll: true});
      charts.lastElementChild.scrollIntoView({block: "start"});
    };
    return () => { ctl.abort(); for (const stop of active) stop(); };
  }

  function requestMetrics(url) {
    const cached = metricRequests.get(url);
    if (cached && cached.until > performance.now()) return cached.promise;
    const entry = {until: Infinity};
    entry.promise = call(url, undefined, AbortSignal.timeout(5000)).then(data => {
      entry.until = performance.now() + 1000;
      return data;
    }, error => {
      if (metricRequests.get(url) === entry) metricRequests.delete(url);
      throw error;
    });
    metricRequests.set(url, entry);
    return entry.promise;
  }

  const workspacePages = new Map([["topology", "Схема и устройства"],
    ["stand", "Настройка стенда"],
    ["tests", "Сценарии и испытания"], ["analysis", "Анализ"], ["metrics", "Метрики"]]);
  const routeKeys = ["lab", "labRun", "labTab", "labScenario", "labMode", "labCompare", "labLeft", "labRight",
    "t1", "t2", "flow", "device", "page", "labObject", "labPort", "labLive", "labMaxLateUs", "labMaxSkewUs"];
  const runPhases = {starting: "Запуск узлов", preparing: "Подготовка и захват", running: "Проигрывание",
    recording: "Сохранение результатов", stopping: "Остановка узлов", analyzing: "Расчёт доставки", completed: "Завершён",
    failed: "Ошибка прогона", cancelled: "Остановлен оператором"};
  const runActive = run => run && !["completed", "failed", "cancelled"].includes(run.status);
  function runPhase(run) {
    if (run.status === "running") {
      if (run.mode === "manual") return "Идёт запись";
      if (run.phase === "quiescing") return "Остановка генераторов и снимок счётчиков";
      if (run.phase === "draining") {
        const duration = run.capture_tail_requested_ms;
        return Number.isFinite(duration) ? `Дозапись после остановки · не менее ${formatTraffic(duration / 1000)} с` :
          "Дозапись после остановки";
      }
      if (run.phase === "active_tail") {
        const duration = run.capture_tail?.seconds;
        const anchor = run.capture_tail?.source === "last_applied" ? "после изменения" : "после выполнения сценария";
        const label = `Работа трафика ${anchor}`;
        return Number.isFinite(duration) ? `${label} · не менее ${formatTraffic(duration)} с` : label;
      }
      if (run.capture_tail?.status === "recording") {
        const anchor = run.capture_tail.source === "last_applied" ? "после изменения" : "после сценария";
        return `Запись ${anchor} · ${run.capture_tail.seconds} с`;
      }
    }
    return runPhases[run.status];
  }

  function trafficPhasesSummary(run) {
    const phases = run.traffic_phases;
    if (!phases) return "";
    let drain = "";
    if (phases.status === "verified") {
      const duration = phases.drain_duration_lower_bound_ns;
      drain = Number.isFinite(duration) ? `Дозапись подтверждена ≥ ${formatTraffic(Math.floor(duration / 1e8) / 10)} с` :
        "Дозапись подтверждена";
    } else if (phases.status === "interrupted") {
      drain = "Дозапись прервана";
    } else if (phases.status === "unverified") {
      drain = "Дозапись не подтверждена";
    }
    const active = run.capture_tail;
    const anchor = active?.source === "last_applied" ? "после изменения" : "после выполнения сценария";
    const activeTail = active?.status === "verified" && Number.isFinite(active.seconds) ?
      `Работа трафика ${anchor} ≥ ${formatTraffic(active.seconds)} с` : "";
    return [activeTail, drain].filter(Boolean).join(" · ");
  }

  function workspaceUrl(page, params = {}) {
    const url = new URL(location.href);
    for (const key of routeKeys) url.searchParams.delete(key);
    if (page !== "topology") url.searchParams.set("lab", page);
    for (const [key, value] of Object.entries(params)) {
      if (value && routeKeys.includes(key)) url.searchParams.set(key, value);
    }
    return url;
  }

  function requestWorkspacePage(url) {
    if (url.href === location.href) return;
    const visit = () => { history.pushState(history.state, "", url); renderWorkspace(); };
    if (workspace.stand) workspace.stand.leave(visit);
    else if (workspace.canLeave?.() !== false) visit();
  }

  function mountWorkspace(project, map) {
    const root = element("div", "gp-project-workspace");
    const header = element("header", "gp-project-header");
    const brand = element(window.gooseLabApplication ? "button" : "strong", "gp-project-brand", "GOOSE Lab");
    if (window.gooseLabApplication) {
      brand.type = "button";
      brand.setAttribute("aria-label", "GOOSE Lab — проекты контроллера стенда");
      brand.onclick = window.gooseLabApplication.openCatalog;
    }
    const nav = element("nav", "gp-project-nav");
    nav.setAttribute("aria-label", "Разделы проекта");
    const content = element("main", "gp-workspace-page");
    const status = element("span", "gp-project-run");
    status.setAttribute("role", "status");
    status.hidden = true;
    const native = [...document.body.children].find(item => item.contains(map));
    native?.classList.add("gp-native-host");
    workspace = {project, root, nav, content, status, native, nativeInert: native?.inert ?? false};
    header.append(brand, nav, status);
    root.append(header, content);
    document.body.append(root);
    renderWorkspace();
  }

  function disposeWorkspace() {
    workspace.cleanup?.();
    workspace.scope?.abort();
    recordingGuard(false);
    if (workspace.native) {
      workspace.native.inert = workspace.nativeInert;
      workspace.native.classList.remove("gp-native-host");
    }
    workspace.root.remove();
    document.body.classList.remove("gp-workspace-active", "gp-workspace-map");
    workspace = undefined;
  }

  function renderWorkspace() {
    const {project, nav, content, native, nativeInert} = workspace;
    workspace.scope?.abort();
    workspace.scope = new AbortController();
    workspace.lock = undefined;
    workspace.manualRun = undefined;
    recordingGuard(false);
    workspace.status.hidden = true;
    metricRequests.clear();
    workspace.cleanup?.();
    workspace.cleanup = workspace.canLeave = workspace.stand = undefined;
    if (new URL(location.href).searchParams.get("labMode") === "manual") {
      history.replaceState(history.state,"",workspaceUrl("topology"));
    }
    const params = new URLSearchParams(location.search);
    const legacyEditor = params.get("lab") === "scenarios";
    const page = legacyEditor ? "tests" : workspacePages.has(params.get("lab")) ? params.get("lab") : "topology";
    const topology = page === "topology";
    workspace.page = page;
    workspace.href = location.href;
    document.body.classList.toggle("gp-workspace-map", topology);
    document.body.classList.toggle("gp-workspace-active", !topology);
    if (native) native.inert = !topology || nativeInert;
    nav.replaceChildren(...[...workspacePages].map(([id, label]) => {
      const link = element("a", "", label);
      link.href = workspaceUrl(id);
      if (id === page) link.setAttribute("aria-current", "page");
      link.onclick = event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        requestWorkspacePage(new URL(link.href));
      };
      return link;
    }));
    const worker=window.gooseLabApplication?.workerMode?.();
    if(worker){
      for(const [key,text] of [["redundancy","Испытания"],["redundancy-analysis","Результаты"]]) {
        const nativeLink=element("a","",text+" "+worker);
        const url=new URL(location.href);url.searchParams.set("lab",key);nativeLink.href=url.href;
        nav.append(nativeLink);
      }
    }
    content.replaceChildren();
    content.hidden = topology;
    content.scrollTop = 0;
    if (topology) {
      const current = workspace;
      const base = endpoint + "/panel/" + project;
      const bar=manualBar(current.root,{project, base, ui:window.GooseUI, signal:current.scope.signal,
        request:(path,body,signal)=>call(base+path,body,signal), link:workspaceUrl,
        inspect:(id,runId)=>{
          if (inspector?.hasEdits?.() && !window.confirm("Закрыть несохранённый черновик и открыть DataSet?")) return;
          closeInspector(); openPanel(project,"node",id,false,{inspector:true,manualRunId:runId});
        },
        state:(lock,run)=>{
          current.lock=lock;current.manualRun=run?.mode==="manual" && runActive(run) ? run : undefined;
          recordingGuard(Boolean(current.manualRun));
          current.status.textContent=runActive(run) ? runPhase(run)+" · "+run.scenario : "";
          current.status.hidden=!runActive(run);
        },
      });
      workspace.cleanup=bar.dispose;
    }
    if (!topology) closeInspector();
    if (page === "stand") {
      const stand = window.GooseStand.mount(content, {project, objectId:params.get("labObject"),port:params.get("labPort"),
        readContract:signal=>call("/api/live-contract",undefined,signal),
        call:(path,data,signal) => call(endpoint + path,data,signal)});
      workspace.stand = stand;
      workspace.cleanup = stand.dispose;
    }
    if (page === "tests") {
      if (!legacyEditor && params.get("labMode") !== "edit") {
        const controller = new AbortController();
        const request = (path, body) => call(endpoint+"/panel/"+project+path,body,
          AbortSignal.any([controller.signal,AbortSignal.timeout(60000)]));
        const dispose = window.GooseLive.scenarios(content,{project,request,workspaceUrl,
          initialScenario:params.get("labScenario"),readContract:()=>call("/api/live-contract",undefined,controller.signal)});
        workspace.cleanup=()=>{dispose();controller.abort();};
      }
      else openScenarios(project, content, !legacyEditor && params.get("labMode") !== "edit", params.get("labScenario"));
    }
    if (page === "metrics") {
      workspace.cleanup = openMetrics(project, content);
    }
    if (page === "analysis") {
      const run = params.get("labRun");
      if (window.GooseLive.projects[project] && /^[a-f0-9]{32}$/.test(params.get("labLive") || "")) {
        const controller=new AbortController();
        window.GooseLive.review(content,{id:params.get("labLive"),workspaceUrl,
          request:path=>call(endpoint+"/panel/"+project+path,undefined,controller.signal)});
        workspace.cleanup=()=>controller.abort();
      }
      else if (params.get("labCompare") === "1") openRunComparison(project, content, params);
      else if (params.has("labTab") && /^[0-9a-f]{32}$/.test(run || "")) openRunReview(project, content, run, params);
      else openHistory(project, content, run, !run && !params.has("labTab"));
    }
  }

  window.addEventListener("popstate", () => {
    if (!workspace || !location.pathname.includes(workspace.project)) return;
    const restored = new URL(location.href);
    const previous = new URL(workspace.href);
    restored.searchParams.delete("labCatalog");
    previous.searchParams.delete("labCatalog");
    if (restored.href === previous.href) return;
    if (workspace.stand?.dirty()) {
      history.replaceState(history.state, "", workspace.href);
      workspace.stand.leave(() => {history.pushState(history.state,"",restored);renderWorkspace();});
      return;
    }
    if (workspace.canLeave?.() === false) {
      history.pushState(history.state, "", workspace.href);
      return;
    }
    renderWorkspace();
  });
  window.addEventListener("goose-project-leave", event => {
    if (workspace?.stand?.dirty()) {
      event.preventDefault();
      workspace.stand.leave(() => { if (event.detail?.href) location.assign(event.detail.href); });
      return;
    }
    if (workspace?.canLeave?.() === false ||
        (inspector?.hasEdits?.() && !window.confirm("Закрыть несохранённый черновик элемента схемы?"))) {
      event.preventDefault();
    }
  });

  function manualBar(host,{project, base, ui, signal, request, link, inspect, state}) {
    const bar=element("section","gp-manual-bar");bar.setAttribute("aria-label","Ручная запись");
    const start=element("button","gl-button gl-primary","Начать ручную запись");
    const stop=element("button","gl-button","Завершить ручную запись");
    const quick=element("button","gl-button","Открыть DataSet");
    const picker=element("select");picker.setAttribute("aria-label","Устройство для DataSet");
    const note=element("span","gp-manual-status");note.setAttribute("role","status");
    const clock=element("time");
    const details=element("details","gp-manual-log"), count=element("summary"), journal=element("ol");
    details.append(count,journal);
    const archive=element("a","gl-button","Скачать ZIP"),replay=element("a","gl-button","Открыть сценарий");
    const analysis=element("a","gl-button","Анализ"),metrics=element("a","gl-button","Метрики");
    for (const b of [start,stop,quick]) b.type="button";
    bar.append(start,stop,clock,picker,quick,details,archive,analysis,metrics,replay,note);host.append(bar);
    let lock, run, reports, devices=[], listFor, lastReady, error="", busy=false, stopping=false;
    let dialog, generation=0, timer, clockAnchor;
    const active=()=>run && !["completed","failed","cancelled"].includes(run.status);
    const recording=()=>run?.project===project && run.mode==="manual" && run.status==="running" && !stopping;
    const stateSignal=()=>AbortSignal.any([signal,AbortSignal.timeout(15000)]);
    const idle=()=>lock?.status_known===true && lock.blocked===false && !active();
    function drawClock() {
      if (!clockAnchor) { clock.textContent="";return; }
      const elapsed=Math.max(0,clockAnchor.ms+(clockAnchor.running?performance.now()-clockAnchor.at:0));
      const seconds=Math.floor(elapsed/1000);
      clock.textContent=`${Math.floor(seconds/60)}:${String(seconds%60).padStart(2,"0")}`;
    }
    function paint() {
      const manual=run?.mode==="manual" && run.project===project;
      start.hidden=Boolean(active() && manual);start.disabled=busy || !idle();
      stop.hidden=!manual || !active();stop.disabled=busy || !recording();
      picker.hidden=quick.hidden=!recording();quick.disabled=busy || !picker.value;
      archive.hidden=!manual || !run.archive;replay.hidden=!manual || !run.replay_scenario_id;
      analysis.hidden=archive.hidden;metrics.hidden=archive.hidden || run.artifact_schema_version!=="1.1.0";
      if(!archive.hidden)archive.href=base+"/scenario-runs/"+encodeURIComponent(run.id)+"/archive";
      if(!analysis.hidden)analysis.href=link("analysis",{labRun:run.id});
      if(!metrics.hidden)metrics.href=link("metrics",{labRun:run.id});
      if(!replay.hidden)replay.href=link("tests",{labMode:"edit",labScenario:run.replay_scenario_id});
      details.hidden=!manual || !reports;clock.hidden=!manual || !clockAnchor;
      count.textContent=`Действий: ${reports?.total ?? 0}`;
      const phase={warmup:"Стабилизация",settle:"Стабилизация",measure:"Идёт запись",rx_tail:"Дозапись RX",cooldown:"Выдержка"};
      note.textContent=error || (manual && active() ? (stopping?"Завершаем запись":phase[run.phase]||"Подготовка записи")+" · Правки QoS и OVS заблокированы." :
        !idle()? (lock?.reason || "Ожидаем свободный стенд") : manual && run.status==="failed"? run.error||"Ошибка записи" : "");
      drawClock();
    }
    function showJournal(data) {
      reports=data;
      const rows=(data?.actions || []).slice(-5).reverse();
      journal.replaceChildren(...rows.map(a=>element("li","",`${Math.round(a.t_ms ?? a.at_ms)} мс · ${a.node} · ${a.stream || a.kind} · ${a.status}`)));
      if (Number.isFinite(data?.elapsed_ms)) clockAnchor={ms:data.elapsed_ms,at:performance.now(),running:recording()};
      else clockAnchor=null;
    }
    function activeDevices(inventory) {
      if(inventory?.project_id!==project) throw Error("Список устройств относится к другому проекту.");
      return inventory.nodes.filter(n=>n.kind==="device" && n.status==="started");
    }
    function setDevices(nodes) {
      const selected=picker.value;
      devices=nodes;
      const pubs=nodes.filter(n=>n.config?.publications?.length);
      picker.replaceChildren(...pubs.map(n=>{const o=element("option","",n.name);o.value=n.node_id;return o;}));
      if(pubs.some(n=>n.node_id===selected)) picker.value=selected;
    }
    async function read(signal) {
      const serial=generation;
      const [gate,activity]=await Promise.all([request("/console-lock",undefined,signal),request("/scenario-runs",undefined,signal)]);
      const item=activity.run;
      if(item && item.project!==project) throw Error("Сервер вернул запись другого проекта.");
      let evidence, inventory;
      if(item?.mode==="manual") {
        const path="/scenario-runs/"+encodeURIComponent(item.id);
        [evidence,inventory]=await Promise.all([
          lastReady===item.id ? reports : request(path+"/manual-actions",undefined,signal),
          item.status==="running" && listFor!==item.id ? request("/stand",undefined,signal) : null,
        ]);
      }
      return {gate,item,evidence,inventory,serial};
    }
    function update(res) {
      if(signal.aborted || res.serial!==generation || busy) return;
      if(run?.id!==res.item?.id) { stopping=false;listFor=lastReady=undefined; }
      run=res.item;lock=res.gate;
      if(res.inventory) { setDevices(activeDevices(res.inventory));listFor=run.id; }
      showJournal(res.evidence);
      if(run?.mode==="manual" && !active() && res.evidence) lastReady=run.id;
      state(lock,run);paint();
    }
    async function operation(fn) {
      if(busy || signal.aborted)return;
      busy=true;++generation;error="";paint();
      try { await fn(); }
      catch(e) { if(!signal.aborted) error=e.message; }
      finally {
        if(!signal.aborted) {
          busy=false;paint();
          try {update(await read(stateSignal()));} catch(e){if(!signal.aborted) fail(e);}
        }
      }
    }
    function fail(e) {
      if(busy || signal.aborted)return;
      lock={blocked:true,status_known:false,reason:e.message};
      state(lock,run);note.textContent=e.message;paint();
    }
    const poll=ui.visiblePoll({signal,read,update,onError:fail,active:res=>res.gate.blocked || !!active()});
    function setTimer(){
      clearInterval(timer);
      if(!signal.aborted && !document.hidden) timer=setInterval(drawClock,1000);
    }
    document.addEventListener("visibilitychange",setTimer);setTimer();
    start.onclick=()=>operation(async()=>{
      const scoped=stateSignal();
      const [gate,inventory]=await Promise.all([request("/console-lock",undefined,scoped),request("/stand",undefined,scoped)]);
      if(signal.aborted)return;
      const nodes=activeDevices(inventory);
      if(!nodes.length) throw Error("Нет запущенных управляемых устройств для ручной записи.");
      const accepted=await new Promise(resolve=>{
        dialog=ui.ConfirmDialog({title:"Начать ручную запись?",message:"Активные устройства: "+nodes.map(n=>n.name).join(", "),
          lock:gate,onConfirm:()=>resolve(true),onCancel:()=>resolve(false)});
      });
      if(!accepted || signal.aborted)return;
      run=await request("/scenario-runs/manual",{},stateSignal());
      if(signal.aborted)return;
      if(run.project!==project || run.mode!=="manual") throw Error("Ответ не относится к ручной записи проекта.");
      setDevices(nodes);listFor=run.id;stopping=false;state({status_known:true,blocked:true},run);
    });
    stop.onclick=()=>operation(async()=>{
      if(!recording())return;
      const id=run.id;
      const answer=await request("/scenario-runs/"+encodeURIComponent(id)+"/stop",{},stateSignal());
      if(signal.aborted)return;
      if(answer.id!==id || answer.project!==project) throw Error("Ответ завершения относится к другой записи.");
      stopping=true;run=answer;state(lock,run);
    });
    quick.onclick=()=>{if(recording() && devices.some(n=>n.node_id===picker.value)) inspect(picker.value,run.id);};
    picker.onchange=paint;
    paint();
    const size=typeof ResizeObserver==="function" ? new ResizeObserver(()=>{
      if(!signal.aborted) document.body.style.setProperty("--gp-manual-height",bar.offsetHeight+"px");
    }) : null;
    size?.observe(bar);
    return {dispose(){poll();size?.disconnect();document.body.style.removeProperty("--gp-manual-height");clearInterval(timer);
      document.removeEventListener("visibilitychange",setTimer);if(dialog?.open)dialog.close();bar.remove();}};
  }

  function manualDatasetPayload(project,stream,data,readRun,current,expected) {
    if(!data || !data.run || !stream) throw Error("Сначала прочитайте DataSet работающего устройства.");
    if((current?.id ?? null)!==readRun || (expected && expected!==readRun) ||
       (current && (current.project!==project || current.mode!=="manual" || current.status!=="running"))) {
      throw Error("Состояние записи изменилось. Обновите значения DataSet.");
    }
    return {stream,run:current?.id || data.run,revision:data.revision,values:data.values};
  }

  function activeManualRun(project) {
    return workspace?.project===project && workspace.page==="topology" ? workspace.manualRun : undefined;
  }

  function recordingGuard(locked) {
    document.body.classList.toggle("gp-manual-active",locked);
    if(locked) {
      for(const editor of document.querySelectorAll(".gp-panel .gp-editor:not(.gp-runtime-dataset),.gp-panel .gp-node-actions,.gp-add-device,.gp-add-switch")){
        if(!editor.inert){editor.dataset.recordingPause="";editor.inert=true;}
      }
    }else{
      for(const editor of document.querySelectorAll("[data-recording-pause]")){
        editor.inert=false;delete editor.dataset.recordingPause;
      }
    }
  }
  async function openScenarios(project, host, testing, initialScenario) {
    const url = `${endpoint}/panel/${project}/scenarios`;
    const runsUrl = `${endpoint}/panel/${project}/scenario-runs`;
    const screen = element("section", "gp-history gp-scenario-editor");
    const title = element("h1", "gp-page-title", "Сценарии и испытания");
    title.id = "gp-scenario-title";
    screen.setAttribute("aria-labelledby", title.id);
    const form = element("fieldset", "gp-body gp-scenario-form");
    form.disabled = true;
    const top = element("div", "gp-scenario-top");
    function control(parent, title, tag) {
      const label = element("label", "gp-field");
      const input = element(tag);
      label.append(element("span", "", title), input);
      parent.append(label);
      return input;
    }
    const scenarioPicker = control(top, "Сценарий проекта", "select");
    const name = control(top, "Название", "input");
    name.maxLength = 160;
    const status = element("p", "gp-result", "Загрузка сценариев…");
    status.setAttribute("role", "status");
    const code = control(form, "Скрипт сценария", "textarea");
    code.className = "gp-json gp-scenario-code";
    code.spellcheck = false;
    const phasePreview = element("div");
    const syntax = element("p", "gp-muted",
      'warmup(мс) — стабилизация, rx_tail(мс) — дозапись RX, cooldown(мс) — выдержка. Действие: at(мс, "узел", "публикация", [значения]).');
    let windowDefaults;
    function updatePhasePreview() {
      const timing = window.GooseLive.editorTiming(code.value, windowDefaults);
      phasePreview.replaceChildren(window.GooseLive.phaseSummary(timing));
      if (timing === null) phasePreview.append(element("p","gp-muted","Проверьте длительности фаз и отметки времени в скрипте."));
    }
    const catalog = element("div", "gp-scenario-top gp-scenario-catalog");
    const target = control(catalog, "Публикация для примера", "select");
    const fields = element("p", "gp-muted");
    fields.setAttribute("aria-live", "polite");
    const commands = element("div", "gp-actions");
    const runBar = element("div", "gp-actions gp-scenario-runbar");
    const runStatus = element("p", "gp-result");
    runStatus.setAttribute("role", "status");
    const trafficPanel = element("details", "gp-history-files");
    trafficPanel.append(element("summary", "", "Фоновая нагрузка"));
    const trafficInputs = element("div", "gp-form-fields");
    const trafficSource = control(trafficInputs, "Источник фона", "select");
    const trafficTarget = control(trafficInputs, "Получатель фона", "select");
    const trafficRate = control(trafficInputs, "Скорость, кбит/с · 0 без фона", "input");
    trafficRate.type = "number";
    trafficRate.min = 0;
    trafficRate.max = 125000;
    trafficRate.step = 1;
    trafficRate.value = 0;
    const trafficPcp = control(trafficInputs, "Тег фоновых кадров", "select");
    trafficPcp.append(new Option("Без тега", ""), ...Array.from({length: 8},
      (_, pcp) => new Option(`VID 0 · PCP ${pcp}`, String(pcp))));
    const trafficSize = control(trafficInputs, "Длина кадра без FCS, Б", "input");
    Object.assign(trafficSize, {type: "number", min: 60, max: 1514, step: 1, value: 1000, required: true});
    trafficPcp.addEventListener("change", () => { trafficSize.max = trafficPcp.value === "" ? 1514 : 1518; });
    trafficPanel.append(trafficInputs);
    const experiment = element("section", "gp-section gp-experiment");
    experiment.append(element("h2", "", "Регистрация всего проекта"),
      element("p", "gp-muted", "Захват всех GOOSE-потоков на портах и журнал каждого устройства. Устройство и пару можно выбрать в анализе."));
    const preparationReport = element("div");
    preparationReport.setAttribute("aria-live", "polite");
    const deadlineFields = element("div", "gp-form-fields");
    const maxLateness = control(deadlineFields, "Максимальное опоздание, мкс", "input");
    const maxSkew = control(deadlineFields, "Максимальный разброс группы, мкс", "input");
    for (const input of [maxLateness, maxSkew]) {
      input.type = "number";
      input.min = "1";
      input.max = "1000000";
      input.step = "1";
      input.required = true;
    }
    const advanced = element("details", "gl-details");
    advanced.append(element("summary", "", "Допуски точности планировщика (расширенные)"), deadlineFields);
    if (testing) experiment.append(advanced);
    let preparation;
    function button(parent, text, handler, primary = false) {
      const item = element("button", primary ? "gp-primary" : "gp-secondary", text);
      item.type = "button";
      item.onclick = handler;
      parent.append(item);
      return item;
    }
    const file = element("input");
    file.type = "file";
    file.accept = ".goose,.json,application/json,text/plain";
    file.hidden = true;
    let streams = [], scenarios = [], id = "", revision = 0, dirty = false, imported = null;
    let run, polling, stopRequested;
    const tabs = element("nav", "gp-experiment-nav");
    tabs.setAttribute("aria-label", "Сценарии и испытания");
    const edit = element("a", "", "Редактор сценариев");
    const test = element("a", "", "Подготовка и запуск");
    (testing ? test : edit).setAttribute("aria-current", "page");
    for (const link of [edit, test]) {
      link.onclick = event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (link === test && !testing && !validLimits()) return;
        if (link.getAttribute("aria-current") !== "page") requestWorkspacePage(new URL(link.href));
      };
      tabs.append(link);
    }
    function refreshLinks() {
      edit.href = workspaceUrl("tests", {labMode: "edit", labScenario: id});
      test.href = workspaceUrl("tests", {labScenario: id, labMaxLateUs:maxLateness.value, labMaxSkewUs:maxSkew.value});
    }
    refreshLinks();
    function selectedTraffic() {
      const rate = trafficRate.valueAsNumber || 0;
      return rate ? {source: trafficSource.value, target: trafficTarget.value, rate_kbps: rate,
        frame_bytes: trafficSize.valueAsNumber, ...(trafficPcp.value === "" ? {} : {pcp: Number(trafficPcp.value)})} : null;
    }
    function experimentPayload() {
      const deadlines = {max_late_us: maxLateness.valueAsNumber, max_skew_us: maxSkew.valueAsNumber};
      return {revision, traffic: selectedTraffic(), deadlines};
    }
    const validLimits = () => maxLateness.reportValidity() && maxSkew.reportValidity();
    function resetPreparation() {
      preparation = undefined;
      preparationReport.replaceChildren();
      if (testing) renderRun();
    }
    function showPreparation(result) {
      const rows = Object.entries(result.paths).map(([name, path]) => {
        const vlan = [path.vlan.mode, path.vlan.tag !== null && `VID ${path.vlan.tag}`,
          path.vlan.trunks.length && `trunk ${path.vlan.trunks.join(", ")}`].filter(Boolean).join(" · ");
        return [name, `${ovsPortTitle(path.tap, path)} · ${vlan} · публикаций ${path.publications}, подписок ${path.subscriptions}`];
      });
      const qosPorts = result.qos_ports ?? (result.qos?.port ? {[result.qos.port]: result.qos} : {});
      for (const qos of Object.values(qosPorts)) {
        rows.push(["Выходной QoS", egressLabel(qos)]);
      }
      rows.push(["Сценарий", `${result.steps} действий`], ["Фон", result.traffic
        ? `${result.traffic.source} → ${result.traffic.target} · ${result.traffic.rate_kbps} кбит/с` : "Выключен"]);
      if (result.deadlines) rows.push(["Жёсткое реальное время",
        `Опоздание ≤ ${result.deadlines.max_late_us} мкс · разброс группы ≤ ${result.deadlines.max_skew_us} мкс`]);
      preparationReport.replaceChildren();
      list(preparationReport, "Параметры прогона", rows);
      const checks = element("ul", "gp-preflight-checks");
      for (const item of result.checks) {
        const prefix = {ok: "Готово", warn: "Проверить", error: "Блокирует запуск"}[item.level];
        const row = element("li", "", `${prefix} · ${item.label}. ${item.detail}`);
        row.dataset.level = item.level;
        checks.append(row);
      }
      preparationReport.append(checks);
    }
    const prepare = button(experiment, "Проверить перед запуском", () => perform(async () => {
      if (!trafficRate.reportValidity() || (trafficRate.valueAsNumber && !trafficSize.reportValidity()) || !validLimits()) return;
      resetPreparation();
      status.textContent = "Проверяем настройки испытания…";
      preparation = await call(`${url}/${id}/prepare`, experimentPayload(), AbortSignal.timeout(15000));
      if (!screen.isConnected) return;
      showPreparation(preparation);
      status.textContent = preparation.ready ? "Проверка пройдена. Можно запускать." : "Исправьте отмеченные ошибки и повторите проверку.";
      renderRun();
    }), true);
    experiment.append(preparationReport);
    for (const input of [trafficSource, trafficTarget, trafficRate, trafficPcp, trafficSize, maxLateness, maxSkew]) {
      input.addEventListener("input", () => {
        if (testing) { status.textContent = ""; resetPreparation(); }
      });
    }
    for (const input of [maxLateness, maxSkew]) input.addEventListener("input", refreshLinks);
    const allowDiscard = () => !dirty || window.confirm("Отбросить несохранённые изменения сценария?");
    workspace.canLeave = allowDiscard;
    workspace.cleanup = () => clearTimeout(polling);
    name.oninput = () => { dirty = true; renderRun(); };
    code.oninput = () => { dirty = true; updatePhasePreview(); renderRun(); };
    function selectedPublication() { return streams[Number(target.value)]; }
    target.onchange = () => {
      fields.textContent = selectedPublication()?.dataset.map(field => field.name).join(", ") || "";
    };
    const insert = button(catalog, "Вставить пример", () => {
      const publication = selectedPublication();
      if (!publication) return;
      const fields = publication.dataset.map(field => `${field.name}=${JSON.stringify(field.initial)}`);
      const example = `at(0, ${JSON.stringify(publication.publisher)}, ${JSON.stringify(publication.stream_id)}, [${fields.join(", ")}])`;
      const prefix = code.value && !code.value.endsWith("\n") ? "\n" : "";
      code.value += prefix + example + "\n";
      updatePhasePreview();
      dirty = true;
      renderRun();
      code.focus();
      code.setSelectionRange(code.value.length, code.value.length);
    });
    function selectList() {
      scenarioPicker.replaceChildren(new Option(testing ? "Выберите сценарий" : "Новый сценарий", ""),
        ...scenarios.map(item => new Option(item.name, item.id)));
      scenarioPicker.value = id;
    }
    function load(item) {
      id = item?.id || "";
      revision = item?.revision || 0;
      refreshLinks();
      name.value = item?.scenario.name || "";
      code.value = item ? item.script : window.GooseLive.phaseScript(windowDefaults);
      updatePhasePreview();
      imported = item?.source ? {source: item.source, name: name.value, script: code.value} : null;
      dirty = false;
      selectList();
      resetPreparation();
      renderRun();
    }
    async function perform(action) {
      form.disabled = true;
      try { await action(); } catch (error) { status.textContent = error.message; }
      finally { form.disabled = false; }
    }
    scenarioPicker.onchange = () => {
      const selected = scenarioPicker.value;
      if (!allowDiscard()) { scenarioPicker.value = id; return; }
      perform(async () => {
        try {
          load(selected ? await call(url + "/" + selected, undefined, AbortSignal.timeout(8000)) : null);
          status.textContent = "";
        } catch (error) { scenarioPicker.value = id; throw error; }
      });
    };
    const payload = () => imported?.name === name.value && imported.script === code.value
      ? {revision, name: name.value, source: imported.source}
      : {revision, name: name.value, script: code.value};
    const check = data => call(url + "/check", data, AbortSignal.timeout(8000));
    button(commands, "Импорт файла", () => { if (allowDiscard()) file.click(); });
    file.onchange = () => perform(async () => {
      const selected = file.files[0];
      file.value = "";
      if (!selected) return;
      if (selected.size > 260000) throw new Error("Файл сценария слишком большой.");
      const content = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(await selected.arrayBuffer());
      const format = selected.name.toLowerCase().endsWith(".goose") ? "goose" : "json";
      load(await check({name: selected.name.slice(0, -(format.length + 1)), source: {format, content}, revision: 0}));
      dirty = true;
      renderRun();
      status.textContent = "Файл загружен. Сохраните его в проекте.";
    });
    button(commands, "Проверить", () => perform(async () => {
      const {scenario} = await check(payload());
      phasePreview.replaceChildren(window.GooseLive.phaseSummary(window.GooseLive.eventTiming(windowDefaults,scenario)));
      status.textContent = `Проверено действий: ${scenario.actions.length}.`;
    }));
    for (const [label, extension] of [["Скачать скрипт", "goose"], ["Скачать JSON", "json"]]) {
      button(commands, label, () => perform(async () => {
        const {scenario, script} = await check(payload());
        const content = extension === "goose" ? script : JSON.stringify(scenario, null, 2) + "\n";
        const link = element("a");
        link.href = URL.createObjectURL(new Blob([content], {type: "text/plain;charset=utf-8"}));
        link.download = id ? `scenario-${id.slice(0, 8)}.${extension}` : `scenario.${extension}`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        status.textContent = "Файл подготовлен для запуска на GNS3 VM.";
      }));
    }
    button(commands, "Сохранить", () => perform(async () => {
      const saved = await call(id ? url + "/" + id : url, payload(), AbortSignal.timeout(8000));
      scenarios = scenarios.filter(item => item.id !== saved.id);
      scenarios.push({id: saved.id, name: saved.scenario.name});
      scenarios.sort((a, b) => a.name.localeCompare(b.name, "ru"));
      load(saved);
      status.textContent = "Сценарий сохранён в проекте.";
    }), true);
    const activeRun = () => runActive(run);
    const play = button(runBar, "Проиграть", () => perform(async () => {
      if (!trafficRate.reportValidity() || (trafficRate.valueAsNumber && !trafficSize.reportValidity()) || !validLimits()) return;
      const lock = await call(endpoint + "/panel/" + project + "/console-lock",undefined,AbortSignal.timeout(4000));
      const accepted = await new Promise(resolve => window.GooseUI.ConfirmDialog({
        title:"Запустить сценарий?",message:"Узлы этого проекта перезапустятся и остановятся после завершения прогона.",
        lock,onConfirm:()=>resolve(true),onCancel:()=>resolve(false),
      }));
      if (!accepted || !screen.isConnected) return;
      const payload = experimentPayload();
      if (testing) payload.preparation_revision = preparation.revision;
      try {
        run = await call(`${url}/${id}/play`, payload, AbortSignal.timeout(20000));
      } catch (error) {
        if (testing) resetPreparation();
        throw error;
      }
      stopRequested = false;
      renderRun();
    }), true);
    const stop = button(runBar, "Остановить прогон", () => perform(async () => {
      if (!activeRun()) return;
      await call(`${runsUrl}/${run.id}/stop`, {}, AbortSignal.timeout(8000));
      stopRequested = true;
      renderRun();
    }));
    const toMap = button(runBar, "Смотреть схему", () => requestWorkspacePage(workspaceUrl("topology")));
    const archive = element("a", "gp-secondary", "Скачать архив прогона");
    runBar.append(archive);
    const resultButton = button(runBar, "Открыть отчёт", () => {
      requestWorkspacePage(workspaceUrl("analysis", {labRun: run.id}));
    });
    const toTests = button(commands, "Перейти к испытанию", () => {
      if (validLimits()) requestWorkspacePage(new URL(test.href));
    });
    toTests.hidden = testing;
    function renderRun() {
      const active = activeRun();
      prepare.disabled = !id || Boolean(active);
      play.disabled = !id || dirty || Boolean(active) || (testing && !preparation?.ready);
      play.title = !id ? "Выберите сохранённый сценарий" : dirty ? "Сначала сохраните сценарий" :
        testing && !preparation?.ready ? "Сначала проверьте параметры испытания" : "";
      stop.hidden = !active || run.mode === "manual" || ["recording", "stopping", "analyzing"].includes(run?.status);
      stop.disabled = Boolean(stopRequested);
      toMap.hidden = !active;
      archive.hidden = !run?.archive;
      resultButton.hidden = !run?.archive;
      toTests.disabled = !id || dirty;
      if (run?.archive) archive.href = `${runsUrl}/${run.id}/archive`;
      const verdict = {passed: "Обязательные проверки пройдены", failed: "Нарушены обязательные пределы",
        unverified: "Обязательные проверки не подтверждены"};
      runStatus.textContent = run
        ? [run.scenario, active && stopRequested ? "Запрошена остановка" : runPhase(run),
          !active && trafficPhasesSummary(run), verdict[run.mandatory_checks?.status], run.error].filter(Boolean).join(" · ")
        : "";
    }
    async function watchRun() {
      try {
        if (document.visibilityState !== "visible") return;
        const state = await call(runsUrl, undefined, AbortSignal.timeout(5000));
        if (run?.id !== state.run?.id) stopRequested = false;
        run = state.run;
        renderRun();
      } catch {
        if (activeRun()) runStatus.textContent = "Ожидаем состояние прогона…";
      } finally {
        if (screen.isConnected) polling = setTimeout(watchRun, activeRun() ? 2000 : 30000);
      }
    }
    if (testing) {
      name.parentElement.hidden = true;
      trafficPanel.open = true;
      play.textContent = "Запустить испытание";
      form.replaceChildren(top, trafficPanel, experiment, status, runBar, runStatus);
    } else {
      form.prepend(top);
      form.append(syntax, phasePreview, advanced, catalog, fields, commands, status, file);
    }
    screen.append(title, tabs, form);
    host.append(screen);
    await perform(async () => {
      const result = await call(url, undefined, AbortSignal.timeout(8000));
      ({streams, scenarios} = result);
      windowDefaults = result.window_defaults;
      const deadlines = window.GooseLive.runDeadlines(result.deadline_defaults, new URL(location.href).searchParams);
      maxLateness.value = deadlines.max_late_us;
      maxSkew.value = deadlines.max_skew_us;
      const deviceNames = [...new Set([...streams.map(stream => stream.publisher),
        ...configuredNodes.filter(node => node.kind === "device").map(node => node.name)])].sort();
      for (const picker of [trafficSource, trafficTarget])
        picker.append(new Option("Выберите устройство", ""), ...deviceNames.map(name => new Option(name, name)));
      target.replaceChildren(...streams.map((stream, index) =>
        new Option(`${stream.publisher} / ${stream.stream_id}`, String(index))));
      target.disabled = insert.disabled = !streams.length;
      target.onchange();
      load(scenarios.some(item => item.id === initialScenario)
        ? await call(url + "/" + initialScenario, undefined, AbortSignal.timeout(8000)) : null);
      status.textContent = streams.length ? "" : "В проекте пока нет публикаций GOOSE.";
    });
    if (testing && screen.isConnected) watchRun();
  }

  function openRunReview(project, host, run, params) {
    const url = `${endpoint}/panel/${project}/scenario-runs/${run}`;
    const screen = element("section", "gp-run-review");
    const header = element("header", "gp-analysis-head");
    const title = element("h1", "gp-page-title", `Разбор прогона · ${run.slice(0, 8)}`);
    title.id = "gp-run-review-title";
    screen.setAttribute("aria-labelledby", title.id);
    const back = element("a", "gp-secondary", "К истории опытов");
    back.href = workspaceUrl("analysis", {labRun: run});
    back.onclick = event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      requestWorkspacePage(new URL(back.href));
    };
    const actions = element("div", "gp-actions");
    const archive = element("a", "gp-secondary", "Скачать ZIP");
    archive.href = url + "/archive";
    const jsonFile=element("a","gp-secondary","run.json");
    jsonFile.href=url+"/run.json";jsonFile.hidden=true;
    const compare = element("button", "gp-secondary", "Сравнить прогоны");
    compare.onclick = () => requestWorkspacePage(workspaceUrl("analysis", {labCompare: "1", labLeft: run}));
    actions.append(back, archive, jsonFile, compare);
    header.append(title, actions);
    const status = element("p", "gp-muted gp-review-status");
    status.setAttribute("role", "status");
    const body = element("div", "goose-review");
    const routes = new Set(["/", "/network", "/devices", "/flows", "/frames", "/timing", "/changes"]);
    const tab = route => route === "/" ? "overview" : route.slice(1);
    const current = params.get("labTab");
    let page = routes.has("/" + current) ? "/" + current : "/";
    let pending;
    async function navigate(route, query = new URLSearchParams(), focus) {
      if (!routes.has(route)) return;
      pending?.abort();
      const request = new AbortController();
      pending = request;
      status.textContent = "Расчёт по архиву…";
      body.setAttribute("aria-busy", "true");
      try {
        const data = await call(`${url}/review/${tab(route)}?${query}`, undefined,
          AbortSignal.any([request.signal, AbortSignal.timeout(120000)]));
        if (request.signal.aborted) return;
        const view = document.createElement("template");
        view.innerHTML = data.html;
        for (const anchor of view.content.querySelectorAll("a[href]")) {
          const dest = new URL(anchor.getAttribute("href"), location.origin);
          if (!routes.has(dest.pathname)) continue;
          anchor.dataset.reviewRoute = dest.pathname;
          anchor.dataset.reviewQuery = dest.search;
          anchor.href = workspaceUrl("analysis", {...Object.fromEntries(dest.searchParams), labRun: run, labTab: tab(dest.pathname)});
        }
        body.replaceChildren(view.content);
        page = route;
        if (focus) {
          const address = workspaceUrl("analysis", {...Object.fromEntries(query), labRun: run, labTab: tab(route)});
          if (address.href !== location.href) history.pushState(history.state, "", address);
          workspace.href = location.href;
        }
        status.textContent = "";
        if (focus) body.querySelector(focus)?.focus();
      } catch (error) {
        if (!request.signal.aborted) status.textContent = error.message;
      } finally {
        if (pending === request) body.removeAttribute("aria-busy");
      }
    }
    body.addEventListener("click", event => {
      const anchor = event.target.closest("a[data-review-route]");
      if (!anchor || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      navigate(anchor.dataset.reviewRoute, new URLSearchParams(anchor.dataset.reviewQuery), 'nav [aria-current="page"]');
    });
    body.addEventListener("submit", event => {
      event.preventDefault();
      navigate(page, new URLSearchParams(new FormData(event.target)), "form button");
    });
    workspace.cleanup = () => pending?.abort();
    screen.append(header, status, body);
    host.append(screen);
    call(endpoint+"/panel/"+project+"/history",undefined,AbortSignal.timeout(8000)).then(history=>{
      if(screen.isConnected)jsonFile.hidden=!(history.scenario_runs || []).some(r=>r.id===run && r.archive && r.artifact_schema_version==="1.1.0");
    }).catch(()=>{});
    const query = new URLSearchParams([...params].filter(([key]) => ["t1", "t2", "flow", "device", "page", "frame"].includes(key)));
    navigate(page, query);
  }

  async function openRunComparison(project, host, params) {
    const base = `${endpoint}/panel/${project}`;
    const screen = element("section", "gp-history");
    const heading = element("h1", "gp-page-title", "Сравнение прогонов");
    const form = element("form", "gp-history-filters gp-compare-filters");
    const controls = [["Базовый прогон", "select"], ["Второй прогон", "select"], ["t1, мс", "input"], ["t2, мс", "input"]];
    const [left, right, t1, t2] = controls.map(([name, tag]) => {
      const label = element("label", "gp-field");
      const control = element(tag);
      label.append(element("span", "", name), control);
      form.append(label);
      return control;
    });
    t1.inputMode = t2.inputMode = "decimal";
    t1.value = params.get("t1") || "0";
    t2.value = params.get("t2") || "";
    t2.placeholder = "Конец общего окна";
    const actions = element("div", "gp-actions");
    const submit = element("button", "gp-primary", "Сравнить");
    const back = element("button", "gp-secondary", "К истории опытов");
    back.type = "button";
    back.onclick = () => requestWorkspacePage(workspaceUrl("analysis", {labRun: left.value || "history"}));
    actions.append(submit, back);
    form.append(actions);
    const status = element("p", "gp-muted", "Загрузка архивов…");
    status.setAttribute("role", "status");
    const results = element("div", "goose-review");
    const body = element("div", "gp-body");
    body.append(form, status, results);
    screen.append(heading, body);
    host.append(screen);
    const controller = new AbortController();
    workspace.cleanup = () => controller.abort();
    submit.disabled = true;

    const number = value => value == null ? "—" : formatTraffic(value);
    const kind = mode => mode === "manual" ? "Ручная запись" : "Сценарий";
    const quality = {available: "Данные пригодны", partial: "Часть потоков недостоверна", unavailable: "Метрики недостоверны"};
    const configText = run => {
      const configs = run.qos_ports ?? (run.qos?.port ? {[run.qos.port]: run.qos} : {});
      return Object.values(configs).map(egressLabel)
        .join(" · ") || (run.qos ? "Выходной лимит выключен" : "Нет снимка QoS");
    };

    function table(headers, rows) {
      const wrap = element("div", "table-scroll");
      const table = element("table");
      for (const label of headers) {
        const cell = element("th", "", label);
        cell.scope = "col";
        (table.tHead?.rows[0] || table.createTHead().insertRow()).append(cell);
      }
      const content = table.createTBody();
      for (const values of rows) {
        const row = content.insertRow();
        for (const value of values) {
          const cell = row.insertCell();
          if (value instanceof Node) cell.append(value);
          else cell.textContent = value;
        }
      }
      wrap.append(table);
      return wrap;
    }

    function render(data) {
      const [one, two] = data.runs;
      const measured = pair => pair?.tap_delivery?.quality_ok && pair.tap_delivery.eligible > 0;
      const actual = pair => {
        if (!measured(pair)) return "—";
        const net = pair.tap_delivery;
        return `${net.observed} / ${net.eligible} · ${archivedShare(net, "delivery_ratio")} / ${archivedShare(net, "delivery_observed_ratio")} · ${number(net.delay?.p95_us)} / ${number(net.jitter_abs?.p95_us)}`;
      };
      const info = table(["Параметр", "Базовый прогон", "Второй прогон"], [
        ["Тип и название", ...data.runs.map(run => `${kind(run.mode)} · ${run.name} · ${run.id.slice(0, 8)}`)],
        ["Качество расчёта", ...data.runs.map(run => quality[run.status] || "—")],
        ["Примечание к прогону", ...data.runs.map(run => run.reason || "—")],
        ["Выходной QoS", ...data.runs.map(configText)],
        ["Фон, кбит/с", ...data.runs.map(run => run.traffic
          ? `${run.traffic.source} → ${run.traffic.target} · ${number(run.offered_kbps)} из ${run.traffic.rate_kbps}` : "Выключен")],
      ]);
      const rows = data.rows.map(row => {
        const links = element("div");
        for (const [label, run, pair] of [["Базовый", one, row.baseline], ["Второй", two, row.candidate]]) {
          if (!pair?.id) continue;
          const anchor = element("a", "", label);
          anchor.href = workspaceUrl("analysis", {labRun: run.id, labTab: "frames", flow: pair.id, ...data.interval});
          if (links.childNodes.length) links.append(" · ");
          links.append(anchor);
        }
        const issues = [row.reason, row.baseline?.reason, row.candidate?.reason,
          ...[row.baseline, row.candidate].flatMap(pair => (pair?.tap_delivery?.quality_reasons || []).map(key => ({
            capture_counters: "Потери захвата или ошибки декодирования", receiver_without_source: "Кадр без пары",
            receiver_ambiguous: "Неоднозначное сопоставление", negative_timestamp_matches: "Нарушен порядок времени",
          })[key] || key))].filter(Boolean);
        return [`${row.publisher} → ${row.subscriber} · ${row.stream}${row.epoch ? ` · версия ${row.epoch}` : ""}`,
          actual(row.baseline), actual(row.candidate), number(row.delta_delivery_pp), number(row.delta_p95_us),
          number(row.delta_jitter_p95_us), [...new Set(issues)].join(" · ") || "Пригодно", links];
      });
      const differences = [data.changed_nodes.length ? `Конфигурации устройств различаются: ${data.changed_nodes.join(", ")}.` : "Конфигурации устройств по снимкам совпадают.",
        JSON.stringify(one.ovs) === JSON.stringify(two.ovs) ? "" : "Настройки OVS отличаются.",
        JSON.stringify(one.qos) === JSON.stringify(two.qos) ? "" : "Настройки QoS отличаются."].filter(Boolean).join(" ");
      results.replaceChildren(info, element("p", "gp-muted", differences), element("h2", "", "Метрики по потокам"),
        element("p", "gp-muted", "Обе доли рассчитаны от пригодных кадров издателя. Приём до конца наблюдения учитывает и поздние кадры. Разность считается как второй минус базовый."),
        rows.length ? table(["Поток и пара", "Базовый · в срок / пригодных · в срок / всего принято, % · p95 / джиттер, мкс",
          "Второй · в срок / пригодных · в срок / всего принято, % · p95 / джиттер, мкс", "Δ приёма в срок, п. п.", "Δ p95, мкс",
          "Δ джиттер, мкс", "Качество", "Кадры"], rows) : element("p", "gp-muted", "Нет пар с проверяемыми измерениями."));
    }

    form.onsubmit = async event => {
      event.preventDefault();
      if (!left.value || !right.value || left.value === right.value) {
        status.textContent = "Выберите два разных архива.";
        return;
      }
      submit.disabled = true;
      status.textContent = "Сверка архивов и расчёт метрик…";
      results.replaceChildren();
      const query = new URLSearchParams({with: right.value, t1: t1.value.trim(), t2: t2.value.trim()});
      try {
        const data = await call(`${base}/scenario-runs/${left.value}/compare?${query}`, undefined,
          AbortSignal.any([controller.signal, AbortSignal.timeout(180000)]));
        if (!screen.isConnected) return;
        render(data);
        status.textContent = "";
        t1.value = data.interval.t1;
        t2.value = data.interval.t2;
        history.replaceState(history.state, "", workspaceUrl("analysis", {labCompare: "1", labLeft: left.value,
          labRight: right.value, ...data.interval}));
        workspace.href = location.href;
      } catch (error) {
        if (!controller.signal.aborted) status.textContent = error.message;
      } finally {
        submit.disabled = false;
      }
    };
    try {
      const {scenario_runs: history = []} = await call(`${base}/history`, undefined, controller.signal);
      if (!screen.isConnected) return;
      const archives = history.filter(run => run.archive);
      for (const select of [left, right]) select.append(new Option("Выберите архив", ""), ...archives.map(run =>
        new Option(`${kind(run.mode)} · ${run.scenario} · ${run.id.slice(0, 8)}`, run.id)));
      left.value = archives.some(run => run.id === params.get("labLeft")) ? params.get("labLeft") : "";
      right.value = archives.some(run => run.id === params.get("labRight")) ? params.get("labRight") : "";
      submit.disabled = archives.length < 2;
      status.textContent = archives.length < 2 ? "Для сравнения нужны два сохранённых архива." : "";
      if (left.value && right.value) form.requestSubmit();
    } catch (error) {
      if (!controller.signal.aborted) status.textContent = error.message;
    }
  }

  async function openHistory(project, host, initialRun, showLatest = false) {
    const base = `${endpoint}/panel/${project}/history`;
    const scenarioBase = `${endpoint}/panel/${project}/scenario-runs`;
    const scenarioGroup = ":scenario";
    const runLabels = {completed: "Завершён", failed: "Ошибка", cancelled: "Отменён"};
    const screen = element("section", "gp-history");
    const heading = element("h1", "gp-page-title", "Анализ · история опытов");
    heading.id = "gp-history-title";
    screen.setAttribute("aria-labelledby", heading.id);
    const body = element("div", "gp-body");
    const status = element("p", "gp-muted", "Загрузка…");
    status.setAttribute("role", "status");
    const filters = element("div", "gp-history-filters");
    const select = (parent, title) => {
      const label = element("label", "gp-field");
      const control = element("select");
      label.append(element("span", "", title), control);
      parent.append(label);
      return control;
    };
    const experiment = select(filters, "Опыт");
    const run = select(filters, "Прогон");
    filters.hidden = true;
    const detail = element("div");
    body.append(status, filters, detail);
    screen.append(heading, body);
    host.append(screen);

    function renderScenario(data, url) {
      const {run, timing, capture, devices} = data;
      const heading = element("h3", "", run.scenario);
      const displayDate = value => new Date(value / 1e6).toLocaleString("ru-RU");
      const metadata = element("p", "gp-muted",
        `${runLabels[run.status]} · ${displayDate(run.updated_ns)} по часам ВМ · ID ${run.id}`);
      detail.replaceChildren(heading, metadata);
      if (run.execution_status) {
        detail.append(element("p", "", `Исполнение прогона · ${runLabels[run.execution_status] ?? run.execution_status}`));
      }
      const phases = trafficPhasesSummary(run);
      if (phases) detail.append(element("p", "gp-muted", phases));
      if (run.error) detail.append(element("p", "gp-result", run.error));
      if (data.archive_error) detail.append(element("p", "gp-result", data.archive_error));
      if (run.archive && !data.archive_error) {
        const archive = element("a", "gp-secondary", "Скачать архив прогона");
        archive.href = url + "/archive";
        const actions = element("div", "gp-actions gp-history-files");
        if (capture?.finished) {
          const review = element("button", "gp-primary", "Разбор прогона");
          review.onclick = () => requestWorkspacePage(workspaceUrl("analysis", {labRun: run.id, labTab: "overview"}));
          actions.append(review);
        }
        actions.append(archive);
        if(run.artifact_schema_version==="1.1.0"){
          const json=element("a","gp-secondary","run.json");json.href=url+"/run.json";actions.append(json);
        }
        detail.append(actions);
        if (data.files?.length) {
          const files = element("details", "gp-history-files");
          const entries = element("ul");
          for (const {file} of data.files) {
            const name = file.endsWith(".log") && devices?.[file.slice(0, -4)]?.name;
            entries.append(element("li", "", name ? `${name} · ${file}` : file));
          }
          files.append(element("summary", "", "Файлы прогона"), entries);
          detail.append(files);
        }
      }
      function table(title, labels, body) {
        const view = element("div", "gp-scenario-report-table");
        const table = element("table", "gp-traffic-table");
        const caption = element("caption", "", title);
        table.append(caption);
        const head = table.createTHead().insertRow();
        for (const text of labels) {
          const header = element("th", "", text);
          header.scope = "col";
          head.append(header);
        }
        const rows = table.createTBody();
        for (const values of body) {
          const row = rows.insertRow();
          for (const value of values) row.insertCell().append(value instanceof Node ? value : String(value ?? "—"));
        }
        view.append(table);
        detail.append(view);
      }
      const usBounds = bounds => bounds?.map(value => formatTraffic(value / 1000)).join("–") ?? "—";
      const stepLabels = {applied: "Применено", no_change: "Значения совпали",
        missing: "Нет подтверждения", revision_conflict: "Конфликт ревизии",
        cannot_replace_dataset: "Ошибка применения"};
      if (data.mandatory_checks) {
        const checks = data.mandatory_checks;
        const result = {passed: "В срок", failed: "Нарушено", unverified: "Не подтверждено", not_applicable: "Неприменимо"};
        table("Обязательные проверки", ["Проверка", "Результат"], [
          ["Расписание ≤ 1 мс", result[checks.schedule.status]],
          ["Между TAP ≤ 100 мс", result[checks.tap.status]],
          ["Новое состояние ≤ 3 мс", result[checks.tt6.status]],
        ]);
      }
      if (run.deadlines) {
        const verdicts = {verified: "Сроки подтверждены", violated: "Пределы времени превышены", unverified: "Сроки не подтверждены"};
        const observed = run.deadline_result;
        detail.append(element("h3", "", "Допуски профиля сценария"),
          element("p", "", `${verdicts[run.deadline_result?.status] || verdicts.unverified} · опоздание ≤ ${run.deadlines.max_late_us} мкс · разброс ≤ ${run.deadlines.max_skew_us} мкс`));
        if (Number.isFinite(observed?.worst_lateness_ns)) {
          const lateness = formatTraffic(observed.worst_lateness_ns / 1000);
          const skew = Number.isFinite(observed.worst_skew_ns) ? formatTraffic(observed.worst_skew_ns / 1000) : "—";
          detail.append(element("p", "", `Измерено · опоздание до ${lateness} мкс · разброс группы ${skew} мкс`));
        }
        if (run.deadline_result?.violations?.length) {
          const at = new Map(timing?.groups?.map(group => [group.host_deadline_ns, group.at_ms]));
          table("Нарушения сроков", ["Срок, мс", "Проверка", "Устройство и поток", "Измерено, мкс", "Предел, мкс"],
            run.deadline_result.violations.map(row => [formatTraffic(at.get(row.deadline_ns)),
              row.kind === "skew" ? "Разброс группы" : "Опоздание", [devices?.[row.node]?.name ?? row.node, row.stream].filter(Boolean).join(" · ") || "—",
              formatTraffic(row.measured_ns / 1000), row.limit_us]));
        }
      }
      if (timing?.groups?.length) {
        const rows = timing.groups.map(group => [formatTraffic(group.at_ms), group.steps.length,
          group.applied_count, group.complete ? "Да" : "Нет", usBounds(group.apply_span_ns)]);
        table("Группы расписания", ["Срок, мс", "Шагов", "Изменений", "Подтверждена", "Разброс, мкс"], rows);
        table("Действия устройств", ["Срок, мс", "Устройство", "Публикация", "Результат", "Опоздание, мкс"],
          timing.groups.flatMap(group => group.steps.map(step => [formatTraffic(group.at_ms),
            devices?.[step.node]?.name ?? step.node, step.stream, stepLabels[step.status] ?? step.status,
            usBounds(step.apply_lateness_ns)])));
      } else if (run.mode !== "manual") {
        detail.append(element("p", "gp-muted", "Отчёт о выполнении расписания отсутствует."));
      }
      if (capture) {
        if (capture.finished && capture.taps.length) {
          table("Счётчики захвата", ["TAP", "Записано кадров", "Потери захвата"],
            capture.taps.map((tap, index) => [tap, capture.captured[index] ?? "—", capture.dropped[index] ?? "—"]));
        } else {
          detail.append(element("p", "gp-muted", "Захват не завершён. Полные счётчики недоступны."));
        }
        if (capture.clock_anomaly || capture.diagnostics) {
          detail.append(element("p", "gp-result", "В журнале захвата есть ошибки или разрывы временной шкалы."));
        }
      } else {
        detail.append(element("p", "gp-muted", "Данные захвата отсутствуют."));
      }
      if (data.vm_resources) {
        const vm = data.vm_resources;
        const pressure = vm.pressure_pct;
        table("Ресурсы Linux ВМ", ["Показатель", "Значение за прогон"], [
          ["Ядро Linux", vm.kernel], ["vCPU", vm.vcpus],
          ["Минимум доступной памяти, МиБ", formatTraffic(vm.min_available_mib)],
          ["Занятость CPU, %", formatTraffic(vm.cpu_busy_pct)],
          ["Ожидание CPU (PSI), %", formatTraffic(pressure.cpu)],
          ["Ожидание памяти (PSI), %", formatTraffic(pressure.memory)],
          ["Ожидание I/O (PSI), %", formatTraffic(pressure.io)],
          ["Максимум задач на CPU или в очереди", vm.max_runnable],
          ["Максимальный интервал замеров, с", formatTraffic(vm.max_sample_gap_s)],
        ]);
      }
      const qos = data.qos_before;
      const qosPorts = qos?.port_configs ?? (qos?.config?.port ? {[qos.config.port]: qos.config} : {});
      for (const profile of Object.values(qosPorts)) {
        const ets = profile.backend === "tc-ets";
        detail.append(element("p", "gp-muted", egressLabel(profile)));
        const status = qos.port_status?.[profile.port];
        if (ets && status) detail.append(etsReadback(status));
        const beforeQueues = qos.port_status?.[profile.port]?.queues ?? qos.queues;
        const afterQueues = data.qos_after?.port_status?.[profile.port]?.queues ?? data.qos_after?.queues;
        if (data.qos_after?.revision === qos.revision && beforeQueues && afterQueues) {
          const delta = (old, current) => old != null && current != null && current >= old ? current - old : "—";
          table(`Прирост счётчиков · ${profile.port}`, ["Очередь", "Кадров", "Байт", ets ? "Сбросов tc" : "Ошибок"],
            afterQueues.map(row => {
              const before = beforeQueues.find(item => item.id === row.id);
              const verified = status?.verified && data.qos_after?.port_status?.[profile.port]?.verified;
              return [queueLabel(row, profile, verified ? status : null), delta(before?.packets, row.packets), delta(before?.bytes, row.bytes),
                ets ? delta(before?.drops, row.drops) : delta(before?.errors, row.errors)];
            }));
        }
      }
      if (data.traffic) {
        const load = data.traffic;
        const stats = data.traffic_result;
        const measured = stats?.elapsed_s > 0 ? formatTraffic(stats.bytes * 8 / stats.elapsed_s / 1000) : "—";
        detail.append(element("p", "gp-muted",
          `Фон: ${load.source} → ${load.target} · задано ${load.rate_kbps} кбит/с · отправлено ${measured} кбит/с`));
      }
      const delivery = data.delivery;
      detail.append(element("h4", "", "Задержка, джиттер и доставка"));
      if (data.delivery_error || delivery?.reason) {
        detail.append(element("p", "gp-result", data.delivery_error || delivery.reason));
      } else if (!delivery) {
        detail.append(element("p", "gp-muted", "Расчёт по PCAPNG для этого прогона отсутствует."));
      }
      if (delivery?.unmapped_devices?.length) detail.append(element("p", "gp-muted",
        "Нет устойчивой привязки к TAP: " + delivery.unmapped_devices.join(", ")));
      if (delivery?.epochs?.length) detail.append(element("p", "gp-muted",
        `Версий конфигурации: ${delivery.epochs.length}. Границы версий и интервалы переключения показаны в «Разборе прогона».`));
      if (delivery?.pairs?.length) {
        detail.append(element("p", "gp-muted",
          `Срок доставки между TAP — ${delivery.network_wait_ms} мс. ${delivery.format === "goose-scenario-delivery/v1"
            ? "Архивный расчёт учитывал в задержке только кадры в срок. Для пересчёта откройте «Разбор прогона»."
            : "Задержка включает все однозначно сопоставленные кадры, в том числе опоздавшие. Джиттер — модуль разности задержек соседних кадров."}`));
        const quality = {capture_counters: "Потери захвата или ошибки декодирования",
          receiver_without_source: "Есть кадры подписчика без пары на входе",
          receiver_ambiguous: "Неоднозначное сопоставление",
          negative_timestamp_matches: "Нарушен порядок меток времени"};
        detail.append(element("p", "gp-muted", "Обе доли рассчитаны от пригодных кадров издателя. Загрузка выхода учитывает весь исходящий трафик линии за интервал счётчиков TAP. Раскройте значение для просмотра скорости, лимита и границ измерения."));
        table("Метрики по потокам и парам", ["Поток", "Издатель → подписчик", "В срок / пригодных, кадров",
          "Приём в срок, %", "Приём до конца наблюдения, %", "Поздно, кадров", "Без RX к концу наблюдения", "Загрузка выхода OVS, %",
          "p50, мкс", "p95, мкс", "p99, мкс", "Джиттер p95, мкс", "Приём ПО", "Качество"], delivery.pairs.map(row => {
          const net = row.tap_delivery;
          const app = row.application;
          const measured = net?.quality_ok && net.eligible > 0;
          const outcome = (value, after) => {
            if (!measured) return "—";
            if (!Number.isFinite(after)) return value ?? "—";
            const result = element("div", "", String(value ?? "—"));
            result.append(element("div", "", `После t2 · ${after}`));
            return result;
          };
          const counts = outcome(measured ? `${net.observed}/${net.eligible}` : null, net?.receiver_on_time_after_t2);
          const delay = measured && net.delay?.samples ? [net.delay.p50_us, net.delay.p95_us, net.delay.p99_us]
            .map(formatTraffic) : ["—", "—", "—"];
          const jitter = measured && net.jitter_abs?.samples ?
            `${formatTraffic(net.jitter_abs.p95_us)} (n=${net.jitter_abs.samples})` : "—";
          const appResult = app?.status === "available"
            ? `${app.confirmed} подтверждено${app.ambiguous ? ` · ${app.ambiguous} неоднозначно` : ""}`
            : app?.reason || "—";
          const reason = row.reason || net?.quality_reasons?.map(key => quality[key] || key).join(". ")
            || (measured ? "Достаточно данных" : "Нет кадров с полным окном ожидания");
          return [row.epoch ? `${row.stream} · версия ${row.epoch}` : row.stream,
            `${row.publisher} → ${row.subscriber}`, counts, archivedShare(net, "delivery_ratio"), archivedShare(net, "delivery_observed_ratio"),
            outcome(net?.receiver_after_deadline, net?.receiver_late_after_t2), archivedUnseen(net),
            archivedEgress(row.egress ?? delivery.link_utilization?.[row.target_tap]), ...delay, jitter, appResult, reason];
        }));
      }
      if (delivery?.asdr?.publications?.length) {
        const outcome = metric => {
          if (!metric?.eligible) return {no_subscribers: "Нет подписчиков", not_applicable: "Не применимо",
            no_events: "Нет изменений", no_tx: "Нет пригодных TX"}[metric?.status] ?? "Не подтверждено";
          const ratio = metric.on_time_ratio == null ? "" : ` · ${formatTraffic(100 * metric.on_time_ratio)}%`;
          const notes = [`вне срока ${metric.failed ?? "—"}`];
          if (metric.unknown) notes.push(`не подтверждено ${metric.unknown}`);
          if (metric.status === "partial" || metric.status === "unverified") notes.push("неполная выборка");
          if (metric.on_time_ratio == null && metric.lower_ratio != null && metric.upper_ratio != null)
            notes.push(`в наблюдаемой выборке ${formatTraffic(100 * metric.lower_ratio)}–${formatTraffic(100 * metric.upper_ratio)}%`);
          return `${metric.on_time}/${metric.eligible}${ratio} · ${notes.join(" · ")}`;
        };
        table("Доставка всем подписчикам · ASDR", ["Издатель / поток", "DataSet", "Подписчики",
          "Кадры ≤ 100 мс", "Состояния ≤ 3 мс"], delivery.asdr.publications.map(row => [
          `${row.publisher} · ${row.stream}${row.epoch == null ? "" : ` · версия ${row.epoch}`}`,
          row.dataset_ref || "—", (row.expected_subscribers || []).join(", ") || "—",
          outcome(row.frame), outcome(row.state),
        ]));
      }
      if (data.script) {
        const script = element("details", "gp-history-files");
        script.append(element("summary", "", "Скрипт прогона"), element("pre", "gp-scenario-report-code", data.script));
        detail.append(script);
      }
    }

    function render(data, url) {
      const pairs = data.report.pairs.flatMap(pair => pair.streams.map(stream => ({
        stream, pair: `${stream.publisher} → ${pair.subscriber}`, tap: pair.tap,
        egress: stream.egress ?? pair.egress ?? data.report.link_utilization?.[pair.tap],
      })));
      const rowFilters = element("div", "gp-history-filters");
      const flow = select(rowFilters, "Поток");
      const relation = select(rowFilters, "Издатель → подписчик");
      for (const [control, values] of [[flow, pairs.map(row => row.stream.stream)],
                                      [relation, pairs.map(row => row.pair)]]) {
        control.append(new Option("Все", ""));
        for (const value of [...new Set(values)].sort()) control.append(new Option(value, value));
      }
      const table = element("table", "gp-traffic-table gp-delivery-table");
      const head = table.createTHead().insertRow();
      for (const label of ["Поток / пара", "Пригодных TX / RX в срок / ПО", "P95, мкс", "Джиттер, мкс",
        "Приём в срок, %", "Приём до конца наблюдения, %", "Без RX к концу наблюдения", "Загрузка выхода OVS, %"]) {
        const th = element("th", "", label);
        th.scope = "col";
        head.append(th);
      }
      const rows = table.createTBody();
      function refreshRows() {
        rows.replaceChildren();
        for (const {stream, pair, tap, egress} of pairs) {
          if ((flow.value && flow.value !== stream.stream) || (relation.value && relation.value !== pair)) continue;
          const net = stream.tap_delivery || {};
          const app = stream.application;
          const row = rows.insertRow();
          const title = element("th", "", stream.stream);
          title.scope = "row";
          title.append(element("small", "", `${pair} · ${tap}`));
          const appNote = applicationStatus({...app, transitions: stream.transitions});
          const networkNote = net.receiver_without_source ? `Выход без входной пары: ${net.receiver_without_source}` :
            net.quality_ok && net.receiver_after_deadline ? `Доставлено поздно: ${net.receiver_after_deadline}` : "";
          const note = [networkNote, appNote].filter(Boolean).join(" · ");
          if (note) title.append(element("small", "", note));
          row.append(title);
          row.insertCell().textContent = net.quality_ok ?
            [net.eligible, net.observed, app?.confirmed ?? "—"].join(" / ") : "— / — / —";
          for (const value of [net.delay?.p95_us, net.jitter_abs?.p95_us]) row.insertCell().textContent = net.quality_ok ? formatTraffic(value) : "—";
          for (const key of ["delivery_ratio", "delivery_observed_ratio"]) row.insertCell().textContent = archivedShare(net, key);
          row.insertCell().append(archivedUnseen(net));
          row.insertCell().append(archivedEgress(egress));
        }
        if (!rows.rows.length) {
          const cell = rows.insertRow().insertCell();
          cell.colSpan = head.cells.length;
          cell.textContent = "В отчёте нет строк с такими параметрами.";
        }
      }
      flow.onchange = relation.onchange = refreshRows;
      refreshRows();
      const files = element("details", "gp-history-files");
      files.append(element("summary", "", "Отчёт и исходные файлы"));
      const kinds = {report: "Отчёт", pcapng: "Захват", "subscriber-log": "Журнал",
        "subscriber-config": "Конфигурация подписчика", "publisher-config": "Конфигурация издателя",
        topology: "Топология", ovs: "Снимок OVS"};
      const entries = element("ul");
      for (const file of data.artifacts) {
        const row = element("li");
        const link = element("a", "", `${kinds[file.kind]} · ${file.name}`);
        link.href = `${url}/${file.slot}`;
        link.title = `SHA-256 ${file.digest}`;
        row.append(link);
        entries.append(row);
      }
      files.append(entries);
      const missing = [["topology", "топология"], ["ovs", "настройки OVS"]]
        .filter(([kind]) => !data.artifacts.some(file => file.kind === kind)).map(([, caption]) => caption);
      if (missing.length) files.append(element("p", "gp-muted", "Снимки отсутствуют в исходных данных: " + missing.join(", ")));
      const windows = data.report.pairs.map(pair => pair.window).filter(window => window.window_available);
      const bounds = windows.flatMap(window => [window.start_ns, window.end_ns]);
      const displayDate = (value) => new Date(value / 1e6).toLocaleString("ru-RU");
      const period = element("p", "gp-muted", bounds.length ?
        `${displayDate(Math.min(...bounds))} — ${displayDate(Math.max(...bounds))}` : "Границы измерения недоступны.");
      const wait = data.report.network_wait_ms;
      const scope = [Number.isFinite(wait) ? `Срок доставки между TAP · ${wait} мс.` : "",
        "Приём до конца наблюдения включает поздние кадры. Загрузка выхода относится ко всему исходящему трафику за интервал счётчиков TAP."].filter(Boolean).join(" ");
      const scroll = element("div", "gp-table-scroll");
      scroll.append(table);
      detail.replaceChildren(period, element("p", "gp-muted", scope), rowFilters, scroll, files);
    }

    let request = 0;
    async function loadRun() {
      const current = ++request;
      detail.replaceChildren();
      status.textContent = "Загрузка прогона…";
      const scenario = experiment.value === scenarioGroup;
      const url = scenario ? `${scenarioBase}/${encodeURIComponent(run.value)}`
        : `${base}/${encodeURIComponent(experiment.value)}/${encodeURIComponent(run.value)}`;
      try {
        const data = await call(url);
        if (request === current && screen.isConnected) {
          status.textContent = "";
          (scenario ? renderScenario : render)(data, url);
        }
      } catch (error) {
        if (request === current && screen.isConnected) status.textContent = error.message;
      }
    }
    try {
      const {runs, scenario_runs: browserRuns = []} = await call(base);
      if (!screen.isConnected) return;
      const latest = showLatest && browserRuns.find(item => item.status === "completed" && item.archive);
      if (latest) {
        history.replaceState(history.state, "", workspaceUrl("analysis", {labRun: latest.id, labTab: "overview"}));
        renderWorkspace();
        return;
      }
      if (!runs.length && !browserRuns.length) {
        status.textContent = "Завершённых прогонов пока нет.";
        return;
      }
      if (browserRuns.length) experiment.append(new Option("Прогоны стенда", scenarioGroup));
      if (browserRuns.filter(item => item.archive).length >= 2) {
        const compare = element("button", "gp-secondary", "Сравнить прогоны");
        compare.onclick = () => requestWorkspacePage(workspaceUrl("analysis", {labCompare: "1",
          labLeft: experiment.value === scenarioGroup ? run.value : ""}));
        filters.append(compare);
      }
      if (browserRuns.some(item => item.id === initialRun)) experiment.value = scenarioGroup;
      for (const id of new Set(runs.map(row => row.experiment))) experiment.append(new Option(id, id));
      experiment.onchange = () => {
        const options = experiment.value === scenarioGroup
          ? browserRuns.map(row => new Option(`${row.scenario} · ${runLabels[row.status]} · ${row.id.slice(0, 8)}`, row.id))
          : runs.filter(row => row.experiment === experiment.value)
            .map(row => new Option(`${row.label} · ${row.run}`, row.run));
        run.replaceChildren(...options);
        if (initialRun && options.some(option => option.value === initialRun)) run.value = initialRun;
        initialRun = undefined;
        loadRun();
      };
      run.onchange = loadRun;
      filters.hidden = false;
      experiment.onchange();
    } catch (error) {
      if (screen.isConnected) status.textContent = error.message;
    }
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
      addSwitchForm?.remove();
      addSwitchForm = undefined;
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
    setupAddSwitch(project, map);
    configButton = element("button", "gp-add-device gp-config-entry", "Конфигурация");
    configButton.type = "button";
    configButton.onclick = () => {
      const node = configuredNodes.find(item => item.id === inspector?.id) ||
        configuredNodes.find(item => item.id === activeCard?.id) || configuredNodes[0];
      if (node) inspectElement(project, "node", node.id, true);
    };
    document.body.append(configButton);
    graphButton = element("button", "gp-add-device gp-graph-entry", "+ График");
    graphButton.type = "button";
    graphButton.onclick = () => openGraphs(project);
    document.body.append(graphButton);
    trafficTableButton = element("button", "gp-add-device gp-table-entry", "+ Таблица метрик");
    trafficTableButton.type = "button";
    trafficTableButton.onclick = () => openTrafficTable();
    document.body.append(trafficTableButton);
    fitButton = element("button", "gp-add-device gp-fit-entry", "Вписать схему");
    fitButton.type = "button";
    fitButton.onclick = () => {
      try { fitButton.title = fitWorkspace(false); }
      catch (error) { fitButton.title = error.message; }
    };
    document.body.append(fitButton);
  }

  function setupAddSwitch(project, map) {
    const url = endpoint + "/panel/" + project + "/switches";
    addSwitchButton = element("button", "gp-add-device gp-switch-entry", "+ OVS");
    addSwitchButton.type = "button";
    addSwitchButton.setAttribute("aria-label", "Добавить коммутатор OVS");
    addSwitchButton.onclick = () => {
      if (addSwitchForm) {
        addSwitchForm.remove();
        addSwitchForm = undefined;
        return;
      }
      addDeviceForm?.remove();
      addDeviceForm = undefined;
      const form = element("form", "gp-create gp-create-switch gp-panel");
      form.setAttribute("aria-label", "Новый коммутатор OVS");
      const body = element("div", "gp-body gp-form-fields");
      const manual = "Настроить вручную";
      const saved = "Из сохранённой конфигурации";
      const name = field(body, "Имя коммутатора", "", () => {});
      name.placeholder = "Например, OVS‑2";
      name.required = true;
      name.maxLength = 48;
      const mode = field(body, "Как настроить", manual, update, [manual, saved]);
      const count = field(body, "Число портов", 4, () => {}, "number");
      count.min = count.step = 1;
      count.max = 99;
      count.required = true;
      const label = element("label", "gp-field");
      const template = choice([], "");
      label.append(element("span", "", "Сохранённая конфигурация"), template);
      const hint = element("p", "gp-muted");
      const message = element("p", "gp-result");
      message.setAttribute("role", "status");
      const submit = element("button", "gp-primary", "Создать коммутатор");
      submit.type = "submit";
      body.append(label, hint, submit, message);
      form.append(body);
      document.body.append(form);
      addSwitchForm = form;

      let templates;
      let templateError;
      let busy = false;
      function update() {
        const fromTemplate = mode.value === saved;
        count.parentElement.hidden = fromTemplate;
        count.disabled = fromTemplate || busy;
        label.hidden = !fromTemplate;
        template.disabled = busy || !templates?.length;
        mode.disabled = name.disabled = busy;
        submit.disabled = busy || (fromTemplate && !template.value);
        hint.textContent = fromTemplate ? templateError ?? (templates === undefined ? "Читаем сохранённые конфигурации…"
          : templates.length ? "Новый коммутатор получит свои порты с этими настройками."
            : "В инспекторе существующего OVS выберите «Сохранить как шаблон».")
          : "После создания откроется инспектор с настройками портов.";
      }
      template.onchange = update;
      update();
      name.focus();
      call(url, undefined, AbortSignal.timeout(8000)).then(result => {
        if (!form.isConnected) return;
        templates = result.templates;
        template.replaceChildren(...templates.map(item => {
          const option = element("option", "", `${item.name} · портов ${item.count}`);
          option.value = item.id;
          return option;
        }));
        update();
      }).catch(error => {
        if (!form.isConnected) return;
        templateError = "Не удалось прочитать сохранённые конфигурации. " + error.message;
        update();
      });
      form.onsubmit = async event => {
        event.preventDefault();
        if (busy || submit.disabled) return;
        const matrix = map.querySelector("g.canvas")?.getScreenCTM();
        if (!matrix) return;
        const offset = Math.max(0, configuredNodes.filter(node => node.kind === "ovs").length - 1) % 4;
        const point = new DOMPoint(window.innerWidth * 0.46 + offset * 84,
          window.innerHeight * 0.55 + offset * 46).matrixTransform(matrix.inverse());
        const body = {name: name.value, x: Math.round(point.x), y: Math.round(point.y)};
        if (mode.value === saved) body.template = template.value;
        else body.count = count.valueAsNumber;
        busy = true;
        update();
        message.textContent = "Создаём коммутатор…";
        try {
          const result = await call(url, body, AbortSignal.timeout(60000));
          if (!form.isConnected) return;
          form.remove();
          addSwitchForm = undefined;
          inspectElement(project, "node", result.node_id, true);
        } catch (error) {
          message.textContent = error.message;
        } finally {
          busy = false;
          update();
        }
      };
    };
    document.body.append(addSwitchButton);
  }

  function list(parent, title, rows) {
    const section = element("section", "gp-section");
    if (title) section.append(element("h3", "", title));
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

  const datasetTypes = ["BOOLEAN", "INT32", "FLOAT32", "QUALITY", "UTC_TIME"];
  function datasetInput(type) {
    if (type === "BOOLEAN") return "checkbox";
    return type === "UTC_TIME" ? "text" : "number";
  }
  function formatHint(input, type) {
    if (type === "UTC_TIME") {
      input.pattern = "[0-9A-Fa-f]{16}";
      input.title = "8 октетов MMS UTC Time: 16 шестнадцатеричных цифр";
      input.maxLength = 16;
    } else if (type === "QUALITY") {
      input.min = 0;
      input.max = 8191;
      input.step = 1;
      input.title = "Маска 13 бит, 0–8191. Бит i соответствует позиции i в IEC Quality.";
    }
  }

  function numberList(value) {
    return value.trim() ? value.split(",").map(item => {
      const entry = item.trim();
      return /^\d+$/.test(entry) ? Number(entry) : entry;
    }) : [];
  }

  function matchingConfig(first, second) {
    if (first === second) return true;
    if (!first || !second || typeof first !== "object" || typeof second !== "object") return false;
    if (Array.isArray(first) !== Array.isArray(second)) return false;
    const keys = Object.keys(first);
    return keys.length === Object.keys(second).length &&
      keys.every(key => Object.hasOwn(second, key) && matchingConfig(first[key], second[key]));
  }

  function renderDraft(parent, model, config, change, catalogUrl, changeOvsPort, publicationBatchUrl, ui) {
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
      const inventory = new Map(Object.keys(config.ports).map(name => [name, {name, peers: []}]));
      for (const row of model.port_inventory || []) inventory.set(row.name, row);
      const toolbar = element("div", "gp-port-toolbar");
      const filter = field(toolbar, "Найти порт", "", () => filterRows(), "search");
      filter.placeholder = "Имя, TAP или устройство";
      const addPort = element("button", "gp-secondary", "+ Порт");
      addPort.type = "button";
      const newPort = element("div", "gp-inline-form");
      newPort.hidden = true;
      addPort.setAttribute("aria-expanded", "false");
      addPort.onclick = () => {
        newPort.hidden = !newPort.hidden;
        addPort.setAttribute("aria-expanded", String(!newPort.hidden));
        if (!newPort.hidden) portName.focus();
      };
      toolbar.append(addPort);
      const portName = field(newPort, "Имя нового TAP", "", () => {});
      portName.placeholder = "tap-monitor";
      portName.required = true;
      portName.maxLength = 15;
      portName.pattern = "tap-[a-z][a-z0-9_\-]{0,10}";
      const create = element("button", "gp-primary", "Создать порт");
      create.type = "button";
      create.onclick = () => {
        if (portName.reportValidity()) changeOvsPort(portName.value, "add");
      };
      newPort.append(create);

      const scrolling = element("div", "gp-port-list");
      const portsTable = element("table", "gp-property-table");
      portsTable.setAttribute("aria-label", "Порты OVS");
      const head = portsTable.createTHead().insertRow();
      for (const title of ["Порт", "Подключение", "VLAN", "QoS, Мбит/с"]) head.append(element("th", "", title));
      const body = portsTable.createTBody();
      const rows = new Map();
      const empty = element("p", "gp-muted", "Подходящих портов нет.");
      const selected = element("div", "gp-form-fields");
      for (const [name, port] of inventory) {
        const row = body.insertRow();
        const button = element("button", "gp-port-pick", port.label || name);
        button.type = "button";
        if (port.label && port.label !== name) button.append(element("small", "", name));
        button.onclick = () => { ui.choosePort(); renderPort(name); };
        row.insertCell().append(button);
        const peer = port.peers.map(item => item.name).join(", ") || (port.in_cloud ? "Свободен" : "Без привязки");
        row.insertCell().textContent = peer;
        const vlan = row.insertCell();
        const qos = row.insertCell();
        rows.set(name, {row, button, vlan, qos, search: `${name} ${port.label ?? ""} ${peer}`.toLocaleLowerCase()});
        renderPortVlan(name);
      }
      ui.showAppliedQos(configs => {
        for (const [name, {qos}] of rows) {
          qos.textContent = configs?.[name] ? String(configs[name].limit_kbps / 1000) : "—";
          if (configs?.[name]) qos.title = configs[name].limit_kbps * 1000 + " бит/с";
        }
      });
      function filterRows() {
        const query = filter.value.trim().toLocaleLowerCase();
        for (const {row, search} of rows.values()) row.hidden = !search.includes(query);
        empty.hidden = [...rows.values()].some(({row}) => !row.hidden);
        selected.hidden = rows.get(ui.currentPort())?.row.hidden === true;
      }
      function renderPortVlan(name) {
        const port = config.ports[name];
        rows.get(name).vlan.textContent = port ? [port.mode, port.tag].filter(value => value !== null).join(" · ") : "—";
      }
      function renderPort(name) {
        const data = inventory.get(name);
        for (const [key, {button}] of rows) button.setAttribute("aria-pressed", String(key === name));
        selected.replaceChildren();
        if (!data) return;
        selected.hidden = rows.get(name).row.hidden;
        const title = element("h3", "gp-property-heading", ovsPortTitle(name, data));
        const identity = element("div", "gp-inline-form");
        const peers = data.peers.map(item => `${item.name} · ${item.interface}`).join(", ");
        const caption = element("p", "gp-muted", peers ? `${model.title} → ${peers}` : "Линия к порту не подключена.");
        selected.append(title, caption);
        if (data.removable) {
          const remove = element("button", "gp-secondary", "Удалить порт");
          remove.type = "button";
          remove.disabled = data.peers.length > 0;
          if (remove.disabled) remove.title = "Сначала отсоедините линию от порта.";
          remove.onclick = () => changeOvsPort(name, "remove");
          identity.append(remove);
        }
        const controls = element("div", "gp-port-settings");
        const fields = element("section", "gp-property-form gp-form-fields");
        fields.append(element("h4", "", "VLAN"));
        const extra = element("details", "gp-disclosure gp-property-form");
        const extraFields = element("div", "gp-form-fields");
        extra.append(element("summary", "", "Порт и входное ограничение"), extraFields);
        if (identity.hasChildNodes()) extraFields.append(identity);
        const port = config.ports[name];
        if (port) {
          const vlan = element("div", "gp-form-fields");
          const modes = ["access", "trunk", "native-tagged", "native-untagged"];
          if (!modes.includes(port.mode)) modes.push(port.mode);
          const modify = () => { renderPortVlan(name); change(); };
          field(fields, "Режим VLAN", port.mode, mode => {
            port.mode = mode;
            port.tag = mode === "trunk" ? null : port.tag ?? 1;
            if (mode === "access") port.trunks = [];
            renderVlan();
            modify();
          }, modes);
          function renderVlan() {
            vlan.replaceChildren();
            if (port.mode !== "trunk") editField(vlan, "VID", port, "tag", modify, "number");
            if (port.mode !== "access") field(vlan, "Trunk VID · пусто для всех", port.trunks, text => {
              port.trunks = numberList(text);
              modify();
            });
            if (port.mode !== "native-tagged") field(vlan, "Priority tags на выходе (VID 0)", port.priority_tags, value => {
              port.priority_tags = value;
              modify();
            }, ["never", "if-nonzero", "always"]);
          }
          fields.append(vlan);
          renderVlan();
          if (port.rate !== null) {
            field(extraFields, "Входной лимит, Мбит/с · 0 без лимита", port.rate / 1000, value => {
              port.rate = Math.round(value * 1000); change();
            }, "number").step = 0.001;
            editField(extraFields, "Размер пачки входного ограничителя, кбит", port, "burst", change, "number");
          }
        } else {
          fields.append(element("p", "gp-muted", "Порт отсутствует на мосту OVS."));
        }
        controls.append(fields, ui.qosEditor);
        selected.append(controls);
        if (extraFields.hasChildNodes()) selected.append(extra);
        ui.selectPort(name);
      }
      scrolling.append(portsTable);
      portEditor.append(ui.projectQos, toolbar, newPort, scrolling, empty, selected);
      ui.portSelector(name => { if (inventory.has(name)) renderPort(name); });
      filterRows();
      renderPort(inventory.has(ui.port) ? ui.port : inventory.keys().next().value);

      const mirrorEditor = element("div", "gp-form-fields");
      mirrorEditor.dataset.editor = "mirror";
      const mirrorSettings = element("div", "gp-form-fields");
      field(mirrorEditor, "Зеркалирование", config.mirror !== null, enabled => {
        config.mirror = enabled ? {output: "", ingress: [], egress: []} : null;
        renderMirror();
        change();
      }, "checkbox");
      function renderMirror() {
        mirrorSettings.replaceChildren();
        const mirror = config.mirror;
        if (!mirror) return;
        if (Array.isArray(mirror.sources)) {
          mirror.ingress = [...mirror.sources];
          mirror.egress = [...mirror.sources];
          delete mirror.sources;
        }
        const ports = Object.keys(config.ports).sort();
        const sources = element("div", "gp-form-fields");
        const modes = ["Выключено", "Вход в OVS", "Выход из OVS", "Оба направления"];
        function renderSources() {
          sources.replaceChildren(element("span", "", "Направление на порту"));
          for (const port of ports) {
            const mode = Number(mirror.ingress.includes(port)) + 2 * Number(mirror.egress.includes(port));
            const control = field(sources, ovsPortTitle(port, inventory.get(port)), modes[mode], selected => {
              const next = modes.indexOf(selected);
              for (const [direction, mask] of [["ingress", 1], ["egress", 2]]) {
                mirror[direction] = mirror[direction].filter(name => name !== port);
                if (next & mask) mirror[direction].push(port);
                mirror[direction].sort();
              }
              change();
            }, modes);
            control.disabled = port === mirror.output;
          }
        }
        const output = field(mirrorSettings, "Порт назначения", mirror.output, output => {
          mirror.output = output;
          mirror.ingress = mirror.ingress.filter(name => name !== output);
          mirror.egress = mirror.egress.filter(name => name !== output);
          renderSources();
          change();
        }, ["", ...ports]);
        for (const option of output.options) if (option.value)
          option.textContent = ovsPortTitle(option.value, inventory.get(option.value));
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
    const addPublication = element("button", "gp-secondary", "Добавить GoCB");
    const addSubscription = element("button", "gp-secondary", "Подписаться на GoCB");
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

    const pubChoice = field(publications, "Публикация", "", () => {}, []);
    const subChoice = field(subscriptions, "Подписка", "", () => {}, []);
    const pubBody = element("div", "gp-form-fields");
    const subBody = element("div", "gp-form-fields");
    publications.append(pubBody);
    subscriptions.append(subBody);

    function renderStreams(publication, preferred) {
      const items = publication ? config.publications : config.subscriptions;
      const picker = publication ? pubChoice : subChoice;
      const body = publication ? pubBody : subBody;
      const key = publication ? "publication" : "subscription";
      if (preferred === undefined) {
        preferred = items.find(item => item.stream_id === ui.flow[key]) ?? items[0];
      }
      picker.replaceChildren(...items.map((stream, index) => new Option(
        publication ? stream.stream_id || "Без имени" : `${stream.stream_id} · ${stream.publisher}`, String(index))));
      picker.disabled = !items.length;
      picker.value = preferred ? String(items.indexOf(preferred)) : "";
      ui.flow[key] = preferred?.stream_id;
      body.replaceChildren();
      if (preferred) renderStream(body, preferred, items, publication, key);
      else body.append(element("p", "gp-muted", publication ? "Нет публикаций." : "Нет подписок."));
    }
    pubChoice.onchange = () => renderStreams(true, config.publications[Number(pubChoice.value)]);
    subChoice.onchange = () => renderStreams(false, config.subscriptions[Number(subChoice.value)]);

    function renderStream(outline, stream, collection, publication, key) {
      const fields = element("div", "gp-form-fields");
      outline.append(fields);
      const remove = element("button", "gp-secondary gp-remove", publication ? "Удалить публикацию" : "Удалить подписку");
      remove.onclick = () => {
        collection.splice(collection.indexOf(stream), 1);
        change();
        updateChoices();
        renderStreams(publication);
      };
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
      const tabs = element("div", "gp-editor-tabs");
      const dataset = element("div", "gp-form-fields");
      const advanced = element("div", "gp-form-fields gp-goose-params");
      const datasetTab = element("button", "gp-editor-tab", "DataSet");
      const gooseTab = element("button", "gp-editor-tab", "Параметры GOOSE");
      tabs.append(datasetTab, gooseTab);
      fields.append(tabs, dataset, advanced);
      function showPart(goose) {
        ui.flow.goose = goose;
        dataset.hidden = goose;
        advanced.hidden = !goose;
        datasetTab.setAttribute("aria-pressed", String(!goose));
        gooseTab.setAttribute("aria-pressed", String(goose));
      }
      datasetTab.onclick = () => showPart(false);
      gooseTab.onclick = () => showPart(true);
      showPart(ui.flow.goose === true);
      const scrolling = element("div", "gp-table-scroll");
      const datasetTable = element("table", "gp-property-table gp-dataset-table");
      datasetTable.setAttribute("aria-label", "Поля DataSet");
      const head = datasetTable.createTHead().insertRow();
      for (const label of ["Имя", "Тип", "Начальное значение", ""]) head.append(element("th", "", label));
      const datasetRows = datasetTable.createTBody();
      scrolling.append(datasetTable);
      dataset.append(scrolling);
      const addField = element("button", "gp-secondary", "Добавить сигнал");
      const deleteFields = new Set();
      const datasetActions = element("div", "gp-editor-tabs");
      const generatorToggle = element("button", "gp-secondary", "Сгенерировать поля");
      generatorToggle.setAttribute("aria-expanded", "false");
      datasetActions.append(addField, generatorToggle);
      const generator = element("div", "gp-form-fields gp-property-form");
      generator.hidden = true;
      generatorToggle.onclick = () => {
        generator.hidden = !generator.hidden;
        generatorToggle.setAttribute("aria-expanded", String(!generator.hidden));
      };
      dataset.append(datasetActions, generator);
      const counts = Object.fromEntries(datasetTypes.map(type => [type, 0]));
      for (const signal of stream.dataset) counts[signal.type]++;
      for (const type of Object.keys(counts)) {
        const input = field(generator, "Поля " + type, counts[type], value => { counts[type] = value; }, "number");
        input.min = 0;
        input.max = 128;
        input.step = 1;
      }
      let seed = null;
      let mtu = 1500;
      field(generator, "Seed · для повторяемых начальных значений", seed, value => { seed = value; }, "number");
      field(generator, "MTU линии, байт", mtu, value => { mtu = value; }, "number");
      generator.append(element("p", "gp-muted",
        "Пустой seed даёт нулевые начальные значения. MTU — предел размера полезной нагрузки Ethernet, обычно 1500 байт."));
      const generate = element("button", "gp-secondary", "Заменить поля в черновике");
      const generationStatus = element("p", "gp-result");
      generationStatus.setAttribute("role", "status");
      generator.append(generate, generationStatus);
      function fieldButtons() {
        addField.disabled = stream.dataset.length >= 128;
        for (const button of deleteFields) button.disabled = stream.dataset.length <= 1;
      }
      function signalRow(signal) {
        const row = datasetRows.insertRow();
        const name = editField(row.insertCell(), "Имя поля", signal, "name", change);
        const typeCell = row.insertCell();
        const initial = row.insertCell();
        function renderInitial() {
          initial.replaceChildren();
          formatHint(editField(initial, "Начальное значение", signal, "initial", change,
            datasetInput(signal.type)), signal.type);
        }
        field(typeCell, "Тип поля", signal.type, type => {
          signal.type = type;
          signal.initial = type === "UTC_TIME" ? "0000000000000000" : type === "BOOLEAN" ? false : 0;
          renderInitial();
          change();
        }, datasetTypes);
        const deleteField = element("button", "gp-secondary gp-remove", "×");
        deleteField.setAttribute("aria-label", "Удалить поле DataSet");
        deleteField.onclick = () => {
          stream.dataset.splice(stream.dataset.indexOf(signal), 1);
          deleteFields.delete(deleteField);
          row.remove();
          fieldButtons();
          change();
        };
        deleteFields.add(deleteField);
        row.insertCell().append(deleteField);
        renderInitial();
        return name;
      }
      function renderSignals() {
        datasetRows.replaceChildren();
        deleteFields.clear();
        for (const signal of stream.dataset) signalRow(signal);
        fieldButtons();
      }
      renderSignals();
      addField.onclick = () => {
        let index = 1;
        while (stream.dataset.some(item => item.name === "field_" + index)) index++;
        const signal = {name: "field_" + index, type: "BOOLEAN", initial: false};
        stream.dataset.push(signal);
        signalRow(signal).focus();
        fieldButtons();
        change();
      };
      editField(advanced, "ID потока", stream, "stream_id", () => {
        pubChoice.selectedOptions[0].textContent = stream.stream_id || "Без имени";
        ui.flow[key] = stream.stream_id;
        change();
      });
      for (const [label, key] of [
        ["APPID", "appid"], ["MAC получателя", "destination_mac"], ["GoCB reference", "gocb_ref"],
        ["DataSet reference", "dataset_ref"], ["GoID", "go_id"],
      ]) editField(advanced, label, stream.goose, key, change, key === "appid" ? "number" : "text");
      const revision = editField(advanced, "confRev", stream.goose, "conf_rev", change, "number");
      generate.onclick = async () => {
        const snapshot = JSON.stringify(stream);
        generate.disabled = true;
        generationStatus.textContent = "Генерация…";
        try {
          const result = await call(new URL("generate-dataset", catalogUrl),
            {stream, counts, seed, mtu}, AbortSignal.timeout(10000));
          if (!outline.isConnected) return;
          if (snapshot !== JSON.stringify(stream)) throw new Error("Публикация изменилась. Повторите генерацию.");
          stream.dataset = result.stream.dataset;
          stream.goose.conf_rev = result.stream.goose.conf_rev;
          revision.value = stream.goose.conf_rev;
          renderSignals();
          change();
          generationStatus.textContent = `${stream.dataset.length} полей · кадр до ${result.frame_bytes_upper_bound} Б`;
        } catch (error) {
          generationStatus.textContent = error.message;
        } finally {
          generate.disabled = false;
        }
      };
      const vlan = stream.goose.vlan;
      editField(advanced, "Добавлять VLAN-тег", vlan, "enabled", change, "checkbox");
      editField(advanced, "VID", vlan, "vid", change, "number");
      editField(advanced, "PCP", vlan, "pcp", change, "number");
      const timing = stream.goose.timing;
      editField(advanced, "TAL, мс", timing, "tal_ms", change, "number");
      editField(advanced, "Профиль ретрансляции", timing, "profile_kind", change, ["debug", "nps"]);
      editField(advanced, "Установившийся интервал ретрансляции, мс", timing, "steady_interval_ms", change, "number");
      field(advanced, "Интервалы повторов, мс · через запятую", timing.retransmission_intervals_ms, text => {
        timing.retransmission_intervals_ms = numberList(text);
        change();
      });
      fields.append(remove);
    }
    renderStreams(true);
    renderStreams(false);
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
      ui.flow.goose = false;
      renderStreams(true, stream);
      change();
      updateChoices();
    };
    picker.onchange = () => { addSubscription.disabled = !picker.value; };
    addSubscription.onclick = () => {
      const stream = structuredClone(choices[Number(picker.value)]);
      config.subscriptions.push(stream);
      renderStreams(false, stream);
      change();
      updateChoices();
    };
    refresh.onclick = refreshCatalog;
    const publisherList = element("div", "gp-form-fields");
    publisherList.dataset.editor = "publisher";
    const actions = element("div", "gp-editor-tabs");
    const openBatch = element("button", "gp-secondary", "Добавить GoCB пакетом");
    openBatch.type = "button";
    openBatch.setAttribute("aria-expanded", "false");
    actions.append(addPublication, openBatch);
    const batch = element("div", "gp-form-fields gp-batch-publications");
    batch.hidden = true;
    publisherList.append(actions, batch, publications);
    openBatch.onclick = () => {
      batch.hidden = !batch.hidden;
      openBatch.setAttribute("aria-expanded", String(!batch.hidden));
      if (!batch.hidden) batch.querySelector("input")?.focus();
    };
    const batchRows = element("div", "gp-form-fields");
    const groups = [];
    const addGroup = element("button", "gp-secondary", "Добавить группу DataSet");
    const submitBatch = element("button", "gp-primary", "Добавить публикации в черновик");
    const batchStatus = element("p", "gp-result");
    batchStatus.setAttribute("role", "status");
    let mtu = 1500;
    function appendBatchGroup() {
      const group = {copies: 1, counts: Object.fromEntries(datasetTypes.map(type => [type, type === "BOOLEAN" ? 1 : 0])), period_ms: 1000};
      groups.push(group);
      const fields = element("div", "gp-form-fields gp-property-form");
      batchRows.append(fields);
      editField(fields, "Копий", group, "copies", () => {}, "number").min = 1;
      for (const type of Object.keys(group.counts)) {
        editField(fields, type, group.counts, type, () => {}, "number").min = 0;
      }
      editField(fields, "Установившийся интервал ретрансляции, мс", group, "period_ms", () => {}, "number").min = 1;
      const remove = element("button", "gp-secondary", "Удалить группу");
      remove.onclick = () => {
        groups.splice(groups.indexOf(group), 1);
        fields.remove();
        submitBatch.disabled = !groups.length;
      };
      fields.append(remove);
      submitBatch.disabled = false;
    }
    addGroup.onclick = appendBatchGroup;
    batch.append(batchRows, addGroup);
    const mtuInput = field(batch, "MTU, байт", mtu, value => { mtu = value; }, "number");
    batch.append(submitBatch, batchStatus);
    appendBatchGroup();
    submitBatch.onclick = async () => {
      const before = JSON.stringify(config.publications);
      submitBatch.disabled = addGroup.disabled = mtuInput.disabled = true;
      batchRows.inert = true;
      batchStatus.textContent = "Генерация…";
      try {
        const result = await call(publicationBatchUrl,
          {draft: config.publications, groups, mtu}, AbortSignal.timeout(12000));
        if (!batch.isConnected) return;
        if (JSON.stringify(config.publications) !== before) {
          throw new Error("Публикации изменились во время генерации. Повторите действие.");
        }
        const generated = result.publications.map(item => item.stream);
        config.publications.push(...generated);
        renderStreams(true, generated[0]);
        change();
        updateChoices();
        batchStatus.textContent = `В черновик добавлено публикаций: ${result.publications.length}`;
      } catch (error) {
        batchStatus.textContent = error.message;
      } finally {
        submitBatch.disabled = !groups.length;
        addGroup.disabled = mtuInput.disabled = batchRows.inert = false;
      }
    };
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
      rows.push(["Захват", model.capturing ? "Идёт" : "Остановлен"]);
    }
    const details = element("dl", "gp-list gp-summary");
    for (const [label, value] of rows) details.append(element("dt", "", label), element("dd", "", value));
    panel.replaceChildren(details);
  }

  function renderStreamList(panel, rows, expanded) {
    const existing = new Map(Array.from(panel.children, node => [node.dataset.stream, node]));
    const wanted = new Set(rows.map(row => row.key));
    for (const [key, node] of existing) if (!wanted.has(key)) node.remove();
    for (const {key, title, values} of rows) {
      let disclosure = existing.get(key);
      if (!disclosure) {
        disclosure = element("details", "gp-stream-disclosure");
        disclosure.dataset.stream = key;
        disclosure.open = expanded.has(key);
        disclosure.append(element("summary"), element("dl", "gp-list gp-field-values"));
        disclosure.ontoggle = () => {
          if (disclosure.open) expanded.add(key);
          else expanded.delete(key);
        };
        panel.append(disclosure);
      }
      const [summary, fields] = disclosure.children;
      if (summary.textContent !== title) summary.textContent = title;
      const signature = JSON.stringify(values);
      if (fields.dataset.values === signature) continue;
      fields.dataset.values = signature;
      fields.replaceChildren(...values.flatMap(([name, value]) => [element("dt", "", name), element("dd", "", value)]));
    }
  }

  function renderFlow(panel, model, key, expanded) {
    const streams = model.initial[key];
    if (!streams.length) {
      panel.replaceChildren(element("p", "gp-muted",
        key === "publications" ? "Нет настроенных публикаций." : "Нет настроенных подписок."));
      return;
    }
    const live = new Map((model.telemetry?.[key] || []).map(item => [item.stream, item]));
    const rows = streams.map(stream => {
      const entry = live.get(stream.stream_id);
      const suffix = entry?.status === "expired" ? " · устарело" : entry?.status !== "active" ? " · ожидание" : "";
      return {key: key + "/" + stream.publisher + "/" + stream.stream_id,
        title: stream.stream_id + suffix,
        values: stream.dataset.map(field => {
          const value = entry?.values?.[field.name];
          return [field.name, value === undefined ? "—" : typeof value === "boolean" ? Number(value) : value];
        })};
    });
    renderStreamList(panel, rows, expanded);
  }

  function etsSettings(config, actual, preset) {
    if (!config && !preset) return null;
    config ??= preset;
    const observed = actual?.effective || {};
    const queues = config.queue_limits ?? observed.queue_limits?.value ??
      (config.queue_limit_bytes ? Array.from({length: 4}, () => ({unit: "bytes", limit: config.queue_limit_bytes})) : preset?.queue_limits);
    if (!queues) return null;
    const strict = config.strict_bands ?? observed.strict_bands?.value ?? Number(Boolean(config.priority_goose));
    const rules = observed.classifier_queues?.value || preset || {};
    const quanta = config.ets_quanta_bytes || observed.ets_quanta_bytes?.value || preset?.ets_quanta_bytes;
    const pcp = config.pcp_to_queue ?? rules.pcp_to_queue;
    if (!pcp || !quanta) return null;
    return {
      queue_limits: queues.map(queue => ({...queue})),
      strict_bands: strict,
      ets_quanta_bytes: Array.from({length: queues.length - strict}, (_, i) => quanta[i] ?? quanta.at(-1)),
      pcp_to_queue: pcp.slice(),
      default_queue: config.default_queue ?? rules.default_queue,
      untagged_goose_queue: Object.hasOwn(config, "untagged_goose_queue") ? config.untagged_goose_queue : rules.untagged_goose_queue,
      tagged_goose_queue: Object.hasOwn(config, "tagged_goose_queue") ? config.tagged_goose_queue : rules.tagged_goose_queue,
      htb: {...config.htb},
    };
  }

  function egressLabel(config) {
    const mode = config.backend === "tc-ets"
      ? `Linux ETS · полос ${config.queue_limits?.length ?? 4}, строгих ${config.strict_bands ?? Number(Boolean(config.priority_goose))}`
      : (config.goose_min_kbps ? `гарантия GOOSE ${config.goose_min_kbps / 1000} Мбит/с` : "общая очередь");
    return `${config.port} · ${config.limit_kbps / 1000} Мбит/с · ${mode}`;
  }

  function queueLabel(queue, config, status) {
    if (config?.backend !== "tc-ets") return queue.class === "goose" ? "GOOSE" : "Общая очередь";
    const settings = status?.verified && etsSettings(config, status);
    if (!settings) return String(queue.id);
    const labels = [String(queue.id), queue.id < settings.strict_bands ? "строгая" : "DRR"];
    const pcp = settings.pcp_to_queue.flatMap((band, index) => band === queue.id ? [index] : []);
    if (pcp.length) labels.push("PCP " + pcp.join(", "));
    if (queue.id === settings.tagged_goose_queue) labels.push("тегированный GOOSE");
    if (queue.id === settings.untagged_goose_queue) labels.push("нетегированный GOOSE");
    if (queue.id === settings.default_queue) labels.push("остальные кадры");
    return labels.join(" · ");
  }

  function etsReadback(status) {
    const panel = element("details", "gp-disclosure");
    panel.append(element("summary", "", "Факт в ядре · Linux и OVS · " + (status.verified ? "verified" : "drift")));
    if (!status.verified) panel.append(element("p", "gp-result",
      status.drift?.length ? "Расхождения · " + status.drift.join(", ") : "Полная сверка с ядром отсутствует."));
    const entries = [
      ["rate_bps", "Скорость HTB, Мбит/с"], ["ceil_bps", "Потолок HTB, Мбит/с"],
      ["htb_class", "Класс HTB"], ["htb_default_class", "Класс HTB по умолчанию"],
      ["queues", "Число полос ETS"], ["strict_bands", "Строгих полос"], ["ets_priomap", "Резервная карта ETS"],
      ["ets_quanta_bytes", "Кванты DRR, байт"], ["queue_limits", "Лимиты FIFO по полосам"],
      ["queue_limit_bytes", "Лимит каждой FIFO, байт"], ["pcp_to_queue", "Полосы для PCP 0–7"],
      ["default_queue", "Полоса по умолчанию"], ["classifier_queues", "Правила классификации"],
      ["htb_burst_bytes", "HTB burst, байт"], ["htb_cburst_bytes", "HTB cburst, байт"],
      ["htb_quantum_bytes", "HTB quantum, байт"], ["ovs_priority_tags", "OVS priority-tags"],
    ];
    const sources = {lab_assumption: "параметр стенда", manual_override: "задано вручную",
      kernel_default: "авто ядра", observed_legacy: "наблюдаемое значение", auto: "авто",
      readback: "считано", unsupported: "не поддерживается"};
    const flags = status.kernel?.offload || status.effective?.offload?.value || {};
    const rows = Object.entries({rx: "rxvlan", tx: "txvlan", gro: "gro", tso: "tso", gso: "gso"})
      .map(([key, name]) => [name, typeof flags[key]?.enabled === "boolean" ? (flags[key].enabled ? "on" : "off") : "unknown"]);
    rows.push(["Port.qos", Array.isArray(status.ovs_qos) ? JSON.stringify(status.ovs_qos) : "unknown"],
      ["OpenFlow", status.openflow_rules?.length ? status.openflow_rules.join("\n") : "unknown"]);
    for (const [key, name] of entries) {
      const item = status.effective?.[key];
      if (!item) continue;
      if (key === "queue_limit_bytes" && status.effective.queue_limits) continue;
      if (status.effective.classifier_queues && ["pcp_to_queue", "default_queue"].includes(key)) continue;
      let value = item.value;
      if (["rate_bps", "ceil_bps"].includes(key)) value = `${value / 1000000} (${value} бит/с)`;
      else if (key === "queue_limits") value = value.map(q => `${q.limit} ${q.unit === "packets" ? "пак." : "Б"}`).join(", ");
      else if (key === "classifier_queues") value = `PCP 0–7 → ${value.pcp_to_queue.join(", ")} · ` +
        `тегированный GOOSE → ${value.tagged_goose_queue ?? "по PCP"} · ` +
        `нетегированный GOOSE → ${value.untagged_goose_queue ?? "по умолчанию"} · остальные → ${value.default_queue}`;
      else if (Array.isArray(value)) value = value.join(", ") || "—";
      else if (typeof value === "boolean") value = value ? "вкл." : "выкл.";
      rows.push([name, `${value}${item.source ? " · " + (sources[item.source] ?? item.source) : ""}`]);
    }
    if (rows.length) list(panel, "", rows);
    return panel;
  }

  function modelPassport(config, profiles) {
    const section = element("details", "gp-disclosure");
    section.append(element("summary", "", "Паспорт модели · только чтение"));
    const record = profiles?.find(item => item.id === config?.profile_id);
    const rows = [["Модель", record?.model || config?.profile_id || "unknown"],
      ["Прошивка", record?.firmware || "unknown"], ["Среда", config?.media || "unknown"],
      ["Паспортная скорость, Мбит/с", config?.speed_mbps ?? "unknown"]];
    for (const [key, fact] of Object.entries(record?.passport?.parameters || {})) {
      rows.push([key, fact.status === "unknown" || fact.value == null ? "unknown" : String(fact.value)]);
    }
    list(section, "", rows);
    return section;
  }

  function projectPlan(result) {
    const view = element("div", "gp-form-fields");
    const diff = result.diff || [];
    view.append(element("p", "", diff.length ? `Выходов в плане · ${diff.length}` : "Профили портов совпадают."));
    if (result.measurement_warnings?.length) {
      const warnings = element("ul", "gp-plan-diff");
      for (const warning of result.measurement_warnings) warnings.append(element("li", "", warning));
      view.append(element("strong", "", "Условия, препятствующие измерениям"), warnings);
    }
    for (const row of diff) {
      const details = element("details", "gp-disclosure");
      const changes = (row.changes || []).map(key => key === "limit_kbps" && row.before && row.after
        ? `${row.before.limit_kbps / 1000} → ${row.after.limit_kbps / 1000} Мбит/с` : key);
      changes.push(...row.kernel_drift || []);
      details.append(element("summary", "", [row.bridge, row.port, changes.join(", ") || "параметры совпадают"].filter(Boolean).join(" · ")),
        element("pre", "gp-scenario-report-code", JSON.stringify(row, null, 2)));
      view.append(details);
    }
    if (Object.keys(result.mapping || {}).length || Object.keys(result.bridge_changes || {}).length) {
      const details = element("details", "gp-disclosure");
      details.append(element("summary", "", "Сопоставление портов и изменения моста"),
        element("pre", "gp-scenario-report-code", JSON.stringify({mapping: result.mapping, bridge_changes: result.bridge_changes}, null, 2)));
      view.append(details);
    }
    return view;
  }

  function drawProjectQos(panel, matrix, bridge, selectedPort, url, scope, switchScope, afterApply, busy) {
    panel.replaceChildren();
    const mode = field(panel, "Область настройки выходного QoS", scope, value => switchScope(value),
      ["Профиль проекта (все рабочие выходы)", "Исключение для одного порта"]);
    const isProject = mode.selectedIndex === 0;
    const table = element("table", "gp-property-table gp-qos-matrix");
    table.setAttribute("aria-label", "Рабочие выходы проекта");
    const head = table.createTHead().insertRow();
    for (const label of ["Мост / выход", "Профиль, Мбит/с", "Факт в ядре"]) head.append(element("th", "", label));
    const body = table.createTBody();
    for (const item of matrix.ports) {
      const row = body.insertRow();
      const location = row.insertCell();
      location.textContent = [item.bridge, item.port].join(" / ");
      if (item.peer) location.append(element("small", "", " → " + item.peer));
      const rate = row.insertCell();
      rate.textContent = item.config?.limit_kbps != null ? String(item.config.limit_kbps / 1000) : "—";
      if (item.config) rate.title = item.config.limit_kbps * 1000 + " бит/с";
      const status = row.insertCell();
      status.textContent = item.verified ? "verified" : "drift · " + (item.drift || []).join(", ");
      if (item.exception) status.append(element("small", "gp-qos-exception", "Отличается от профиля проекта"));
      if (item.status) status.append(etsReadback(item.status));
    }
    const preflight = element("p", matrix.preflight?.passed ? "gp-muted" : "gp-result",
      matrix.preflight?.passed ? "Preflight · проверка пройдена" : "Preflight · " +
      (matrix.preflight?.violations || []).map(item => typeof item === "string" ? item : JSON.stringify(item)).join(", "));
    panel.append(table, preflight);
    if (!isProject) {
      panel.append(element("p", "gp-muted", "Выберите выход в таблице портов коммутатора."));
    }
    const active = matrix.ports.find(item => item.port === selectedPort);
    if (!isProject && !active?.exception) return;
    const inputs = element("div", "gp-form-fields");
    let target, template, selection;
    if (isProject) {
      selection = field(inputs, "Заданный профиль OVS/tc", "", () => changed(), []);
      for (const item of matrix.profiles) selection.append(new Option(item.name, item.id));
      if (matrix.templates?.length) selection.append(new Option("Сохранённый шаблон", "template"));
      selection.value = matrix.profile_id || matrix.profiles[0]?.id || "";
      template = field(inputs, "Шаблон", "", () => changed(), []);
      for (const item of matrix.templates || []) template.append(new Option(item.name + " · " + item.count + " портов", item.id));
      target = field(inputs, "Применить шаблон к", "project", () => changed(), []);
      target.append(new Option("Существующий проект", "project"), new Option("Коммутатор " + bridge, bridge));
      target.value = "project";
    }
    const bar = element("div", "gp-editor-tabs");
    const preview = element("button", "gp-secondary", isProject ? "Предпросмотр проекта" : "Вернуть порт к профилю проекта");
    const apply = element("button", "gp-primary", "Применить проверенный план");
    const refresh = element("button", "gp-secondary", "Обновить матрицу");
    bar.append(preview, apply, refresh);
    const output = element("div", "gp-form-fields");
    const note = element("p", "gp-result");
    note.setAttribute("role", "status");
    const presetDetails = element("div", "gp-form-fields");
    let checked;
    function changed() {
      checked = null;
      apply.hidden = true;
      output.replaceChildren();
      note.textContent = "";
      if (template) template.parentElement.hidden = target.parentElement.hidden = selection.value !== "template";
      presetDetails.replaceChildren();
      const preset = matrix.profiles.find(item => item.id === selection?.value)?.config;
      if (preset) {
        const parameters = etsSettings(preset);
        if (parameters) {
          const settings = etsEditor(parameters, preset, () => preset.limit_kbps / 1000, () => {});
          for (const control of settings.querySelectorAll("input, select")) control.disabled = true;
          presetDetails.append(settings);
        }
      }
    }
    changed();
    refresh.onclick = () => afterApply(false);
    async function submit(write) {
      if (busy() || (write && !checked)) return;
      mode.disabled = preview.disabled = apply.disabled = refresh.disabled = true;
      for (const item of inputs.querySelectorAll("select")) item.disabled = true;
      const body = !isProject ? {port: selectedPort, exception: false} : selection.value === "template"
        ? {template_id: template.value, ...(target.value === "project" ? {} : {bridge: target.value})}
        : {profile_id: selection.value};
      busy(true);
      note.textContent = write ? "Применяем и перечитываем порты…" : "Сверяем порты проекта…";
      try {
        const result = await call(url, write ? {...checked, preview: false} : {...body, preview: true}, AbortSignal.timeout(120000));
        if (!panel.isConnected) return;
        if (write) {
          checked = null;
          apply.hidden = true;
          busy(false);
          await afterApply(result);
          return;
        }
        checked = {...body, token: result.token};
        output.replaceChildren(projectPlan(result));
        apply.hidden = !result.token;
        note.textContent = "Предпросмотр завершён.";
      } catch (error) {
        checked = null;
        apply.hidden = true;
        output.replaceChildren();
        note.textContent = error.message;
        if (error.body?.report || error.body?.recovery) output.append(element("pre", "gp-scenario-report-code",
          JSON.stringify({report: error.body.report, rollback_verified: error.body.rollback_verified,
            rollback_errors: error.body.rollback_errors, recovery: error.body.recovery}, null, 2)));
      } finally {
        busy(false);
        mode.disabled = preview.disabled = apply.disabled = refresh.disabled = false;
        for (const item of inputs.querySelectorAll("select")) item.disabled = false;
      }
    }
    preview.onclick = () => submit(false);
    apply.onclick = () => submit(true);
    panel.insertBefore(inputs, table);
    panel.insertBefore(presetDetails, table);
    panel.insertBefore(bar, table);
    panel.insertBefore(note, table);
    panel.insertBefore(output, table);
  }

  function etsEditor(settings, preset, rate, onChange) {
    const panel = element("details", "gp-disclosure");
    const fields = element("div", "gp-form-fields");
    panel.append(element("summary", "", "Полосы ETS, классификация и HTB"), fields);
    const numbers = (first, last) => Array.from({length: last - first + 1}, (_, i) => String(i + first));
    const dimensions = element("div", "gp-inline-form");
    const bands = element("div", "gp-form-fields");
    const mapping = element("div", "gp-form-fields");
    const htb = element("div", "gp-inline-form");
    fields.append(dimensions, bands, element("h4", "", "Классификация на выходе"), mapping,
      element("h4", "", "HTB"), htb);

    function setDimensions(count, strict) {
      const oldStrict = settings.strict_bands;
      const oldQuanta = settings.ets_quanta_bytes;
      settings.strict_bands = strict;
      settings.ets_quanta_bytes = Array.from({length: count - strict}, (_, i) =>
        oldQuanta[i + strict - oldStrict] ?? oldQuanta.at(-1) ?? preset?.ets_quanta_bytes?.at(-1) ?? null);
      while (settings.queue_limits.length < count) settings.queue_limits.push({...settings.queue_limits.at(-1)});
      settings.queue_limits.length = count;
      renderBands();
      onChange();
    }
    field(dimensions, "Количество полос", String(settings.queue_limits.length), value => {
      const count = Number(value);
      const strict = Math.min(settings.strict_bands, count);
      strictControl.replaceChildren(...numbers(0, count).map(n => new Option(n, n)));
      strictControl.value = String(strict);
      setDimensions(count, strict);
    }, numbers(1, 16));
    const strictControl = field(dimensions, "Строгих полос с номера 0", String(settings.strict_bands),
      value => setDimensions(settings.queue_limits.length, Number(value)), numbers(0, settings.queue_limits.length));
    function integer(parent, label, value, change, min, max, required) {
      const input = field(parent, label, value, change, "number");
      Object.assign(input, {min, max, step: 1, required});
      return input;
    }
    const classInputs = [];
    const grid = element("div", "gp-pcp-grid");
    mapping.append(grid);
    function renderMap() {
      grid.replaceChildren();
      settings.pcp_to_queue.forEach((value, pcp) => {
        const label = element("label", "gp-field");
        if (pcp === 0 || pcp === 4) label.dataset.traffic = pcp === 4 ? "goose" : "background";
        const role = pcp === 4 ? " · GOOSE" : pcp === 0 ? " · фон" : "";
        const select = element("select");
        select.replaceChildren(...settings.queue_limits.map((_, i) => new Option("Q" + i, String(i))));
        select.value = String(value);
        select.required = true;
        select.onchange = () => { settings.pcp_to_queue[pcp] = Number(select.value); onChange(); };
        label.append(element("span", "", "PCP " + pcp + role), select);
        grid.append(label);
      });
    }
    function validateMap() {
      const count = settings.queue_limits.length;
      for (const input of classInputs) input.max = count - 1;
    }
    for (const [key, label, empty] of [
      ["default_queue", "Полоса по умолчанию", ""],
      ["untagged_goose_queue", "Полоса для нетегированного GOOSE", "По умолчанию"],
      ["tagged_goose_queue", "Полоса для тегированного GOOSE", "По PCP"],
    ]) {
      const input = integer(mapping, label, settings[key], value => {
        settings[key] = value;
        onChange();
      }, 0, settings.queue_limits.length - 1, !empty);
      input.placeholder = empty;
      classInputs.push(input);
    }
    for (const [key, label] of [["burst_bytes", "Burst, байт"], ["cburst_bytes", "Cburst, байт"],
      ["quantum_bytes", "Quantum, байт"]]) {
      const input = integer(htb, label, settings.htb[key], value => {
        if (value === null) delete settings.htb[key];
        else settings.htb[key] = value;
        onChange();
      }, 1, 4294967295, false);
      input.placeholder = "Авто";
    }
    function renderBands() {
      bands.replaceChildren();
      settings.queue_limits.forEach((queue, band) => {
        const row = element("div", "gp-inline-form gp-ets-band");
        const strict = band < settings.strict_bands;
        row.setAttribute("role", "group");
        row.setAttribute("aria-label", `Полоса ${band}`);
        row.append(element("strong", "", `Полоса ${band} · ${strict ? "строгая" : "DRR"}`));
        const limit = integer(row, "Лимит", queue.limit, value => { queue.limit = value; onChange(); },
          1, 4294967295, true);
        field(row, "Единица", queue.unit === "packets" ? "пакеты" : "байты", value => {
          queue.unit = value === "пакеты" ? "packets" : "bytes";
          // A FIFO byte limit and a packet count are not interchangeable for mixed frame lengths.
          queue.limit = null;
          limit.value = "";
          limit.placeholder = queue.unit === "packets" ? "Введите число пакетов" : "Введите число байт";
          limit.focus();
          onChange();
        }, ["байты", "пакеты"]);
        if (!strict) {
          const index = band - settings.strict_bands;
          const quantum = integer(row, "Квант DRR, байт", settings.ets_quanta_bytes[index], value => {
            settings.ets_quanta_bytes[index] = value;
            onChange();
          }, 1, 4294967295, true);
          quantum.title = "Современные ядра Linux ограничивают применяемый квант диапазоном 256–1048576 байт.";
        }
        bands.append(row);
      });
      renderMap();
      validateMap();
    }
    const timing = element("p", "gp-qos-timing");
    const weights = element("p", "gp-muted");
    htb.after(timing);
    bands.after(weights);
    panel.refreshHints = () => {
      const mbps = rate();
      const ms = bytes => Number.isFinite(bytes) && bytes > 0 && mbps > 0
        ? (bytes * 8 / (mbps * 1000)).toLocaleString("ru-RU", {maximumFractionDigits: 4}) + " мс" : "—";
      const buffers = settings.queue_limits.map((q, i) => `Q${i} ${q.unit === "bytes" ? ms(q.limit) : "зависит от длины кадра"}`);
      timing.textContent = `T_burst ${ms(settings.htb.burst_bytes)} · T_cburst ${ms(settings.htb.cburst_bytes)} · ` +
        `T_buf ${buffers.join(", ")} · T_ser (1500 + 24 Б L1) ${ms(1524)}`;
      const quant = settings.ets_quanta_bytes;
      const gcd = (a, b) => b ? gcd(b, a % b) : a;
      weights.textContent = quant.length && quant.every(v => Number.isInteger(v) && v > 0)
        ? "Веса DRR · " + quant.map(v => v / quant.reduce(gcd)).join(":") : "";
    };
    renderBands();
    panel.refreshHints();
    return panel;
  }

  function ovsPortTitle(name, port) {
    if (kernelStand?.ports?.[name]) {
      const {label,system} = window.GooseTopology.port(kernelStand,name,kernelMatrix);
      return label + " (" + system + ")";
    }
    return port?.label && port.label !== name ? `${port.label} (${name})` : name;
  }

  function ovsPortRows(inventory, mirrorOutput) {
    const statusLabels = {started: "запущен", stopped: "остановлен", suspended: "приостановлен"};
    return inventory.map(port => {
      const summary = port.peers.map(peer => [peer.name, peer.interface, statusLabels[peer.status]].filter(Boolean).join(" · "));
      if (port.name === mirrorOutput) summary.push("Выход зеркала");
      else if (!summary.length && port.in_cloud) summary.push("Свободен");
      if (!port.in_cloud) summary.push("Нет TAP-привязки в Cloud");
      if (!port.in_bridge) summary.push("Нет в мосту OVS");
      if (port.host_status === "missing") summary.push("Интерфейс отсутствует в Linux");
      else if (port.host_status === "down") summary.push("Интерфейс выключен");
      return [ovsPortTitle(port.name, port), summary.join(" · ")];
    });
  }

  function renderDetails(panel, model, expanded) {
    if (model.kind === "device") {
      const telemetry = model.telemetry;
      const received = new Map((telemetry?.subscriptions || []).map(item => [item.stream, item]));
      const rows = model.initial.subscriptions.map(stream => {
        const item = received.get(stream.stream_id);
        const values = [["Статус", item ? labels[item.status] || item.status : "Ожидание данных"]];
        if (item?.age_ms != null) values.push(["Последний кадр", (item.age_ms / 1000).toFixed(1) + " с назад"]);
        if (item?.tal_ms != null) values.push(["TAL", item.tal_ms + " мс"]);
        if (item?.st != null && item?.sq != null) values.push(["stNum / sqNum", item.st + " / " + item.sq]);
        for (const [name, value] of Object.entries(item?.values || {})) values.push([name, String(value)]);
        return {key: "diag/rx/" + stream.publisher + "/" + stream.stream_id, title: stream.stream_id + " · приём", values};
      });
      for (const publication of model.initial.publications) rows.push({
        key: "diag/tx/" + publication.stream_id, title: publication.stream_id + " · публикация",
        values: publication.dataset.map(item => [item.name, item.type + " · начальное " + String(item.initial)])
      });
      const state = telemetry?.available ? "Запуск " + telemetry.run : telemetry?.reason || "Ожидание телеметрии";
      rows.unshift({key: "diag/state", title: "Состояние приложения", values: [["Сведения", state]]});
      renderStreamList(panel, rows, expanded);
      return;
    }
    panel.replaceChildren();
    if (model.kind === "ovs") {
      if (model.port_inventory?.length) list(panel, "Карта портов", ovsPortRows(model.port_inventory, model.initial.mirror?.output));
      return;
    }
    list(panel, "Подключение", model.ends.map((end, index) => [index ? "Конец B" : "Конец A", end.name + " · " + end.port]));
    const formatted = index => formatTraffic(model.speed_kbps?.[index]) + " кбит/с";
    list(panel, "Скорость за последний интервал", [["A → B", formatted(0)], ["B → A", formatted(1)]]);
    if (model.initial.streams.length) {
      list(panel, "Настроенные потоки", model.initial.streams.map((name, index) => [String(index + 1), name]));
    }
    if (model.datasets?.length) {
      list(panel, "DataSet в кадрах на линии", model.datasets.map(item => [item.go_id || "DataSet", item.dataset]));
    }
  }

  async function call(url, data, signal) {
    if(data!==undefined && workspace?.manualRun) {
      const path=new URL(url,location.href).pathname.split("/panel/"+workspace.project+"/")[1];
      if(path && (/^(?:common-qos|project-qos|ovs|profile|background-profile|switch-templates)(?:\/|$)/.test(path) ||
        (/^node\//.test(path) && !path.endsWith("/dataset")))) {
        throw Error("Ручная запись активна. Правки конфигурации, QoS и OVS заблокированы до её завершения.");
      }
    }
    if (data === undefined) {
      if (document.visibilityState === "hidden") throw new DOMException("Вкладка скрыта", "AbortError");
      signal = signal ? AbortSignal.any([signal,visibleReads.signal]) : visibleReads.signal;
    }
    if (workspace?.scope) {
      signal = signal ? AbortSignal.any([signal, workspace.scope.signal]) : workspace.scope.signal;
    }
    const options = {signal};
    if (data !== undefined) Object.assign(options, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
    });
    const response = await fetch(url, options);
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(result.error || ("HTTP " + response.status));
      error.status = response.status;
      error.body = result;
      error.canActivate = result.can_activate === true;
      throw error;
    }
    return result;
  }

  function closeInspector() {
    if (kernelDock) {
      observedMap?.querySelector(`g.gp-kernel-link[data-kernel-port="${CSS.escape(kernelDock.port)}"]`)?.setAttribute("aria-pressed","false");
      kernelDock.panel.remove();
      kernelDock = undefined;
    }
    if (nodeDock) { nodeDock.dispose(); nodeDock.panel.remove(); nodeDock = undefined; }
    if (!inspector) return;
    clearTimeout(inspector.timer);
    inspector.panel.remove();
    inspector = undefined;
  }

  function enableInspectorResize(panel) {
    const handle = element("div", "gp-inspector-resize");
    handle.tabIndex = 0;
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-label", "Ширина инспектора");
    handle.setAttribute("aria-orientation", "vertical");
    handle.title = "Потяните левую границу или используйте стрелки. Двойной щелчок сбрасывает ширину.";
    const key = "goose-lab-inspector-width";
    const minimum = () => Math.min(380, window.innerWidth - 24);
    const maximum = () => Math.min(850, window.innerWidth - (window.innerWidth > 850 ? 280 : 24));
    function reflect() {
      handle.setAttribute("aria-valuemin", String(minimum()));
      handle.setAttribute("aria-valuemax", String(maximum()));
      handle.setAttribute("aria-valuenow", String(Math.round(panel.getBoundingClientRect().width)));
    }
    function resize(width) {
      panel.style.setProperty("--gp-inspector-width", Math.round(Math.max(minimum(), Math.min(width, maximum()))) + "px");
      reflect();
    }
    const persist = () => localStorage.setItem(key, panel.style.getPropertyValue("--gp-inspector-width"));
    panel.append(handle);
    const saved = parseInt(localStorage.getItem(key), 10);
    if (Number.isFinite(saved)) resize(saved);
    else reflect();
    handle.onfocus = reflect;
    handle.onpointerdown = event => {
      if (event.button !== 0) return;
      event.preventDefault();
      const x = event.clientX;
      const width = panel.getBoundingClientRect().width;
      handle.setPointerCapture(event.pointerId);
      handle.onpointermove = move => resize(width + x - move.clientX);
      handle.onlostpointercapture = () => { handle.onpointermove = null; persist(); };
    };
    handle.onkeydown = event => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      resize(panel.getBoundingClientRect().width + (event.key === "ArrowLeft" ? 32 : -32));
      persist();
    };
    handle.ondblclick = () => { panel.style.removeProperty("--gp-inspector-width"); reflect(); persist(); };
  }

  function inspectElement(project, kind, id, configure = false) {
    if (kind === "node" && window.GooseStand) {
      const enter = () => requestWorkspacePage(workspaceUrl("stand", {labObject:id}));
      if (configure) { enter(); return; }
      if (nodeDock?.id === id) return;
      closeInspector();
      const dock = element("aside","gs-dock","Чтение узла…");
      dock.setAttribute("aria-label","Осмотр узла");
      document.body.append(dock);
      nodeDock = {...window.GooseStand.dock(dock,project,id,(path,data,signal) => call(endpoint+path,data,signal),
        enter,closeInspector,()=>workspace?.lock), panel:dock, id};
      return;
    }
    if (nodeDock || kernelDock) closeInspector();
    if (inspector && (inspector.id !== id || inspector.kind !== kind)) {
      if (inspector.hasEdits?.() && !window.confirm("Перейти к другому элементу и закрыть несохранённый черновик?")) return;
      closeInspector();
    }
    openPanel(project, kind, id, configure, {inspector: true});
  }

  function openPanel(project, kind, id, configure = false, layout = {}) {
    const docked = layout.inspector === true;
    const current = docked ? inspector : [...cards].find(card => card.kind === kind && card.id === id);
    if (current) {
      if (docked) current.collapse(false);
      else focusCard(current);
      if (configure) {
        current.configure = true;
        if (current.model) current.showView("draft");
      }
      return;
    }
    hideTooltip();
    const panel = element("aside", "gp-panel");
    if (docked) panel.classList.add("gp-inspector");
    if (configure) panel.classList.add("gp-config-workspace");
    panel.setAttribute("aria-label", docked ? "Инспектор схемы" : "Параметры элемента");
    const header = element("header", "gp-head");
    const caption = element("div", "gp-caption");
    const eyebrow = element("div", "gp-eyebrow", docked ? "Инспектор схемы" : "Параметры элемента");
    const heading = element("h2", "", "Загрузка…");
    const close = element("button", "gp-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Закрыть панель");
    close.onclick = () => {
      if (!state.hasEdits() || window.confirm("Закрыть несохранённые настройки?")) {
        if (docked) closeInspector();
        else closeCard(state);
      }
    };
    caption.append(eyebrow, heading);
    header.append(caption, close);
    const overviewButton = element("button", "gp-back", docked ? "← Состояние" : "← Схема");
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
    for (const [key, label] of [["publications", "Публикации"], ["subscriptions", "Приём"], ["diagnostics", "Диагностика"]]) {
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
      if (state.flow === "diagnostics") renderDetails(flowContent, data, state.openFlows);
      else renderFlow(flowContent, data, state.flow, state.openFlows);
    }
    const detailBody = element("div");
    overview.append(summary, flowTabs, flowContent, detailBody);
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
    const applyConfig = element("button", "gp-secondary", "Просмотреть изменения");
    applyConfig.hidden = true;
    applyConfig.onclick = () => {
      if (state.dirty) {
        message.textContent = "Сначала сохраните черновик.";
        return;
      }
      previewConfig();
    };
    const message = element("p", "gp-result");
    message.setAttribute("role", "status");
    const applyOvs = element("button", "gp-primary", "Просмотреть изменения OVS");
    const refreshOvs = element("button", "gp-secondary", "Перечитать OVS");
    applyOvs.hidden = refreshOvs.hidden = true;
    actions.append(check, save, applyConfig, applyOvs, refreshOvs);
    const draftStatus = element("p", "gp-draft-status");
    draftStatus.setAttribute("role", "status");
    const reviewPanel = element("section", "gp-section gp-apply-review");
    reviewPanel.setAttribute("aria-label", "Предварительный просмотр конфигурации");
    reviewPanel.hidden = true;
    const qosEditor = element("section", "gp-property-form gp-form-fields");
    const projectQos = element("section", "gp-property-form gp-form-fields gp-project-qos");
    projectQos.hidden = true;
    const templateEditor = element("details", "gp-ovs-template gp-disclosure gp-property-form");
    const templateFields = element("div", "gp-form-fields");
    const templateMessage = element("p", "gp-result");
    templateMessage.setAttribute("role", "status");
    const templateName = field(templateFields, "Имя шаблона", "", () => {});
    templateName.maxLength = 48;
    templateName.required = true;
    const storeTemplate = element("button", "gp-primary", "Сохранить шаблон");
    storeTemplate.type = "button";
    templateFields.append(element("p", "gp-muted", "Сохраняются применённые настройки портов, VLAN, QoS и зеркала."),
      storeTemplate, templateMessage);
    templateEditor.append(element("summary", "", "Сохранить как шаблон"), templateFields);
    templateEditor.hidden = true;
    draft.append(adapterGroup, templateEditor, form, code, format, actions, draftStatus, reviewPanel, message);
    const datasetEditor = element("div", "gp-body gp-editor gp-runtime-dataset");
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
    let openDatasetFor = layout.manualRunId;
    const state = {
      panel, kind, id, dirty: false, editVersion: 0, model: undefined, revision: 0,
      url: panelUrl, configure, point: layout.point, editor: layout.editor,
      flow: ["subscriptions", "diagnostics"].includes(layout.flow) ? layout.flow : "publications", openFlows: new Set(),
    };
    const panelOpen = () => docked ? inspector === state : cards.has(state);
    if (docked) {
      inspector = state;
      const controls = element("div", "gp-card-controls");
      const pin = element("button", "gp-card-button", "На полотно");
      pin.type = "button";
      pin.onclick = () => openPanel(project, kind, id, state.configure);
      const collapse = element("button", "gp-card-button");
      collapse.type = "button";
      state.collapse = collapsed => {
        panel.classList.toggle("gp-collapsed", collapsed);
        collapse.textContent = collapsed ? "Развернуть" : "Свернуть";
        collapse.setAttribute("aria-expanded", String(!collapsed));
      };
      collapse.onclick = () => state.collapse(!panel.classList.contains("gp-collapsed"));
      state.collapse(false);
      controls.append(pin, collapse, close);
      header.append(controls);
      document.body.append(panel);
      enableInspectorResize(panel);
    } else {
      mountCard(state, header, layout.size);
    }
    if (!docked && !layout.point) {
      saveCards();
      close.focus();
    }

    let refreshStreams;
    let editor = "publisher";
    let qosRequest = 0;
    let qosSnapshot, qosReadAt, renderPortQos, selectOvsPort, qosBusy = false;
    let matrix, projectReceipt, scope = "Профиль проекта (все рабочие выходы)";
    const projectQosUrl = endpoint + "/panel/" + project + "/project-qos";
    const qosDrafts = new Map();
    state.hasEdits = () => state.dirty || qosDrafts.size > 0;
    templateEditor.ontoggle = () => {
      if (templateEditor.open && !templateName.value) templateName.value = state.model?.title ?? "";
    };
    storeTemplate.onclick = async () => {
      if (state.hasEdits() || qosBusy) {
        templateMessage.textContent = "Сначала примените изменения портов и QoS.";
        return;
      }
      if (!templateName.reportValidity()) return;
      storeTemplate.disabled = true;
      templateMessage.textContent = "Сохраняем…";
      try {
        const result = await call(panelUrl + "/switch-template", {name: templateName.value}, AbortSignal.timeout(12000));
        templateMessage.textContent = `Сохранено · ${result.name} · портов ${result.count}.`;
        if (matrix) await showQos(true);
      } catch (error) {
        templateMessage.textContent = error.message;
      } finally {
        storeTemplate.disabled = false;
      }
    };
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
      if (state.model?.kind === "ovs") {
        const json = format.getAttribute("aria-pressed") === "true";
        form.hidden = json;
        code.hidden = !json;
      }
      templateEditor.hidden = state.model?.kind !== "ovs";
      for (const button of editorTabs.querySelectorAll("button"))
        button.setAttribute("aria-pressed", String(button.dataset.editor === editor));
    }

    async function showQos(refresh = false) {
      const request = ++qosRequest;
      const title = element("h4", "", "Заданный профиль OVS/tc");
      const port = state.ovsPort;
      if (!port) return;
      const url = panelUrl + "/qos";
      if (refresh || !qosSnapshot) {
        qosEditor.replaceChildren(title, element("p", "gp-muted", "Читаю очереди…"));
        if (matrix) projectQos.replaceChildren(element("p", "gp-muted", "Читаю рабочие выходы проекта…"));
      }
      try {
        if (refresh || !qosSnapshot) {
          const [snapshot, projectMatrix] = await Promise.all([
            call(url, undefined, AbortSignal.timeout(30000)),
            call(projectQosUrl, undefined, AbortSignal.timeout(60000)).catch(error => {
              if (error.status === 404) return null;
              throw error;
            }),
          ]);
          if (!panelOpen() || qosRequest !== request) return;
          qosSnapshot = snapshot;
          matrix = projectMatrix;
          qosReadAt = new Date();
        }
        const model = qosSnapshot;
        const configs = model.port_configs ?? (model.config.port ? {[model.config.port]: model.config} : {});
        renderPortQos?.(configs);
        projectQos.hidden = !matrix;
        if (matrix) drawProjectQos(projectQos, matrix, state.model.bridge, port, projectQosUrl, scope, next => {
          if (qosBusy) return;
          scope = next;
          showQos();
        }, receipt => {
          if (receipt?.applied) { qosDrafts.clear(); projectReceipt = receipt; }
          return showQos(true);
        },
          value => { if (typeof value === "boolean") qosBusy = value; return qosBusy; });
        if (matrix && projectReceipt) {
          const completed = projectReceipt.preflight?.passed ? "Preflight пройден." : "Preflight запрещает измерения.";
          projectQos.prepend(element("p", "gp-result", "Настройки применены. " + completed));
        }
        qosEditor.hidden = Boolean(matrix && scope === "Профиль проекта (все рабочие выходы)");
        if (qosEditor.hidden) {
          projectQos.prepend(modelPassport(configs[port], model.profiles));
          return;
        }
        const matrixPort = matrix?.ports.find(item => item.port === port);
        if (matrix && !matrixPort) {
          qosEditor.replaceChildren(title, element("p", "gp-muted", "Этот порт не входит в рабочие выходы проекта."));
          return;
        }
        const firstActive = Object.keys(configs)[0];
        if (!state.ovsPortChosen && firstActive && firstActive !== port) {
          state.ovsPortChosen = true;
          selectOvsPort?.(firstActive);
          if (state.ovsPort !== port) return;
        }
        const applied = configs[port];
        const backendPreset = (matrix?.profiles.find(item => item.id === matrix.profile_id) ||
          model.nps_presets?.[0])?.config;
        const tcLabel = "Linux HTB / ETS";
        const tcPriorityLabel = "Linux ETS · строгий приоритет полосы 0";
        const tcSharedLabel = "Linux ETS · четыре полосы DRR";
        const appliedTc = applied?.backend === "tc-ets";
        const statsForPort = model.port_status?.[port] ?? (applied && model.config.port === port ? model : null);
        const ets = etsSettings(appliedTc ? applied : null, statsForPort, backendPreset);
        const advanced = model.tc_ets_schema >= 2 && Boolean(ets);
        const appliedMode = appliedTc ? (advanced ? tcLabel : applied.priority_goose ? tcPriorityLabel : tcSharedLabel)
          : applied ? (applied.goose_min_kbps ? "Отдельная очередь GOOSE" : "Общая очередь") : "Выключен";
        const permitted = model.ports.includes(port);
        const initialValues = {mode: appliedMode, limit: applied ? applied.limit_kbps / 1000 : backendPreset?.limit_kbps / 1000 || null,
          guarantee: applied?.goose_min_kbps ? applied.goose_min_kbps / 1000 : null, buffer: applied?.queue_limit_bytes ?? null,
          offload: appliedTc ? applied.offload_profile || null : backendPreset?.offload_profile || null, ets};
        const values = qosDrafts.get(port) || structuredClone(initialValues);
        const output = element("p", "gp-muted", applied
          ? `${appliedTc ? (statsForPort?.verified ? "Подтверждено ядром" : "Требуется сверка с ядром") : "Сохранено"} · ${egressLabel(applied)}`
          : "Выходной лимит выключен.");
        const inputs = element("div", "gp-form-fields");
        const mode = field(inputs, "Режим очереди", values.mode, value => {
          values.mode = value;
          update();
        }, [...(matrix ? [] : ["Выключен"]), ...(applied && !appliedTc ? ["Общая очередь", "Отдельная очередь GOOSE"] : []),
          ...(model.tc_ets_supported || appliedTc ? (advanced ? [tcLabel] : [tcSharedLabel, tcPriorityLabel]) : [])]);
        const limit = field(inputs, "Выход из OVS, Мбит/с", values.limit, value => {
          values.limit = value;
          update();
        }, "number");
        const guarantee = field(inputs, "Гарантия GOOSE, Мбит/с", values.guarantee, value => {
          values.guarantee = value;
          update();
        }, "number");
        const buffer = field(inputs, "Буфер каждой очереди, байт", values.buffer, value => {
          values.buffer = value;
          update();
        }, "number");
        buffer.placeholder = "Значение драйвера";
        buffer.step = 1;
        buffer.min = 2048;
        buffer.max = 16777216;
        for (const input of [limit, guarantee]) { input.step = 0.001; input.required = true; }
        const measurement = "Измерительный · rxvlan/txvlan/gro/tso/gso = off, priority-tags = always";
        const vlanMode = "Базовый · управление RX/TX VLAN";
        const offload = field(inputs, "Режим offload", values.offload === "measurement" ? measurement : vlanMode, value => {
          values.offload = value === measurement ? "measurement" : null;
          update();
        }, [measurement, vlanMode]);
        const tuning = advanced ? etsEditor(values.ets, backendPreset, () => values.limit, () => update()) : null;
        if (tuning) inputs.append(tuning);
        const note = element("p", "gp-muted");
        const message = element("p", "gp-result", model.blocked ?? model.issues.join(" "));
        message.setAttribute("role", "status");
        const review = element("div", "gp-form-fields");
        const preview = element("button", "gp-secondary", "Проверить и показать изменения");
        const apply = element("button", "gp-primary", "Применить QoS");
        const reload = element("button", "gp-secondary", "Обновить счётчики");
        const bar = element("div", "gp-editor-tabs");
        bar.append(preview, apply, reload);
        let checked;
        const off = () => values.mode === "Выключен";
        const separate = () => values.mode === "Отдельная очередь GOOSE";
        const useTc = () => [tcLabel, tcPriorityLabel, tcSharedLabel].includes(values.mode);
        const tcRequest = () => useTc() || (off() && appliedTc);
        const dirty = () => values.mode !== appliedMode || (appliedTc && !statsForPort?.verified) || (!off() && (
          values.limit !== initialValues.limit ||
          (separate() && values.guarantee !== initialValues.guarantee) ||
          (useTc() && (values.offload !== initialValues.offload ||
            (advanced ? !matchingConfig(values.ets, initialValues.ets) : values.buffer !== initialValues.buffer)))));
        function update(save = true) {
          if (save) {
            checked = undefined;
            review.replaceChildren();
            message.textContent = "";
          }
          limit.parentElement.hidden = off();
          guarantee.parentElement.hidden = !separate();
          buffer.parentElement.hidden = advanced || !useTc();
          const disabled = (tcRequest() ? !model.tc_ets_supported : Boolean(model.blocked)) || !permitted || qosBusy;
          limit.disabled = guarantee.disabled = disabled;
          mode.disabled = !permitted || qosBusy || (Boolean(model.blocked) && !model.tc_ets_supported);
          offload.parentElement.hidden = !advanced || !useTc();
          offload.disabled = disabled;
          limit.title = Number.isFinite(values.limit) ? Math.round(values.limit * 1000000) + " бит/с" : "";
          buffer.disabled = disabled;
          if (tuning) {
            tuning.hidden = !useTc();
            tuning.refreshHints();
            for (const input of tuning.querySelectorAll("input, select")) input.disabled = disabled;
          }
          limit.min = advanced && useTc() ? 0.001 : 0.002;
          limit.max = 10000;
          guarantee.min = 0.001;
          guarantee.max = Math.max(0, values.limit - guarantee.min);
          apply.hidden = !checked;
          apply.disabled = disabled || !checked;
          preview.disabled = disabled || !dirty();
          reload.disabled = qosBusy;
          if (save) {
            if (dirty()) qosDrafts.set(port, values);
            else qosDrafts.delete(port);
          }
          note.textContent = !permitted ? "Этот порт недоступен для выходного QoS." : off() ? ""
            : useTc() && !advanced ? "Базовый профиль сервера содержит четыре полосы. Карта PCP и параметры ядра доступны в сведениях порта."
              : separate() ? "Гарантия выделяет полосу GOOSE при конкуренции за выход." : "";
        }
        update(false);
        reload.onclick = () => showQos(true);
        preview.onclick = async () => {
          if (qosBusy || (!off() && !limit.reportValidity()) || (separate() && !guarantee.reportValidity())
              || (useTc() && !advanced && !buffer.reportValidity())) return;
          if (useTc() && tuning) {
            const invalid = Array.from(tuning.querySelectorAll("input, select")).find(input => !input.checkValidity());
            if (invalid) { tuning.open = true; invalid.reportValidity(); return; }
          }
          const config = tcRequest() ? {backend: "tc-ets", port, limit_kbps: off() ? 0 : Math.round(values.limit * 1000),
            priority_goose: useTc() && (advanced ? values.ets.strict_bands > 0 : values.mode === tcPriorityLabel)}
            : {port: off() ? null : port, limit_kbps: off() ? 0 : Math.round(values.limit * 1000),
            goose_min_kbps: separate() ? Math.round(values.guarantee * 1000) : 0};
          if (useTc() && advanced) {
            const structure = appliedTc && matchingConfig(values.ets, initialValues.ets) ? applied : values.ets;
            for (const key of ["queue_limit_bytes", "queue_limits", "ets_quanta_bytes", "strict_bands", "pcp_to_queue",
              "default_queue", "untagged_goose_queue", "tagged_goose_queue", "htb"]) {
              if (structure[key] !== undefined) config[key] = structuredClone(structure[key]);
            }
            if (config.htb && !Object.keys(config.htb).length) delete config.htb;
            config.offload_profile = values.offload;
          } else if (useTc() && values.buffer !== null && values.buffer !== initialValues.buffer) {
            config.queue_limit_bytes = values.buffer;
          }
          if (!off() && appliedTc === useTc())
            for (const key of ["profile_id", "media", "speed_mbps"]) if (applied?.[key] != null) config[key] = applied[key];
          const payload = matrix ? {port, config, exception: true} : {revision: model.revision, port, config};
          qosBusy = true;
          update(false);
          message.textContent = "Проверяем настройки…";
          try {
            const result = await call(matrix ? projectQosUrl : url, {...payload, preview: true}, AbortSignal.timeout(60000));
            if (!panelOpen() || qosRequest !== request) return;
            checked = payload;
            if (matrix) {
              checked = result.token ? {...payload, preview: false, token: result.token} : undefined;
              review.replaceChildren(projectPlan(result));
            } else if (result.backend === "tc-ets") {
              checked.state_revision = result.state_revision;
              const captions = {detach_ovsdb_qos: "Отвязать прежний OVSDB QoS", update_port_profile: "Сохранить профиль порта",
                reconcile_tc: "Применить дерево HTB / ETS / FIFO", remove_tc: "Снять дерево очередей",
                configure_vlan_offload: "Изменить VLAN offload", remove_legacy_goose_classifier: "Снять прежнее правило GOOSE"};
              const diff = element("ul", "gp-plan-diff");
              for (const change of result.diff) {
                const item = element("li", "", captions[change.operation] ?? change.operation);
                if (change.fields?.length) item.append(document.createTextNode(" · " + change.fields.join(", ")));
                diff.append(item);
              }
              review.replaceChildren(element("p", "gp-muted", result.diff.length
                ? (result.desired ? egressLabel(result.desired) : `Снять выходной QoS на ${port}`) : "Изменений нет."),
                diff);
              if (result.diff.length) {
                const compared = element("details", "gp-disclosure");
                compared.append(element("summary", "", "Профиль до и после применения"),
                  element("pre", "gp-scenario-report-code", JSON.stringify({до: result.before, после: result.desired}, null, 2)));
                review.append(compared);
              } else checked = undefined;
            } else review.replaceChildren(element("p", "gp-muted", result.ovs
              ? `Будет применено на ${port} · ${result.ovs.type} · ${result.ovs.max_rate_bps} бит/с · очереди ${Object.keys(result.ovs.queues).join(", ")}${result.ovs.ethertype ? " · GOOSE " + result.ovs.ethertype : ""}`
              : `Выходной QoS будет выключен на ${port}.`));
            message.textContent = "";
          } catch (error) {
            checked = undefined;
            review.replaceChildren();
            message.textContent = error.message;
          } finally {
            qosBusy = false;
            if (panelOpen() && state.ovsPort !== port) showQos();
            else update(false);
          }
        };
        apply.onclick = async () => {
          if (qosBusy || !checked) return;
          qosBusy = true;
          update(false);
          message.textContent = "Применяем QoS…";
          try {
            await call(matrix ? projectQosUrl : url, checked, AbortSignal.timeout(120000));
            qosDrafts.delete(port);
            qosBusy = false;
            if (panelOpen()) await showQos(true);
          } catch (error) {
            qosBusy = false;
            checked = undefined;
            review.replaceChildren();
            message.textContent = error.message;
            if (panelOpen() && state.ovsPort !== port) showQos();
            else update(false);
          }
        };
        qosEditor.replaceChildren(modelPassport(applied, model.profiles), title, output);
        if (matrixPort?.exception) qosEditor.append(element("small", "gp-qos-exception", "Отличается от профиля проекта"));
        qosEditor.append(inputs, bar, note, review, message);
        if (appliedTc && statsForPort) qosEditor.append(etsReadback(statsForPort));
        if (statsForPort?.queues?.length) {
          const goose = !appliedTc && statsForPort.queues.find(queue => queue.class === "goose");
          const classifier = appliedTc
            ? (statsForPort.verified ? "Счётчики включают все кадры, направленные в каждую полосу."
              : "Конфигурация ядра расходится с профилем. Проверьте план применения.")
            : model.classifier && goose
            ? `Применённый классификатор 0x88b8 направляет GOOSE в очередь ${goose.id} на этом выходе.`
            : applied?.goose_min_kbps ? "Классификатор GOOSE не подтверждён правилами моста."
              : "GOOSE и фоновый трафик используют общую очередь 0 на этом выходе.";
          const counters = element("details", "gp-disclosure");
          counters.append(element("summary", "", goose && goose.packets != null
            ? `Счётчики · GOOSE ${goose.packets.toLocaleString("ru-RU")} кадров` : "Счётчики очередей"),
            element("p", "gp-muted", classifier));
          const stats = element("table", "gp-property-table gp-queue-stats");
          stats.setAttribute("aria-label", "Счётчики выходных очередей");
          const head = stats.createTHead().insertRow();
          for (const label of ["Очередь", "Кадры", "Байты", appliedTc ? "Сбросы tc" : "Ошибки OVS"]) head.append(element("th", "", label));
          const body = stats.createTBody();
          for (const queue of statsForPort.queues) {
            const row = body.insertRow();
            for (const value of [queueLabel(queue, applied, statsForPort), queue.packets, queue.bytes,
              appliedTc ? queue.drops : queue.errors])
              row.insertCell().textContent = value ?? "—";
          }
          counters.append(stats, element("p", "gp-muted", `Накоплено · снимок в ${qosReadAt.toLocaleTimeString("ru-RU")}`));
          const root = (statsForPort.kernel?.qdiscs ?? statsForPort.linux_qdisc)?.find(row => row.root);
          if (root && root.drops != null) counters.append(element("p", "gp-muted",
            `Linux ${root.kind} · отброшено на выходе: ${root.drops} · превышений лимита: ${root.overlimits ?? "—"}`));
          if (model.classifier_rules?.length) {
            const rules = element("details", "gp-history-files");
            rules.append(element("summary", "", "Фактическое правило OpenFlow"),
              element("pre", "gp-scenario-report-code", model.classifier_rules.join("\n")));
            counters.append(rules);
          }
          qosEditor.append(counters);
        }
      } catch (error) {
        if (!panelOpen() || qosRequest !== request) return;
        projectQos.replaceChildren();
        projectQos.hidden = true;
        qosEditor.hidden = false;
        qosEditor.replaceChildren(title, element("p", "gp-result", error.message));
        const retry = element("button", "gp-secondary", "Повторить");
        retry.onclick = () => showQos(true);
        qosEditor.append(retry);
      }
    }

    function initWorkspace(model) {
      if (model.kind === "link") return;
      showTargets();
      targetPicker.onchange = () => {
        if (docked) inspectElement(project, "node", targetPicker.value, true);
        else openPanel(project, "node", targetPicker.value, true);
        targetPicker.value = id;
      };
      const editors = model.kind === "ovs"
        ? [["ports", "Порты, VLAN и QoS"], ["mirror", "Зеркалирование"]]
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
          if (key === "ports" && !qosEditor.hasChildNodes()) showQos();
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
      if (view === "draft" && editor === "ports" && !qosEditor.hasChildNodes()) showQos();
      if (!editing && state.model) {
        if (state.model.kind === "device") updateFlow(state.model);
        else renderDetails(detailBody, state.model);
      }
    };

    state.showView = showView;

    let topologyBusy = false;
    let topologyGeneration = 0;
    let reviewRequest = 0;
    function hideReview() {
      reviewRequest++;
      reviewPanel.replaceChildren();
      reviewPanel.hidden = true;
      applyConfig.removeAttribute("aria-busy");
    }
    async function previewConfig() {
      hideReview();
      if (matchingConfig(state.savedConfig, state.model.initial)) {
        message.textContent = "Сохранённая и действующая конфигурации совпадают.";
        return;
      }
      const request = reviewRequest;
      const revision = state.revision;
      applyConfig.setAttribute("aria-busy", "true");
      message.textContent = "Проверяем изменения…";
      try {
        const preview = await call(state.url + "/topology", {preview_config: revision}, AbortSignal.timeout(12000));
        if (!panelOpen() || request !== reviewRequest) return;
        message.textContent = "";
        reviewPanel.append(element("h3", "", "Затронутые устройства"));
        const runtimeLabels = {restart: "Перезапуск процесса GOOSE", start: "Запуск процесса GOOSE",
          stop: "Остановка процесса GOOSE", later: "При следующем запуске узла"};
        const format = version => version ? `${version.fields} полей · confRev ${version.conf_rev}` : "—";
        for (const device of preview.devices) {
          const rows = [["Процесс", runtimeLabels[device.runtime]]];
          for (const stream of device.streams) {
            const kind = stream.direction === "publications" ? "Публикация" : "Подписка";
            const action = !stream.before ? "добавление" : !stream.after ? "удаление" : "изменение";
            const changed = stream.fields_changed?.length ? " · поля " + stream.fields_changed.join(", ") : "";
            rows.push([`${kind} · ${stream.id}`, `${action} · ${format(stream.before)} → ${format(stream.after)}${changed}`]);
          }
          if (device.other_settings) rows.push(["Другие параметры", "Изменены"]);
          list(reviewPanel, device.name, rows);
        }
        if (preview.devices.length) {
          const confirm = element("button", "gp-primary", "Применить конфигурацию");
          confirm.type = "button";
          confirm.onclick = () => {
            hideReview();
            changeTopology({apply_config: revision, preview_token: preview.token});
          };
          reviewPanel.append(confirm);
        } else {
          reviewPanel.append(element("p", "", "Изменений для применения нет."));
        }
        reviewPanel.hidden = false;
        reviewPanel.scrollIntoView({block: "nearest"});
      } catch (error) {
        if (request === reviewRequest) message.textContent = error.message;
      } finally {
        if (request === reviewRequest) applyConfig.removeAttribute("aria-busy");
      }
    }

    function showTopology(model) {
      if (model.kind !== "device") return;
      const stopped = model.status === "stopped";
      for (const [action, button] of lifecycle) {
        button.disabled = topologyBusy || (action === "start" ? model.status === "started" :
          action === "stop" ? stopped : model.status !== "started");
      }
      saveAdapters.disabled = adapter.disabled = topologyBusy || !stopped;
      applyConfig.disabled = topologyBusy || (!stopped && model.status !== "started");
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
      if (configured) {
        form.inert = true;
        code.readOnly = true;
        save.disabled = check.disabled = format.disabled = true;
      }
      showTopology(state.model);
      try {
        const node = await call(state.url + "/topology", command, AbortSignal.timeout(65000));
        if (!panelOpen()) return;
        topologyGeneration++;
        state.model.status = node.status;
        state.model.adapters = node.properties.adapters;
        if (node.status !== "started" || configured) state.model.telemetry = null;
        if (configured) {
          state.model.initial = node.config;
          state.savedConfig = node.config;
          code.value = JSON.stringify(node.config, null, 2);
          showForm();
          updateFlow(state.model);
          refreshDraftStatus();
        }
        adapter.value = state.model.adapters;
        renderSummary(summary, state.model);
        status.textContent = command.action ? "Команда выполнена." : configured
          ? (node.status === "started" ? "Конфигурация применена без остановки узла."
            : "Конфигурация сохранена для следующего запуска.")
            + (node.updated_subscribers ? ` Обновлено подписчиков: ${node.updated_subscribers}.` : "")
          : "Адаптеры сохранены.";
      } catch (error) {
        status.textContent = error.message;
      } finally {
        topologyBusy = false;
        if (configured) {
          form.inert = false;
          code.readOnly = false;
          save.disabled = check.disabled = format.disabled = false;
        }
        showTopology(state.model);
      }
    }
    overviewButton.onclick = () => showView("overview");
    draftButton.onclick = () => showView("draft");
    let dataset, readRunId;
    let datasetBusy = false;

    function renderDataset(data) {
      dataset = data;
      datasetValues.replaceChildren();
      for (const [index, item] of data.fields.entries()) {
        formatHint(field(datasetValues, item.name + " · " + item.type, data.values[index],
          value => { data.values[index] = value; }, datasetInput(item.type)), item.type);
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
      const observedRun = activeManualRun(project)?.id ?? null;
      if (!write) {
        dataset = undefined;
        datasetValues.replaceChildren();
      }
      selectStream.disabled = readDataset.disabled = applyDataset.disabled = true;
      for (const input of datasetValues.querySelectorAll("input")) input.disabled = true;
      datasetMessage(write ? "Применение…" : "Чтение значений…");
      try {
        const signal = AbortSignal.timeout(20000);
        let result;
        if(write) {
          const current=activeManualRun(project);
          if(current || readRunId || layout.manualRunId) {
            const latest=(await call(endpoint+"/panel/"+project+"/scenario-runs",undefined,signal)).run;
            result=await call(state.url+"/dataset", manualDatasetPayload(project,stream,values,readRunId,latest,layout.manualRunId),signal);
          } else result=await call(state.url+"/dataset",manualDatasetPayload(project,stream,values,null,null,null),signal);
        } else {
          result=await call(state.url+"/dataset?stream="+encodeURIComponent(stream),undefined,signal);
          if(observedRun!==(activeManualRun(project)?.id ?? null)) throw Error("Сменилась запись. Обновите значения.");
          readRunId=observedRun;
        }
        if (!panelOpen()) return;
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
    function refreshDraftStatus() {
      draftStatus.hidden = state.model?.kind !== "device";
      if (draftStatus.hidden) return;
      draftStatus.textContent = state.draftConflict ? "Конфликт версий · переоткройте настройки" :
        state.dirty ? "Есть несохранённые изменения" :
          matchingConfig(state.savedConfig, state.model.initial) ? "Применено" : "Черновик сохранён";
    }
    code.oninput = () => {
      hideReview();
      state.dirty = true;
      state.editVersion++;
      message.textContent = "";
      refreshDraftStatus();
    };
    const showForm = () => {
      const config = JSON.parse(code.value);
      refreshStreams = renderDraft(form, state.model, config, () => {
        code.value = JSON.stringify(config, null, 2);
        code.oninput();
      }, endpoint + "/panel/" + project + "/streams", changeOvsPort, panelUrl + "/generate-publications", {
        port: state.ovsPort, qosEditor, projectQos, currentPort: () => state.ovsPort,
        choosePort() { state.ovsPortChosen = true; }, portSelector(select) { selectOvsPort = select; },
        selectPort(name) {
          state.ovsPort = name;
          if (!draft.hidden && editor === "ports") showQos();
        }, showAppliedQos(render) {
          renderPortQos = render;
          render(qosSnapshot?.port_configs ?? (qosSnapshot?.config.port ? {[qosSnapshot.config.port]: qosSnapshot.config} : {}));
        }, flow: state.editFlow ||= {}
      });
      showSection();
      if (!draft.hidden) refreshStreams?.();
    };
    let ovsBusy = false;
    async function changeOvsPort(name, action) {
      if (ovsBusy) return;
      if (state.dirty) {
        message.textContent = "Примените изменения OVS или перечитайте мост перед изменением состава портов.";
        return;
      }
      const removing = action === "remove";
      if (removing && !window.confirm(`Удалить порт ${name} и его настройки VLAN и лимита?`)) return;
      hideReview();
      ovsBusy = true;
      form.inert = true;
      applyOvs.disabled = refreshOvs.disabled = format.disabled = check.disabled = true;
      message.className = "gp-result";
      message.textContent = removing ? "Удаление TAP из OVS…" : "Добавление TAP в OVS…";
      try {
        const route = removing ? "/ovs-port-remove" : "/ovs-port";
        const result = await call(state.url + route, {name}, AbortSignal.timeout(65000));
        if (!panelOpen()) return;
        topologyGeneration++;
        state.model.port_inventory = result.port_inventory;
        state.ovsRevision = result.ovs_revision;
        state.model.initial = result.initial;
        code.value = JSON.stringify(result.initial, null, 2);
        if (action === "add") {
          state.ovsPort = result.name;
          state.ovsPortChosen = true;
        }
        qosSnapshot = undefined;
        if (removing) qosDrafts.delete(name);
        showForm();
        message.className = "gp-result gp-ok";
        message.textContent = removing ? `Порт ${result.name} удалён.` :
          `Порт ${result.name} добавлен. При создании линии выберите его у OVS на схеме.`;
      } catch (error) {
        message.className = "gp-result gp-error";
        message.textContent = error.message;
      } finally {
        ovsBusy = false;
        form.inert = false;
        applyOvs.disabled = refreshOvs.disabled = format.disabled = check.disabled = false;
      }
    }
    function showOvsReview(result, request) {
      const text = value => Array.isArray(value) ? value.join(", ") || "—" : value ?? "—";
      const labels = {mode: "Режим VLAN", tag: "VID", trunks: "Trunk VID", priority_tags: "Priority tags на выходе",
        rate: "Входной лимит, кбит/с", burst: "Burst, кбит"};
      reviewPanel.append(element("h3", "", "Изменения OVS"));
      const before = result.initial;
      const after = result.desired;
      for (const [name, port] of Object.entries(after.ports)) {
        const rows = Object.keys(labels).filter(key => !matchingConfig(before.ports[name][key], port[key]))
          .map(key => [labels[key], `${text(before.ports[name][key])} → ${text(port[key])}`]);
        if (rows.length) list(reviewPanel, name, rows);
      }
      if (!matchingConfig(before.mirror, after.mirror)) {
        const rows = [["output", "Назначение"], ["ingress", "Вход в OVS"], ["egress", "Выход из OVS"]]
          .filter(([key]) => text(before.mirror?.[key]) !== text(after.mirror?.[key]))
          .map(([key, label]) => [label, `${text(before.mirror?.[key])} → ${text(after.mirror?.[key])}`]);
        list(reviewPanel, "Зеркалирование", rows);
      }
      if (reviewPanel.children.length > 1) {
        const confirm = element("button", "gp-primary", "Применить к OVS");
        confirm.type = "button";
        confirm.onclick = () => ovsOperation("apply", request);
        reviewPanel.append(confirm);
      } else {
        reviewPanel.append(element("p", "", "Изменений для применения нет."));
      }
      reviewPanel.hidden = false;
      reviewPanel.scrollIntoView({block: "nearest"});
    }
    async function ovsOperation(mode, prepared) {
      if (ovsBusy) return;
      if (mode === "read" && state.dirty && !window.confirm("Заменить несохранённые параметры текущей конфигурацией OVS?")) return;
      hideReview();
      ovsBusy = true;
      applyOvs.disabled = refreshOvs.disabled = format.disabled = check.disabled = true;
      form.inert = true;
      code.readOnly = true;
      message.className = "gp-result";
      message.textContent = {read: "Чтение параметров моста…", preview: "Проверка параметров…",
        apply: "Применение параметров…"}[mode];
      try {
        const request = mode === "preview" ? {config: JSON.parse(code.value), revision: state.ovsRevision} : prepared;
        const signal = AbortSignal.timeout(16000);
        const result = mode === "read" ? await call(state.url, undefined, signal)
          : await call(state.url + "/ovs", mode === "preview" ? {...request, preview: true} : request, signal);
        if (!panelOpen()) return;
        if (mode === "preview") {
          showOvsReview(result, request);
          message.textContent = "";
          return;
        }
        state.ovsRevision = result.ovs_revision;
        if (result.port_inventory) state.model.port_inventory = result.port_inventory;
        state.model.initial = result.initial;
        state.dirty = false;
        code.value = JSON.stringify(result.initial, null, 2);
        showForm();
        if (mode === "read" && editor === "ports") showQos(true);
        message.className = "gp-result gp-ok";
        message.textContent = mode === "apply" ? "Параметры применены к OVS." : "Параметры OVS обновлены.";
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
    applyOvs.onclick = () => ovsOperation("preview");
    refreshOvs.onclick = () => ovsOperation("read");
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
        showSection();
      } catch (error) {
        message.className = "gp-result gp-error";
        message.textContent = error.message;
      } finally {
        code.readOnly = false;
        check.disabled = save.disabled = format.disabled = false;
      }
    };
    const submit = async validateOnly => {
      if (!validateOnly) hideReview();
      check.disabled = save.disabled = format.disabled = true;
      const editVersion = state.editVersion;
      try {
        const config = JSON.parse(code.value);
        const result = await call(state.url, {config, revision: state.revision, validate_only: validateOnly});
        if (!validateOnly && result.errors?.length && result.revision !== state.revision) {
          state.draftConflict = true;
          refreshDraftStatus();
        }
        if (result.errors?.length) throw new Error(result.errors.slice(0, 8).join("\n"));
        if (!validateOnly) {
          state.revision = result.revision;
          state.dirty = state.editVersion !== editVersion;
          state.draftConflict = false;
          state.savedConfig = config;
          refreshDraftStatus();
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
      if (!panelOpen()) return;
      if (overview.hidden && state.model) {
        state.timer = setTimeout(update, 1500);
        return;
      }
      try {
        const generation = captureGeneration;
        const topologyVersion = topologyGeneration;
        const data = await call(state.url, undefined, AbortSignal.timeout(5000));
        if (!panelOpen()) return;
        if (generation !== captureGeneration) data.capturing = state.model.capturing;
        if (topologyVersion !== topologyGeneration) {
          state.timer = setTimeout(update, 1500);
          return;
        }
        const alias = data.kind === "link" && kernelStand?.ports?.[data.tap]
          ? window.GooseTopology.port(kernelStand,data.tap,kernelMatrix) : null;
        heading.textContent = alias?.label || data.title;
        eyebrow.textContent = {device: "GOOSE-устройство", ovs: "Коммутатор · " + data.bridge, link: "Связь GNS3"}[data.kind];
        if (alias) eyebrow.textContent += " · " + alias.system;
        if (!state.model) {
          code.value = JSON.stringify(data.kind === "ovs" ? data.initial : data.draft.config, null, 2);
          state.revision = data.draft.revision;
          state.model = data;
          state.savedConfig = data.draft.config;
          refreshDraftStatus();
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
          if (state.configure || (docked && data.kind === "ovs")) showView("draft");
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
          if (openDatasetFor && streams.length && activeManualRun(project)?.id===openDatasetFor) {
            openDatasetFor=null;datasetButton.onclick();
          }
        }
        renderSummary(summary, data);
        if (graphs) graphs.hidden = !data.tap;
        flowTabs.hidden = data.kind !== "device";
        if (data.kind === "device" && !overview.hidden) updateFlow(data);
        if (capture && !data.capturing && state.model?.capturing) captureFeedback.hidden = true;
        showCapture(data);
        showTopology(data);
        if (data.kind !== "device" && !overview.hidden) renderDetails(detailBody, data);
        state.model = data;
        warning.hidden = true;
      } catch (error) {
        warning.hidden = false;
        warning.textContent = "Данные недоступны. " + error.message;
      }
      if (panelOpen()) state.timer = setTimeout(update, 1500);
    }
    if (activeManualRun(project)) recordingGuard(true);
    update();
  }

  document.addEventListener("dblclick", event => {
    const project = ovsProject();
    const target = event.target instanceof Element && event.target.closest("svg g.node[node_id], svg g.link[link_id]");
    if (!project || !target) return;
    const node = target.getAttribute("node_id");
    event.preventDefault();
    event.stopImmediatePropagation();
    inspectElement(project[1], node ? "node" : "link", node || target.getAttribute("link_id"));
  }, true);

  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || document.querySelector(activeLinkTool)) return;
    const project = ovsProject();
    const target = event.target.closest?.("svg#map g.node[node_id]");
    const id = target?.getAttribute("node_id");
    if (project && id)
      inspectElement(project[1], "node", id);
    else if (project && event.target.closest?.("svg#map g.link[link_id]")) {
      const link = event.target.closest("svg#map g.link[link_id]");
      inspectElement(project[1], "link", link.getAttribute("link_id"));
    }
  });

  let lastWheelZoom = -Infinity;
  document.addEventListener("wheel", event => {
    if (!ovsProject() || !observedMap?.isConnected || !event.ctrlKey || !event.deltaY ||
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
        !ovsProject()) return;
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
