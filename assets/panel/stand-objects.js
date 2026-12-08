/* Object inspection and configuration for the stand console. */
(() => {
  "use strict";
  const copy = value => structuredClone(value);
  const topology = globalThis.GooseTopology || (typeof require === "function" && require("./stand-topology.js"));
  function portInfo(ctx, name) {
    return topology.port({...ctx.stand,nodes:ctx.stand?.nodes || ctx.nodes},name,ctx.matrix);
  }
  function portCaption(ctx, name) {
    const info = portInfo(ctx,name), box = el("span",info.label,"gs-port-caption");
    box.append(el("small",info.system,"gp-muted"));
    return box;
  }
  const unknown = "Нет данных";
  const labels = {
    mode:"Режим VLAN", tag:"VID", trunks:"Разрешённые VID", priority_tags:"Вывод priority-tagged кадров",
    rate:"Входной лимит, кбит/с", burst:"Входная микропачка, кбит", output:"Выход зеркала",
    ingress:"Зеркало входящего трафика", egress:"Зеркало исходящего трафика", mirror:"Зеркало",
    appid:"APPID", destination_mac:"MAC получателя", gocb_ref:"gocbRef", dataset_ref:"datSet",
    go_id:"goID", conf_rev:"confRev", enabled:"VLAN включён", vid:"VID", pcp:"PCP",
    profile_kind:"Профиль времени", retransmission_intervals_ms:"Интервалы после события, мс",
    tal_ms:"TAL, мс", steady_interval_ms:"T0 в покое, мс", stream_id:"Поток",
    dataset:"Сигналы DataSet", name:"Имя", type:"Тип", initial:"Начальное значение",
    publications:"Публикации", subscriptions:"Подписки", publisher:"Издатель",
  };
  const hints = {
    t1:"Минимальный интервал повторной отправки GOOSE сразу после события.",
    t0:"Период фоновой повторной отправки GOOSE в установившемся режиме.",
    tal:"Время жизни сообщения у подписчика до фиксации потери связи; эталонное значение задаётся GOOSE-профилем проекта.",
  };
  const route = ctx => "/node/" + encodeURIComponent(ctx.node.node_id ?? ctx.node.id);
  const initial = ctx => ({config:copy(ctx.detail?.initial ?? ctx.node?.config ?? {}),operation:null});
  const readOnly = ctx => !["ovs","device"].includes(ctx.node?.kind) || (ctx.node.kind === "ovs" && ctx.section !== "vlan");
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(text, action) {
    const btn = el("button",text,"gp-secondary"); btn.type = "button"; btn.onclick = action; return btn;
  }
  function block(host, heading) {
    const area = el("section",null,"gs-object-block");
    area.append(el("h3",heading)); host.append(area); return area;
  }
  function table(host, titles) {
    const t = el("table",null,"gp-property-table gs-object-table");
    const row = t.createTHead().insertRow();
    titles.forEach(t => row.append(el("th",t)));
    host.append(t);
    return t.createTBody();
  }
  function cellRow(body, values) {
    const row = body.insertRow();
    for (const val of values) row.insertCell().textContent = val ?? unknown;
  }
  function list(host, entries) {
    const dl = el("dl",null,"gs-object-facts");
    for (const [label,value] of entries) dl.append(el("dt",label),el("dd",value ?? unknown));
    host.append(dl);
  }
  function edit(host, label, value, change, spec={}) {
    const wrapper = el("label",null,"gp-field");
    const caption = el("span",label);
    if (spec.hint) { caption.title = spec.hint; caption.append(el("small"," ⓘ")); }
    const control = el(spec.choices ? "select" : "input");
    if (spec.choices) for (const option of spec.choices) control.add(new Option(option,option));
    else control.type = spec.type || "text";
    if (spec.type === "checkbox") control.checked = value;
    else control.value = value ?? "";
    for (const attr of ["min","max","step","pattern","maxLength","title"]) if (spec[attr] != null) control[attr] = spec[attr];
    control.disabled = Boolean(spec.disabled);
    if (!spec.disabled) control.addEventListener(spec.choices || spec.type === "checkbox" ? "change" : "input",
      () => change(spec.type === "checkbox" ? control.checked : spec.type === "number"
        ? (Number.isFinite(control.valueAsNumber) ? control.valueAsNumber : null) : control.value));
    wrapper.append(caption,control); host.append(wrapper); return control;
  }
  const grid = host => { const g = el("div",null,"gs-object-grid"); host.append(g); return g; };
  const mac = ctx => ctx.node.mac || unknown;
  function adjacentPort(ctx) {
    const nodeId = ctx.node.node_id ?? ctx.node.id;
    const entry = Object.entries(ctx.stand?.ports || {}).find(([,edge]) => edge.peer_node_id === nodeId);
    return (ctx.matrix?.ports || []).find(r => entry ? r.port === entry[0] : r.peer === ctx.node.name);
  }
  function deviceRole(cfg) {
    const pub = Boolean(cfg?.publications?.length), sub = Boolean(cfg?.subscriptions?.length);
    if (pub && sub) return "Издатель + подписчик";
    return pub ? "Издатель" : sub ? "Подписчик" : "Не настроено";
  }
  const active = rows => (rows || []).filter(r => r.status === "active").length;
  function devSummary(cfg, telemetry) {
    const tagged = [...(cfg?.publications || []), ...(cfg?.subscriptions || [])].map(s =>
      s.goose.vlan.enabled ? `VID ${s.goose.vlan.vid} / PCP ${s.goose.vlan.pcp}` : "Без метки");
    const states = (telemetry?.subscriptions || []).map(s => s.status);
    const subCount = cfg?.subscriptions?.length || 0;
    const tal = !subCount ? "Нет подписок" : !telemetry?.available ? unknown : states.includes("expired") ? "Истёк TAL" :
      states.length === subCount && states.every(s => s === "active") ? "Подписки активны" : "Ожидание данных";
    return [["Роль",deviceRole(cfg)],["Активные публикации",telemetry?.available ? `${active(telemetry.publications)} из ${cfg.publications.length}` : unknown],
      ["Активные подписки",telemetry?.available ? `${active(telemetry.subscriptions)} из ${subCount}` : unknown],
      ["Маркировка",[...new Set(tagged)].join(" · ") || "—"],["TAL-надзор",tal]];
  }
  function bgEntries(ctx) {
    const b = ctx.background || ctx.node.background || {};
    const status = {running:"Работает",idle:"Простой",stopped:"Остановлен",unknown:unknown};
    const link = adjacentPort(ctx);
    const q = link?.config?.pcp_to_queue?.[b.pcp];
    return [["Состояние",status[b.state] || unknown],["Получатель",b.target_name ?? unknown],
      ["Класс трафика",b.pcp == null ? unknown : `PCP ${b.pcp}${q == null ? "" : ` → Q${q}`}`],
      ["Размер кадра",b.frame_bytes == null ? unknown : `${b.frame_bytes} Б`],
      ["Верхний лимит контейнера",b.limit_bps == null ? unknown : (b.limit_bps / 1e6).toLocaleString("ru-RU") + " Мбит/с"]];
  }
  const dockRates = new Map();
  function portRate(nodeId,port,counters) {
    const key = nodeId + "/" + port;
    const reading = counters?.ports?.[port]?.tx_bytes;
    const at = counters?.sampled_at;
    if (counters?.paused || !Number.isFinite(reading) || !Number.isFinite(at)) {
      dockRates.delete(key);
      return null;
    }
    const old = dockRates.get(key);
    if (old?.at === at && old.reading === reading) return old.rate;
    const seconds = at - (old?.at ?? at);
    const rate = old && seconds > 0 && seconds <= 4 && reading >= old.reading
      ? (reading - old.reading) * 8 / seconds / 1e6 : null;
    dockRates.set(key,{at,reading,rate});
    return rate;
  }
  function renderDock(host, ctx) {
    host.replaceChildren();
    const head = el("div",null,"gs-object-dock-head");
    const close = button("×",ctx.closeDock); close.setAttribute("aria-label","Закрыть карточку осмотра");
    head.append(el("h2",ctx.node.name),close); host.append(head);
    if (ctx.node.kind === "ovs") {
      list(host,[["Мост",ctx.node.name],["Системное имя",ctx.node.bridge],["Сеть проекта",ctx.summary || unknown]]);
      const body = table(host,["Порт · сосед","TX L2, Мбит/с","Сбросы"]);
      for (const r of ctx.matrix?.ports || []) {
        if (r.bridge !== ctx.node.bridge) continue;
        const c = ctx.counters?.ports?.[r.port];
        const speed = portRate(ctx.node.node_id ?? ctx.node.id,r.port,ctx.counters);
        const readable = speed == null ? (ctx.counters?.paused ? "Пауза" : "—") : speed.toLocaleString("ru-RU",{maximumFractionDigits:4});
        const row = body.insertRow();
        row.insertCell().append(portCaption(ctx,r.port));
        row.insertCell().textContent=readable; row.insertCell().textContent=c?.drops ?? unknown;
      }
    } else if (ctx.node.kind === "device") {
      list(host,devSummary(ctx.detail?.initial || ctx.node.config,ctx.detail?.telemetry));
    } else if (ctx.node.kind === "background") list(host,bgEntries(ctx).slice(0,3));
    else list(host,[["Тип узла GNS3",ctx.node.node_type],["Состояние",ctx.node.status]]);
    if (["device","background","ovs"].includes(ctx.node.kind)) host.append(button("Настроить →",ctx.configure));
  }
  function format(v) {
    if (v == null) return "—";
    if (typeof v === "boolean") return v ? "Да" : "Нет";
    if (Array.isArray(v)) return v.map(format).join(", ") || "—";
    if (typeof v === "object") return Object.entries(v).map(([k,a]) => (labels[k] || k) + " " + format(a)).join(" · ");
    return String(v);
  }
  function same(a,b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== "object" || typeof b !== "object" || Array.isArray(a) !== Array.isArray(b)) return false;
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length && keys.every(k => Object.hasOwn(b,k) && same(a[k],b[k]));
  }
  function rows(ctx) {
    const out = [];
    const push = (label,a,b,object=ctx.node.name) => {
      const row={object, parameter:label, before:format(a), after:format(b)};
      out.push(row);
      return row;
    };
    function mirrorValue(value) {
      if (typeof value === "string") return portInfo(ctx,value).label;
      if (Array.isArray(value)) return value.map(mirrorValue);
      if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k,v])=>[k,mirrorValue(v)]));
      return value;
    }
    function walk(a,b,path) {
      if (same(a,b)) return;
      const streamPath=ctx.node.kind==="device" && (path[0]===labels.publications || path[0]===labels.subscriptions);
      if (streamPath && path.length===2 && (a==null || b==null) && Array.isArray((a || b)?.dataset)) {
        const {dataset,...fields}=a || b;
        push(path.join(" · "),a && fields,b && fields);
        walk(a ? dataset : [],b ? dataset : [],[...path,labels.dataset]);
        return;
      }
      if (Array.isArray(a) && Array.isArray(b) && a.every(x => x && typeof x === "object") && b.every(x => x && typeof x === "object")) {
        const key = x => x.stream_id ?? x.name;
        const old = new Map(a.map(x => [key(x),x])), next = new Map(b.map(x => [key(x),x]));
        for (const k of new Set([...old.keys(),...next.keys()])) walk(old.get(k),next.get(k),[...path,k]);
        const oldOrder=a.map(key).filter(k=>next.has(k)), newOrder=b.map(key).filter(k=>old.has(k));
        if (!same(oldOrder,newOrder)) push(path.join(" · ")+" · Порядок",oldOrder,newOrder);
      } else if (a && b && typeof a === "object" && typeof b === "object" && !Array.isArray(a) && !Array.isArray(b)) {
        for (const k of new Set([...Object.keys(a),...Object.keys(b)])) walk(a[k],b[k],[...path,labels[k] || k]);
      } else if (ctx.node.kind === "ovs" && path[0] === "ports" && path.length > 2) {
        push(path.slice(2).join(" · "),a,b,portInfo(ctx,path[1]).label);
      } else {
        const portRef = ctx.node.kind === "ovs" && path[0] === labels.mirror;
        const row=push(path.join(" · "),portRef ? mirrorValue(a) : a,portRef ? mirrorValue(b) : b);
        if (streamPath && path.length===4 && path[2]===labels.dataset && (a==null || b==null)) {
          row.dataset={scope:path.slice(0,2).join(" · "),operation:a==null?"added":"removed"};
        }
      }
    }
    if (ctx.value.invalidText != null) push("JSON", "Корректный документ", ctx.value.invalidText);
    walk(ctx.base.config,ctx.value.config,[]);
    const op = ctx.value.operation;
    if (op) push(op.kind==="add"?"Создание порта":"Удаление порта",op.kind==="add"?null:op.name,op.kind==="remove"?null:op.name);
    return out;
  }
  function compactPreview(rows) {
    const groups=new Map();
    for (const row of rows) {
      if (!row.dataset) continue;
      const {scope,operation}=row.dataset;
      if (!groups.has(scope)) groups.set(scope,{scope,added:0,removed:0,rows:[]});
      const group=groups.get(scope);
      group.rows.push(row);
      group[operation]++;
    }
    // Keep small edits directly visible in the ordinary diff table.
    const datasetGroups=[...groups.values()].filter(group=>group.rows.length>=8);
    const folded=new Set(datasetGroups.flatMap(group=>group.rows));
    return {rows:rows.filter(row=>!folded.has(row)),datasetGroups};
  }
  const affected = ctx => {
    const a = ctx.base.config.publications || [], b = ctx.value.config.publications || [];
    return [...new Set([...a,...b].map(s=>s.stream_id))].filter(id => !same(a.find(s=>s.stream_id===id),b.find(s=>s.stream_id===id)));
  };
  function warnings(ctx) {
    const result = [];
    if (ctx.node.kind === "device") {
      const before = ctx.base.config, after = ctx.value.config;
      const pubsChanged = !same(before.publications,after.publications);
      const subsChanged = !same(before.subscriptions,after.subscriptions);
      if (pubsChanged || subsChanged) {
        const published = new Set([...before.publications,...after.publications].map(s=>s.stream_id));
        const receivers = (ctx.nodes || []).filter(n => n.config?.subscriptions?.some(s =>
          s.publisher === before.device.device_id && published.has(s.stream_id))).map(n => n.name);
        const interruption = "При перезапуске работающего устройства прервутся все его публикации. Возможен таймаут TAL. " +
          (receivers.length ? "Затронутые подписчики: " + receivers.join(", ") + "." : "Подписчики в проекте не найдены.");
        if (pubsChanged) result.push("Изменяется конфигурация публикаций. " + interruption);
        if (subsChanged) {
          let warning = "Изменение подписок перезапустит приёмник этого устройства. В момент перезапуска возможна кратковременная индикация таймаута TAL.";
          if (!pubsChanged && published.size) warning += " " + interruption;
          result.push(warning);
        }
      }
      const pubs = ctx.value.config.publications || [];
      const peers = (ctx.nodes || []).filter(n => n.node_id !== ctx.node.node_id).flatMap(n => n.config?.publications || []);
      for (const pub of pubs) if ([...pubs,...peers].some(other => other !== pub && other.goose.appid === pub.goose.appid)) {
        result.push(`${pub.stream_id}: APPID ${hex(pub.goose.appid)} также задан у другой публикации.`);
      }
    } else if (ctx.node.kind === "ovs") {
      const op = ctx.value.operation;
      if (op?.kind === "add") result.push("Будет создан свободный TAP "+op.name+" на мосту "+ctx.node.name+". Новый порт добавится в конец списка GNS3. До включения его в профиль проекта предстартовая проверка может обнаружить дополнительный выход.");
      if (op?.kind === "remove") result.push("Будет удалён дополнительный TAP "+portInfo(ctx,op.name).label+" ("+op.name+") из OVS и Cloud. Перед записью сервер проверит подключение, QoS и зеркало.");
      for (const [p,old] of Object.entries(ctx.base.config.ports || {})) {
        const cfg = ctx.value.config.ports?.[p];
        if (!cfg) continue;
        const name = portInfo(ctx,p).label + " (" + p + ")";
        if (old.priority_tags === "always" && cfg.priority_tags !== "always") result.push(`${name}: отключение priority-tags=always вызовет отказ предстартовой проверки.`);
        const removed = ctx.value.operation?.kind === "remove" && ctx.value.operation.name === p;
        if (!removed && cfg.mode === old.mode && cfg.tag === old.tag && same(cfg.trunks,old.trunks)) continue;
        const peerId = ctx.stand?.ports?.[p]?.peer_node_id;
        const adjacentNode = (ctx.nodes || []).find(n=>n.node_id===peerId);
        const peer = adjacentNode?.name || ctx.matrix?.ports?.find(r => r.port === p && r.bridge === ctx.node.bridge)?.peer;
        const peers = new Set((ctx.detail?.port_inventory || []).find(r=>r.name===p)?.peers?.map(x=>x.name) || []);
        if (peer) peers.add(peer);
        if (peers.size) {
          result.push(`${name}: возможен разрыв связности. Затронутые соседи: ${[...peers].join(", ")}.`);
          const betweenSwitches = adjacentNode ? adjacentNode.kind === "ovs" : ctx.nodes?.some(n=>n.kind === "ovs" && peers.has(n.name));
          if (betweenSwitches) result.push(`${name}: изменение может разорвать весь межкоммутаторный канал.`);
        }
      }
    }
    return result;
  }
  function hex(value) {
    return Number.isInteger(value) ? "0x" + value.toString(16).toUpperCase().padStart(4,"0") : String(value ?? "");
  }
  function validate(ctx) {
    if (ctx.value.invalidText != null) return ["Проверьте синтаксис и структуру JSON."];
    const cfg = ctx.value.config;
    if (!cfg || typeof cfg !== "object" || Array.isArray(cfg)) return ["Ожидается объект конфигурации."];
    const errors = [];
    if (ctx.node.kind === "device") {
      if (!Array.isArray(cfg.publications) || !Array.isArray(cfg.subscriptions)) return ["Требуются коллекции публикаций и подписок."];
      if (cfg.publications.length>64) errors.push("Публикаций: "+cfg.publications.length+". Допустимо не более 64.");
      if (cfg.subscriptions.length>64) errors.push("Подписок: "+cfg.subscriptions.length+". Допустимо не более 64.");
      const ids=new Set(), addresses=new Set(), refs=new Set();
      for (const group of ["publications","subscriptions"]) for (const s of cfg[group]) {
        const g = s?.goose, t = g?.timing, v = g?.vlan;
        const bounded = (n,min,max) => Number.isInteger(n) && n >= min && n <= max;
        if (!g || !v || !t || !Array.isArray(s.dataset)) { errors.push("Неполная структура потока."); continue; }
        if (!validId(s.stream_id)||!validId(s.publisher)) errors.push("Для потока и издателя нужны идентификаторы длиной 1–64 символа.");
        if ((group==="publications")!==(s.publisher===cfg.device.device_id)) errors.push(s.stream_id+": публикация принадлежит своему устройству, подписка — другому издателю.");
        if (!/^01:0c:cd:01:0[01]:[0-9a-f]{2}$/i.test(g.destination_mac)) errors.push(s.stream_id+": проверьте multicast MAC МЭК 61850.");
        if (![g.gocb_ref,g.dataset_ref,g.go_id].every(x=>typeof x==="string"&&/^[!-~]{1,129}$/.test(x))) errors.push(s.stream_id+": ссылки и goID должны содержать 1–129 печатных ASCII-символов без пробелов.");
        if (!bounded(g.conf_rev,1,4294967295)) errors.push(s.stream_id+": confRev 1–4 294 967 295.");
        const address=String(g.destination_mac).toLowerCase()+"/"+g.appid;
        if (ids.has(s.stream_id)||addresses.has(address)||refs.has(g.gocb_ref)) errors.push(s.stream_id+": повтор stream_id, MAC/APPID или gocbRef.");
        ids.add(s.stream_id);addresses.add(address);refs.add(g.gocb_ref);
        if (!s.dataset.length||s.dataset.length>128) errors.push(s.stream_id+": в DataSet "+s.dataset.length+" сигналов. Допустимо от 1 до 128.");
        if (new Set(s.dataset.map(f=>f.name)).size!==s.dataset.length) errors.push(s.stream_id+": имена сигналов DataSet должны быть уникальны.");
        for(const f of s.dataset){const error=valueError(f);if(error)errors.push(s.stream_id+" · "+f.name+": "+error);}
        if (!bounded(g.appid,0,65535)) errors.push(s.stream_id + ": APPID от 0x0000 до 0xFFFF.");
        if (!bounded(v.vid,0,4094) || !bounded(v.pcp,0,7) || (!v.enabled && (v.vid !== 0 || v.pcp !== 0))) errors.push(s.stream_id + ": VID 0–4094, PCP 0–7, без метки оба равны 0.");
        const schedule = Array.isArray(t.retransmission_intervals_ms) ? [...t.retransmission_intervals_ms,t.steady_interval_ms] : [];
        if (schedule.length < 2 || schedule.length>1025 || !schedule.every(n=>bounded(n,1,2147483647)) ||
            !bounded(t.tal_ms,1,4294967295)) {
          errors.push(s.stream_id + ": задайте 1–1024 интервала повторов. Каждый интервал и T0 — 1–2 147 483 647 мс, TAL — 1–4 294 967 295 мс.");
        } else if (t.tal_ms <= Math.max(...schedule)) {
          errors.push(s.stream_id + ": TAL должен быть строго больше T0 и каждого интервала повторов. Минимальный TAL — "+(Math.max(...schedule)+1)+" мс.");
        } else if (t.profile_kind === "nps" && schedule.some((n,i)=>i>0 && n<schedule[i-1])) {
          errors.push(s.stream_id + ": для профиля НПС интервалы повторов до T0 включительно должны идти по возрастанию или совпадать.");
        }
      }
    } else if (ctx.node.kind === "ovs") {
      const op = ctx.value.operation;
      if (op && !same(cfg,ctx.base.config)) errors.push("Примените настройки моста и изменение состава портов по отдельности.");
      if (op && !/^tap-[a-z0-9][a-z0-9_-]{0,10}$/.test(op.name)) errors.push("Введите допустимое имя TAP длиной до 15 символов.");
      if (op && !["add","remove"].includes(op.kind)) errors.push("Для состава портов доступны создание и удаление.");
      if (op?.kind === "add" && (Object.hasOwn(cfg.ports || {},op.name) || ctx.stand?.ports?.[op.name] ||
          ctx.detail?.port_inventory?.some(p=>p.name===op.name || p.label===op.name))) errors.push("Порт "+op.name+" уже существует.");
      if (op?.kind === "remove") {
        const reason=removeReason(ctx,op.name);
        if(reason) errors.push(reason);
      }
      for (const [p,v] of Object.entries(cfg.ports || {})) {
        if (same(v,ctx.base.config.ports?.[p])) continue;
        const vid = n => Number.isInteger(n) && n >= 0 && n <= 4094;
        if (!v || !Array.isArray(v.trunks) || !v.trunks.every(vid) || new Set(v.trunks).size !== v.trunks.length || (v.mode === "trunk" ? v.tag !== null : !vid(v.tag))) errors.push(p + ": допустимые VID 0–4094, список без повторов.");
        if (v && ["rate","burst"].some(k => v[k] !== ctx.base.config.ports?.[p]?.[k] && (!Number.isInteger(v[k]) || v[k] < 0 || v[k] > 2147483647))) errors.push(p + ": входное ограничение 0–2 147 483 647.");
      }
    }
    return errors;
  }
  async function prepare(ctx) {
    const errs = validate(ctx);
    if (errs.length) throw Error(errs.join("\n"));
    const document = {...compactPreview(rows(ctx)),warnings:warnings(ctx),raw:ctx.value.config};
    const url = route(ctx), cfg = copy(ctx.value.config);
    if (ctx.node.kind === "device") {
      const checked = await ctx.request(url,{config:cfg,validate_only:true});
      if (checked.errors?.length) throw Error(checked.errors.join("\n"));
      return {...document,config:cfg,revision:ctx.detail.draft.revision};
    }
    if (ctx.node.kind !== "ovs") throw Error("Только чтение.");
    if (ctx.value.operation) return {...document,raw:copy(ctx.value.operation),operation:copy(ctx.value.operation)};
    const body = {config:cfg,revision:ctx.detail.ovs_revision};
    const checked = await ctx.request(url+"/ovs",{...body,preview:true});
    return {...document,body,raw:checked};
  }
  async function apply(ctx,plan) {
    const url = route(ctx);
    if (readOnly(ctx)) throw Error("Только чтение.");
    if (ctx.node.kind === "device") {
      const errors = validate(ctx);
      if (errors.length) throw Error(errors.join("\n"));
      if (!same(plan.config,ctx.value.config)) throw Error("Черновик изменился. Откройте предпросмотр заново.");
      const current = await ctx.request(url);
      if (!same(current.initial,ctx.base.config)) throw Error("Конфигурация устройства изменилась. Перечитайте состояние.");
      const cfg = plan.config;
      let revision = current.draft.revision;
      if (!same(current.draft.config,cfg)) {
        if (revision !== plan.revision) throw Error("Серверный черновик изменился. Перечитайте состояние.");
        const saved = await ctx.request(url,{config:cfg,revision});
        if (saved.errors?.length) throw Error(saved.errors.join("\n"));
        revision = saved.revision;
      }
      const checked = await ctx.request(url+"/topology",{preview_config:revision});
      const shown = (ctx.nodes || []).filter(n => n.config?.subscriptions?.some(s =>
        s.publisher === ctx.base.config.device.device_id && affected(ctx).includes(s.stream_id))).map(n=>n.name);
      if (checked.devices.some(n=>n.name!==ctx.node.name && !shown.includes(n.name))) throw Error("Список затронутых подписчиков изменился. Перечитайте состояние перед применением.");
      return ctx.request(url+"/topology",{apply_config:revision,preview_token:checked.token});
    }
    if (plan.operation) {
      if (!same(plan.operation,ctx.value.operation)) throw Error("Состав портов в черновике изменился. Откройте предпросмотр заново.");
      const errors = validate(ctx);
      if(errors.length) throw Error(errors.join("\n"));
      if(ctx.lock?.blocked || ctx.lock?.status_known===false) throw Error("Действует блокировка пульта.");
      const {kind,name} = plan.operation;
      return ctx.request(url+(kind==="add"?"/ovs-port":"/ovs-port-remove"),{name});
    }
    return ctx.request(url+"/ovs",plan.body);
  }

  function showJson(host, value) {
    const pane = el("details",null,"gs-object-json");
    pane.append(el("summary","Полный JSON"),el("pre",JSON.stringify(value,null,2)));
    host.append(pane);
  }
  function rawConfig(host,ctx,update) {
    const wrap = el("details",null,"gs-object-json");
    const code = el("textarea");
    code.setAttribute("aria-label","Полный JSON конфигурации"); code.spellcheck = false;
    code.value = ctx.value.invalidText ?? JSON.stringify(ctx.value.config,null,2);
    if (ctx.value.invalidText != null) wrap.open = true;
    let edited = false;
    wrap.ontoggle = () => {
      if (wrap.open && !edited) code.value = ctx.value.invalidText ?? JSON.stringify(ctx.value.config,null,2);
      if (!wrap.open && edited && ctx.value.invalidText == null) update(()=>{},true);
    };
    const error = el("p",null,"gp-error");
    code.oninput = () => {
      edited = true;
      try {
        const next = JSON.parse(code.value);
        const base = ctx.base.config;
        if (!next || typeof next !== "object" || Array.isArray(next)) throw Error("Ожидается JSON-объект.");
        if (ctx.node.kind === "device") {
          if (!Array.isArray(next.publications) || !Array.isArray(next.subscriptions)) throw Error("Требуются коллекции публикаций и подписок.");
          if (!same(Object.keys(base).sort(),Object.keys(next).sort()) ||
              Object.keys(base).some(k => k !== "publications" && k !== "subscriptions" && !same(base[k],next[k]))) {
            throw Error("В пульте доступны изменения публикаций и состава подписок. Прочие поля runtime показаны для чтения.");
          }
          if ([...next.publications,...next.subscriptions].some(s=>!s?.goose?.timing || !s.goose.vlan || !Array.isArray(s.dataset))) throw Error("Проверьте структуру потоков.");
          const known = (ctx.nodes || []).flatMap(n => n.config?.publications || []);
          if (next.subscriptions.some(s=>![...known,...base.subscriptions].some(original=>same(s,original)))) throw Error("Параметры подписки определяются публикацией. Выберите исходный поток.");
        } else if (!next.ports || !same(Object.keys(next.ports).sort(),Object.keys(base.ports).sort()) ||
                   Object.values(next.ports).some(p=>!p || !Array.isArray(p.trunks)) ||
                   (next.mirror != null && (!Array.isArray(next.mirror.ingress) || !Array.isArray(next.mirror.egress)))) {
          throw Error("Проверьте состав портов моста и структуру зеркалирования.");
        }
        error.textContent = "";
        update(d => { d.config = next; delete d.invalidText; });
      } catch (e) {
        error.textContent = e.message; update(d=>{d.invalidText = code.value;});
      }
    };
    wrap.append(el("summary","Полный JSON конфигурации"),code,error); host.append(wrap);
  }
  const signalDefaults={BOOLEAN:false,INT32:0,FLOAT32:0,QUALITY:0,UTC_TIME:"0000000000000000"};
  const validId=n=>typeof n==="string" && /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(n);
  function checkedSignals(dataset, additions) {
    if(dataset.length+additions.length>128)throw Error("Допустимо не более 128 сигналов в DataSet.");
    const names=new Set(dataset.map(r=>r.name));
    for(const field of additions) {
      if(!validId(field.name))throw Error("Имя сигнала должно содержать 1–64 символа: латиницу, цифры, точку, дефис или подчёркивание.");
      if(names.has(field.name))throw Error("Имя сигнала уже используется: "+field.name);
      names.add(field.name);
    }
    return additions;
  }
  function measurement(dataset, base) {
    const name=base.trim();
    if(!name)throw Error("Введите базовое имя измерения.");
    return checkedSignals(dataset,[["val","FLOAT32"],["q","QUALITY"],["t","UTC_TIME"]].map(([key,type])=>
      ({name:name+"."+key,type,initial:signalDefaults[type]})));
  }
  function runtimeStream(source) {
    return {stream_id:source.stream_id,publisher:source.publisher,goose:copy(source.goose),dataset:copy(source.dataset)};
  }
  function newStream(catalog,cfg,external=false) {
    const profile=catalog?.project_profile, pool=profile?.address_pool;
    if(!profile?.template?.goose?.timing||!pool)throw Error("В проекте недоступен GOOSE-профиль для нового потока.");
    const occupied=profile.occupied??{}, locals=[...(catalog.streams||[]),...cfg.publications,...cfg.subscriptions];
    const ids=new Set([...(occupied.stream_ids||[]),...locals.map(s=>s.stream_id)]);
    const refs=new Set([...(occupied.gocb_refs||[]),...locals.map(s=>s.goose.gocb_ref)]);
    const appids=new Set([...(occupied.appids||[]),...locals.map(s=>s.goose.appid)]);
    const macs=new Set([...(occupied.macs||[]),...locals.map(s=>s.goose.destination_mac)].filter(Boolean).map(m=>m.toLowerCase()));
    function free(first,last,taken,key) {
      if(!Number.isSafeInteger(pool.step)||pool.step<=0)throw Error("В GOOSE-профиле задан неверный шаг адресов.");
      for(const [low,high] of [[first,last],[0,first-1]]) for(let i=low;i<=high;i+=pool.step)if(!taken.has(key(i)))return key(i);
      throw Error("Нет свободного адреса в диапазоне GOOSE-профиля.");
    }
    const appid=free(pool.appid_first,pool.appid_last,appids,i=>i);
    const mac=free(pool.mac_first,pool.mac_last,macs,i=>pool.mac_prefix.toLowerCase()+i.toString(16).padStart(2,"0"));
    const owner=external?"external":cfg.device.device_id;
    let number=0,id,ref,ds;
    do{
      const suffix=".stream-"+(++number);
      id=owner.slice(0,64-suffix.length)+suffix;
      ref=owner+"/LLN0$GO$gcb"+number;ds=owner+"/LLN0$DataSet"+number;
    }while(ids.has(id)||refs.has(ref)||locals.some(s=>s.goose.dataset_ref===ds));
    const s=runtimeStream(profile.template);
    Object.assign(s,{publisher:external?"":owner,stream_id:id});
    Object.assign(s.goose,{appid,destination_mac:mac,gocb_ref:ref,dataset_ref:ds,go_id:id,conf_rev:1});
    s.dataset=[{name:"signal_1",type:"BOOLEAN",initial:false}];
    return s;
  }
  function subscriberInfo(ctx,stream) {
    const rows=(ctx.nodes||[]).filter(n=>n.config?.subscriptions?.some(s=>s.publisher===stream.publisher&&s.stream_id===stream.stream_id));
    let observed=0,live=0;
    for(const n of rows) {
      const t=ctx.peerTelemetry?.[n.node_id]??n.telemetry;
      const sub=t?.available&&t.subscriptions?.find(s=>s.stream===stream.stream_id);
      if(sub){observed++;if(sub.status==="active")live++;}
    }
    return "Подписчики: "+rows.length+(observed?" · по TAL активны "+live+" из "+observed+(observed<rows.length?" проверенных":""):"");
  }
  function valueError(f) {
    const v=f.initial;
    if(!validId(f.name))return "Имя сигнала: 1–64 допустимых символа.";
    switch(f.type){
      case "BOOLEAN":return typeof v==="boolean"?null:"BOOLEAN: true или false.";
      case "INT32":return Number.isInteger(v)&&v>=-2147483648&&v<=2147483647?null:"INT32 вне допустимого диапазона.";
      case "FLOAT32":return Number.isFinite(v)&&Math.abs(v)<=3.4028234663852886e38?null:"FLOAT32 вне допустимого диапазона.";
      case "QUALITY":return Number.isInteger(v)&&v>=0&&v<=8191?null:"QUALITY: целое число 0–8191.";
      case "UTC_TIME":return typeof v==="string"&&/^[a-f\d]{16}$/i.test(v)?null:"UTC_TIME: ровно 16 шестнадцатеричных цифр.";
      default:return "Неизвестный тип сигнала.";
    }
  }
  const fieldPrefixes={BOOLEAN:"signal_",INT32:"integer_",FLOAT32:"value_",QUALITY:"quality_",UTC_TIME:"time_",MEASUREMENT:"measurement_"};
  function generateFields(dataset,{type,count,prefix,initial}) {
    const triplet=type==="MEASUREMENT";
    if(!triplet&&!Object.hasOwn(signalDefaults,type))throw Error("Выберите тип сигнала.");
    if(!Number.isSafeInteger(count)||count<1)throw Error("Количество должно быть целым числом от 1.");
    const width=triplet?3:1, free=128-dataset.length;
    if(count>Math.floor(free/width)){
      const total=dataset.length+count*width;
      throw Error("Превышен лимит 128 сигналов. "+(Number.isSafeInteger(total)?"Получится строк: "+total+". ":"")+"Свободно: "+free+".");
    }
    if(!validId(prefix))throw Error("Введите префикс имени из допустимых символов.");
    const valueType=triplet?"FLOAT32":type;
    const error=valueError({name:"field",type:valueType,initial});
    if(error)throw Error(error);
    const taken=new Set(dataset.map(field=>field.name)), result=[];
    for(let i=1;result.length<count*width;i++){
      const base=prefix+i, fields=triplet
        ? [{name:base+".val",type:"FLOAT32",initial},{name:base+".q",type:"QUALITY",initial:signalDefaults.QUALITY},
           {name:base+".t",type:"UTC_TIME",initial:signalDefaults.UTC_TIME}]
        : [{name:base,type,initial}];
      if(fields.some(field=>taken.has(field.name)))continue;
      result.push(...fields);
    }
    return checkedSignals(dataset,result);
  }
  function removeByPrefix(dataset,prefix) {
    return prefix ? dataset.filter(field=>!field.name.startsWith(prefix)) : dataset;
  }
  function initialEditor(host,type,initial,change,label="Начальное значение") {
    if(type==="BOOLEAN")return edit(host,label,String(initial),v=>change(v==="true"),{choices:["false","true"]});
    if(type==="UTC_TIME")return edit(host,label,initial,change,{maxLength:16});
    return edit(host,label,initial,change,{type:"number",step:type==="FLOAT32"?"any":1});
  }
  function batchControls(host,current,changeRows) {
    const tools=el("div",null,"gs-dataset-tools");
    const generator=el("details"), removal=el("details");
    generator.dataset.gooseGenerator="";removal.dataset.gooseBulkDelete="";
    generator.append(el("summary","Сгенерировать поля"));removal.append(el("summary","Удалить по префиксу"));
    tools.append(generator,removal);host.append(tools);
    const fields=grid(generator), opts={type:"BOOLEAN",count:1,prefix:fieldPrefixes.BOOLEAN,initial:false};
    const type=edit(fields,"Тип",opts.type,next=>{
      if(opts.prefix===fieldPrefixes[opts.type])prefix.value=opts.prefix=fieldPrefixes[next];
      opts.type=next;opts.initial=signalDefaults[next==="MEASUREMENT"?"FLOAT32":next];
      drawInitial();refresh();
    },{choices:[...Object.keys(signalDefaults),"MEASUREMENT"]});
    type.dataset.gooseType="";
    type.options[type.options.length-1].textContent="Измерение (val + q + t)";
    const count=edit(fields,"Количество",opts.count,v=>{opts.count=v;refresh();},{type:"number",min:1,step:1});
    count.dataset.gooseCount="";
    const prefix=edit(fields,"Префикс имени",opts.prefix,v=>{opts.prefix=v;refresh();},{maxLength:64});
    prefix.dataset.goosePrefix="";
    const initialHost=el("div");fields.append(initialHost);
    function drawInitial(){
      initialHost.replaceChildren();
      const triplet=opts.type==="MEASUREMENT";
      initialEditor(initialHost,triplet?"FLOAT32":opts.type,opts.initial,v=>{opts.initial=v;refresh();},
        triplet?"Начальное значение .val":"Начальное значение").dataset.gooseInitial="";
    }
    drawInitial();
    const capacity=el("p",null,"gs-batch-capacity"), preview=el("p",null,"gs-batch-preview");
    capacity.dataset.gooseCapacity="";preview.dataset.goosePreview="";preview.setAttribute("role","status");
    const generate=button("Добавить в черновик",()=>changeRows(dataset=>dataset.push(...generateFields(dataset,opts))));
    generate.dataset.gooseGenerate="";generator.append(capacity,preview,generate);
    const matchPrefix=edit(removal,"Префикс имени","",refresh,{maxLength:64});
    matchPrefix.dataset.gooseDeletePrefix="";
    const matches=el("p",null,"gs-batch-preview");matches.dataset.gooseDeleteCount="";matches.setAttribute("role","status");
    const remove=button("Удалить совпадения",()=>changeRows(dataset=>{
      const kept=removeByPrefix(dataset,matchPrefix.value);
      dataset.splice(0,dataset.length,...kept);
    }));
    remove.dataset.gooseDeleteMatches="";removal.append(matches,remove);
    function refresh(){
      const dataset=current();
      capacity.textContent="Свободно: "+(128-dataset.length)+" из 128.";
      try{
        const added=generateFields(dataset,opts);
        const range=added.length===1 ? added[0].name : added[0].name+" … "+added[added.length-1].name;
        preview.textContent=range+" · Добавится строк: "+added.length+". Итого: "+(dataset.length+added.length)+" из 128.";
        preview.classList.remove("gp-error");generate.disabled=false;
      }catch(e){preview.textContent=e.message;preview.classList.add("gp-error");generate.disabled=true;}
      const hits=dataset.length-removeByPrefix(dataset,matchPrefix.value).length;
      matches.textContent="Найдено совпадений: "+hits+" из "+dataset.length+".";
      remove.disabled=!hits;
    }
    refresh();
    return refresh;
  }
  function datasetEditor(host,current,set,editable) {
    const area=block(host,"DataSet");
    area.dataset.gooseDataset="";
    if(!editable){
      const body=table(area,["Имя","Тип","Начальное значение"]);body.parentElement.classList.add("gs-dataset");
      for(const field of current())cellRow(body,[field.name,field.type,format(field.initial)]);
      return;
    }
    const actions=el("div",null,"gs-device-actions"), form=el("div",null,"gs-measure-form"), error=el("span",null,"gp-error");
    error.setAttribute("role","status");
    const add=button("Добавить сигнал",()=>changeRows(dataset=>dataset.push(...generateFields(dataset,
      {type:"BOOLEAN",count:1,prefix:fieldPrefixes.BOOLEAN,initial:false}))));
    const macro=button("Добавить измерение",()=>{form.hidden=!form.hidden;macro.setAttribute("aria-expanded",String(!form.hidden));if(!form.hidden)base.focus();});
    form.hidden=true;macro.setAttribute("aria-expanded","false");
    const base=edit(form,"Базовое имя измерения","",()=>{},{maxLength:60});
    const submit=()=>{
      changeRows(dataset=>dataset.push(...measurement(dataset,base.value)));
    };
    base.onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();submit();}};
    form.append(button("Добавить три сигнала",submit));add.dataset.gooseSignal="";macro.dataset.gooseMeasure="";base.dataset.gooseBase="";form.lastChild.dataset.gooseInsert="";actions.append(add,macro);area.append(actions,form,error);
    const refresh=batchControls(area,current,changeRows);
    const body=table(area,["Имя","Тип","Начальное значение",""]);body.parentElement.classList.add("gs-dataset");
    function changeRows(change){
      try{
        set(stream=>change(stream.dataset));
        drawRows();refresh();error.textContent="";
      }catch(e){error.textContent=e.message;}
    }
    function drawRows(){
      body.replaceChildren();
      for(const [i,f] of current().entries()){
        const r=body.insertRow(), assign=(prop,v)=>set(s=>{s.dataset[i][prop]=v;});
        edit(r.insertCell(),"Имя сигнала",f.name,v=>{assign("name",v);refresh();},{maxLength:64});
        edit(r.insertCell(),"Тип сигнала",f.type,v=>changeRows(dataset=>Object.assign(dataset[i],{type:v,initial:signalDefaults[v]})),{choices:Object.keys(signalDefaults)});
        initialEditor(r.insertCell(),f.type,f.initial,v=>assign("initial",v));
        const del=button("Удалить",()=>changeRows(dataset=>dataset.splice(i,1)));del.setAttribute("aria-label","Удалить сигнал "+f.name);r.insertCell().append(del);
      }
    }
    drawRows();
  }
  function streamFields(host,stream,set,editable,external,ctx) {
    const g=stream.goose, vlan=g.vlan, timing=g.timing;
    const area=block(host,"Параметры GoCB"), id=grid(area);
    if(external)edit(id,"Издатель внешнего потока",stream.publisher,v=>set(s=>{s.publisher=v;}),{maxLength:64});
    edit(id,"stream_id",stream.stream_id,v=>set(s=>{s.stream_id=v;}),{disabled:!editable,maxLength:64});
    edit(id,"APPID",hex(g.appid),v=>set(s=>{s.goose.appid=/^0x[0-9a-f]{1,4}$/i.test(v)?parseInt(v.slice(2),16):v;}),
      {pattern:"0[xX][0-9a-fA-F]{1,4}",disabled:!editable});
    edit(id,"Multicast MAC",g.destination_mac,v=>set(s=>{s.goose.destination_mac=v;}),{maxLength:17,disabled:!editable});
    edit(id,"confRev",g.conf_rev,v=>set(s=>{s.goose.conf_rev=v;}),{type:"number",min:1,max:4294967295,disabled:!editable});
    const refs=el("div",null,"gs-reference-grid");area.append(refs);
    for(const [key,title] of [["gocb_ref","gocbRef"],["dataset_ref","datSet"],["go_id","goID"]]) {
      const field=el("label",null,"gp-field gs-reference"), control=el("textarea");
      control.dataset.gooseField=key;control.rows=1;control.spellcheck=false;control.maxLength=129;control.value=g[key]??"";control.disabled=!editable;
      control.oninput=()=>set(s=>{s.goose[key]=control.value;});
      field.append(el("span",title),control);refs.append(field);
    }
    const fields=grid(area);
    edit(fields,"Метка 802.1Q",vlan.enabled,v=>set(s=>{
      s.goose.vlan.enabled=v;if(!v)Object.assign(s.goose.vlan,{vid:0,pcp:0});
    },true),{type:"checkbox",disabled:!editable});
    const caption=el("p",null,"gs-object-tag");area.append(caption);
    function mark(pcp) {
      const q=adjacentPort(ctx)?.config?.pcp_to_queue?.[pcp];
      caption.textContent=!vlan.enabled?"Без метки 802.1Q":q==null?"PCP "+pcp:"PCP "+pcp+" → Q"+q+(q===0?" · немедленная передача":"");
    }
    for(const [k,max] of [["vid",4094],["pcp",7]])edit(fields,k.toUpperCase(),vlan[k],v=>{
      set(s=>{s.goose.vlan[k]=v;});if(k==="pcp")mark(v);
    },{type:"number",min:0,max,disabled:!editable||!vlan.enabled});
    mark(vlan.pcp);
    const times=grid(area), numeric={type:"number",min:1,max:2147483647,disabled:!editable};
    const t1=edit(times,"T1 (MinTime), мс",timing.retransmission_intervals_ms[0],v=>set(s=>{
      s.goose.timing.retransmission_intervals_ms[0]=v;schedule.value=s.goose.timing.retransmission_intervals_ms.join(", ");
    }),{...numeric,hint:hints.t1});
    edit(times,"T0 (MaxTime), мс",timing.steady_interval_ms,v=>set(s=>{s.goose.timing.steady_interval_ms=v;}),{...numeric,hint:hints.t0});
    edit(times,"TAL (timeAllowedToLive), мс",timing.tal_ms,v=>set(s=>{s.goose.timing.tal_ms=v;}),{...numeric,max:4294967295,hint:hints.tal});
    const schedule=edit(times,"Интервалы повторов, мс",timing.retransmission_intervals_ms.join(", "),v=>set(s=>{
      const values=v.trim()?v.trim().split(/[\s,;]+/).map(x=>/^\d+$/.test(x)?Number(x):null):[];
      s.goose.timing.retransmission_intervals_ms=values;t1.value=values[0]??"";
    }),{disabled:!editable});
    edit(times,"Профиль времени",timing.profile_kind,v=>set(s=>{s.goose.timing.profile_kind=v;}),{choices:["nps","debug"],disabled:!editable});
  }
  function talState(telemetry,id) {
    if(!telemetry?.available)return "Нет данных TAL";
    const row=telemetry.subscriptions?.find(s=>s.stream===id);
    return ({active:"Идёт",expired:"Таймаут TAL",waiting:"Не настроена"})[row?.status]||"Не настроена";
  }
  function refreshTelemetry(host,ctx) {
    const cfg=ctx.value?.config;
    if(!cfg)return;
    for(const tag of host.querySelectorAll("[data-goose-subscribers]")){
      const stream=cfg.publications.find(s=>s.stream_id===tag.dataset.gooseSubscribers);
      if(stream)tag.textContent=subscriberInfo(ctx,stream);
    }
    for(const tag of host.querySelectorAll("[data-goose-tal]"))tag.textContent=talState(ctx.detail?.telemetry,tag.dataset.gooseTal);
  }
  function device(host,ctx,update) {
    const cfg=ctx.value.config, subs=ctx.section==="subscriptions", key=subs?"subscriptions":"publications", streams=cfg[key];
    const head=el("p",null,"gs-device-identity");
    head.append(el("strong",ctx.node.name)," · ",deviceRole(cfg)," · ",cfg.device.interface," · ",mac(ctx));host.append(head);
    const listBox=block(host,subs?"Подписки":"Публикации (GoCB и DataSet)");
    if (subs) listBox.append(el("p","Статус подписок отражает состояние на момент последнего опроса, не непрерывный надзор в реальном времени.","gp-muted"));
    const index=Math.max(0,Math.min(ctx.value.editing?.[key]??0,streams.length-1));
    const select=(draft,i)=>{draft.editing={...draft.editing,[key]:i};};
    const note=el("p",null,"gp-error");note.setAttribute("role","status");
    function addStream(item){update(d=>{d.config[key].push(item);select(d,d.config[key].length-1);},true);}
    const registry=ctx.catalog?.streams??(ctx.nodes||[]).flatMap(n=>n.config?.publications||[]),peers=registry.filter(s=>s.publisher!==cfg.device.device_id);
    const subscribed=(a,b)=>a.stream_id===b.stream_id&&a.publisher===b.publisher;
    const entries=el("div",null,"gs-device-stream-list");
    for(const [i,s] of streams.entries()){
      const row=el("div",null,"gs-device-stream-row"), choose=button(s.stream_id||"Новый поток",()=>update(d=>select(d,i),true));
      choose.dataset.gooseSelect=s.stream_id;choose.setAttribute("aria-pressed",String(index===i));row.append(choose);
      if(subs){
        row.append(el("span",s.publisher||"Внешний издатель"));
        const tal=el("span",talState(ctx.detail?.telemetry,s.stream_id),"gs-goose-stat");tal.dataset.gooseTal=s.stream_id;row.append(tal);
      }else{
        const agg=el("span",subscriberInfo(ctx,s),"gs-goose-stat");agg.dataset.gooseSubscribers=s.stream_id;row.append(agg);
      }
      const del=button(subs?"Удалить подписку":"Удалить GoCB",()=>update(d=>{
        d.config[key].splice(i,1);select(d,i<index?index-1:i===index?Math.max(0,i-1):index);
      },true));
      del.dataset.gooseDelete=s.stream_id;del.setAttribute("aria-label",(subs?"Удалить подписку ":"Удалить GoCB ")+s.stream_id);
      row.append(del);entries.append(row);
    }
    listBox.dataset.gooseList=key;listBox.append(entries);
    if(!streams.length)listBox.append(el("p",subs?"Подписок пока нет.":"Публикаций пока нет.","gp-muted"));
    const actions=el("div",null,"gs-device-actions");
    if(subs){
      const selector=el("div",null,"gs-stream-picker");selector.hidden=true;
      const picker=button("Подписаться на GoCB",()=>{
        selector.hidden=!selector.hidden;picker.setAttribute("aria-expanded",String(!selector.hidden));
      });
      picker.dataset.gooseSubscribe="";picker.setAttribute("aria-expanded","false");actions.append(picker);
      const candidates=peers.filter(s=>!cfg.subscriptions.some(r=>subscribed(r,s)));
      if(candidates.length)for(const stream of candidates){
        const v=stream.goose.vlan;
        const text=[stream.publisher,stream.stream_id,"APPID "+hex(stream.goose.appid),v.enabled?"VID "+v.vid+" / PCP "+v.pcp:"Без метки","Сигналов: "+stream.dataset.length].join(" · ");
        const add=button(text,()=>addStream(runtimeStream(stream)));add.dataset.gooseCandidate=stream.stream_id;selector.append(add);
      }else selector.append(el("p",ctx.catalog?"Других доступных GoCB проекта нет.":"Реестр GoCB недоступен.","gp-muted"));
      const manual=button("Добавить внешний поток вручную",()=>{
        try{addStream(newStream(ctx.catalog,cfg,true));}catch(e){note.textContent=e.message;}
      });
      manual.dataset.gooseExternal="";manual.disabled=!ctx.catalog?.project_profile;selector.append(manual);listBox.append(actions,selector,note);
    }else{
      const add=button("Добавить GoCB",()=>{try{addStream(newStream(ctx.catalog,cfg));}catch(e){note.textContent=e.message;}});
      add.dataset.gooseAdd="";add.disabled=!ctx.catalog?.project_profile;
      if(add.disabled)note.textContent="Не удалось прочитать GOOSE-профиль проекта.";
      actions.append(add);listBox.append(actions,note);
    }
    const stream=streams[index];
    if(stream){
      const external=subs&&Boolean(ctx.catalog)&&!peers.some(s=>subscribed(s,stream));
      const set=(fn,redraw=false)=>update(d=>fn(d.config[key][index]),redraw);
      streamFields(host,stream,set,!subs||external,external,ctx);
      datasetEditor(host,()=>ctx.value.config[key][index].dataset,set,!subs||external);
    }
    const details=el("details",null,"gs-object-json"), pre=el("pre");
    details.append(el("summary","Сырой runtime JSON"),pre);
    details.ontoggle=()=>{if(details.open)pre.textContent=JSON.stringify(ctx.value.config,null,2);};host.append(details);
  }
  function removeReason(ctx, name) {
    const inventory = ctx.detail?.port_inventory || [], entry=inventory.find(e=>e.name===name);
    if (!entry?.removable) return "Удалить можно только дополнительный TAP этого моста.";
    if (entry.peers?.length || ctx.stand?.ports?.[name]?.peer_node_id) return "Сначала отсоедините линию от порта.";
    if (entry.in_cloud && inventory.filter(e=>e.in_cloud).length===1) return "В Cloud должен остаться хотя бы один порт.";
    const mirror=ctx.base.config.mirror;
    if (mirror && (mirror.output===name || mirror.ingress?.includes(name) || mirror.egress?.includes(name))) return "Сначала исключите порт из зеркала.";
    if (ctx.matrix?.ports?.some(r=>r.port===name && r.config && !r.unmanaged)) return "У порта настроен выходной QoS.";
    return "";
  }
  function portManagement(host,ctx,update) {
    const area=block(host,"Состав портов");
    area.append(el("p","Дополнительный TAP добавляется в конец списка Cloud. Удаление доступно для свободного дополнительного порта без QoS и зеркала.","gp-muted"));
    const fields=grid(area), feedback=el("p","","gp-muted");
    feedback.setAttribute("role","status");
    const stage = (kind,name) => {
      const issues=validate({...ctx,value:{...ctx.value,operation:{kind,name}}});
      if (issues.length) {
        feedback.className="gp-error";
        feedback.textContent=issues.join(" ");
        return;
      }
      update(d=>{d.operation={kind,name};},false);
      feedback.className="gp-muted";
      feedback.textContent=(kind==="add"?"Создание ":"Удаление ")+name+" в черновике. Откройте предпросмотр.";
    };
    const addName=edit(fields,"Имя нового TAP","",()=>{},{maxLength:15});
    const create=button("Создать порт",()=>stage("add",addName.value.trim()));
    create.dataset.portStage="add"; create.disabled=Boolean(ctx.lock?.blocked || ctx.lock?.status_known===false);
    fields.append(create);
    const additional=(ctx.detail?.port_inventory || []).filter(p=>p.removable);
    for (const entry of additional) {
      const line=el("div",null,"gs-port-management-row");
      const reason=removeReason(ctx,entry.name);
      line.append(portCaption(ctx,entry.name));
      if(reason) line.append(el("small",reason,"gp-muted"));
      else {
        const remove=button("Удалить порт",()=>stage("remove",entry.name));
        remove.setAttribute("aria-label","Удалить порт "+entry.name);
        remove.dataset.portStage="remove"; remove.disabled=create.disabled; line.append(remove);
      }
      area.append(line);
    }
    if(ctx.value.operation) feedback.textContent="В черновике: "+(ctx.value.operation.kind==="add"?"создание ":"удаление ")+ctx.value.operation.name+".";
    area.append(feedback);
  }
  function bridge(host,ctx,update) {
    const cfg = ctx.value.config, inventory = ctx.detail?.port_inventory || [];
    const portNames = Object.keys(cfg.ports || {});
    if (!portNames.length) { host.append(el("p","У моста нет доступных портов.")); return; }
    const area = block(host,"Порты и VLAN"), content=el("div");
    const mirror=el("details",null,"gs-object-block gs-disclosure");
    mirror.open=!!cfg.mirror;
    mirror.append(el("summary",cfg.mirror?"Зеркалирование · Настроено":"Зеркалирование · Не используется · Настроить"));
    host.append(mirror);
    area.append(content);
    function drawPort(name) {
      content.replaceChildren(); const p=ctx.value.config.ports[name], entry=inventory.find(e=>e.name===name);
      const set = (key,v) => update(d=>{d.config.ports[name][key]=v;});
      const peers = ctx.nodes.find(n=>n.id===ctx.stand.ports?.[name]?.peer_node_id)?.name || entry?.peers?.map(x=>x.name).join(", ");
      content.append(portCaption(ctx,name));
      if(!peers) content.append(el("p","Подключённый сосед не определён.","gp-muted"));
      const f=grid(content), varea=el("div",null,"gs-object-grid"); content.append(varea);
      const drawMode = (mode,tag,trunks) => {
        varea.replaceChildren();
        if (mode!=="trunk") edit(varea,"VID",tag,v=>set("tag",v),{type:"number",min:0,max:4094});
        if (mode!=="access") edit(varea,"Разрешённые VID",trunks.join(", "),v=>set("trunks",v.trim() ? v.split(",").map(s=>/^\d+$/.test(s.trim())?Number(s.trim()):s.trim()) : []));
      };
      edit(f,"Режим VLAN",p.mode,v=>{
        let next;
        update(d=>{ next=d.config.ports[name]; next.mode=v; next.tag=v==="trunk"?null:next.tag??1; if(v==="access")next.trunks=[]; });
        drawMode(next.mode,next.tag,next.trunks);
      },{choices:[...new Set(["access","trunk","native-tagged","native-untagged",p.mode])]});
      edit(f,"Вывод priority-tagged кадров",p.priority_tags,v=>set("priority_tags",v),{choices:["always","if-nonzero","never"]});
      drawMode(p.mode,p.tag,p.trunks);
      const policing=el("details",null,"gs-disclosure");policing.open=Boolean(p.rate || p.burst);
      policing.append(el("summary",policing.open?"Входной policing · Настроен":"Входной policing · Не используется · Настроить"));
      content.append(policing);
      const ingress=grid(policing);
      for (const k of ["rate","burst"]) edit(ingress,labels[k],p[k],v=>set(k,v),{type:"number",min:0,max:2147483647,disabled:p[k]==null});
    }
    if(ctx.port && portNames.includes(ctx.port)) drawPort(ctx.port);
    else {
      const rows=table(content,["Рабочий выход","Системный интерфейс","VLAN"]);
      for (const name of portNames) {
        const row=rows.insertRow(), info=portInfo(ctx,name), cell=row.insertCell();
        if(ctx.matrix.ports.some(r=>r.port===name)) cell.append(button(info.label,()=>ctx.openPort(name)));
        else cell.textContent=info.label;
        row.insertCell().append(el("small",info.system,"gp-muted"));
        row.insertCell().textContent=cfg.ports[name].mode;
      }
      portManagement(host,ctx,update);
    }
    const m=cfg.mirror;
    const output=edit(mirror,"Порт назначения",m?.output || "Выключено",v=>update(d=>{
      if(v==="Выключено") d.config.mirror=null;
      else {const old=d.config.mirror;d.config.mirror={output:v,ingress:(old?.ingress||[]).filter(n=>n!==v),egress:(old?.egress||[]).filter(n=>n!==v)};}
    },true),{choices:["Выключено",...portNames]});
    for (const option of Array.from(output.options).slice(1)) {
      const info=portInfo(ctx,option.value); option.textContent=info.label; option.title=info.system;
    }
    if (m) {
      const body=table(mirror,["Порт","Вход в OVS","Выход из OVS"]);
      for(const name of portNames.filter(n=>n!==output.value)) {
        const row=body.insertRow();row.insertCell().append(portCaption(ctx,name));
        for(const key of ["ingress","egress"]) {
          const input=el("input");input.type="checkbox";input.checked=m[key].includes(name);
          input.setAttribute("aria-label",`${labels[key]} · ${portInfo(ctx,name).label}`);
          input.onchange=()=>update(d=>{const values=d.config.mirror[key].filter(n=>n!==name);d.config.mirror[key]=input.checked?[...values,name].sort():values;});
          row.insertCell().append(input);
        }
      }
    }
    rawConfig(host,ctx,update);
  }
  function render(host,ctx) {
    host.replaceChildren();
    let working = copy(ctx.value || initial(ctx));
    const context = {...ctx,get value(){return working;}};
    const update = (fn,redraw=false) => {
      const next = copy(working);
      fn(next);
      working = next;
      ctx.setValue(next,redraw);
    };
    if (ctx.node.kind === "background") {
      const b=ctx.background || ctx.node.background || {};
      list(block(host,"Параметры источника фона"),bgEntries(ctx));
      if (b.error) host.append(el("p",b.error,"gp-error"));
      const details=el("details",null,"gs-object-block gs-disclosure");
      details.append(el("summary","Факт в Linux"));showJson(details,b);host.append(details);
    } else if(ctx.node.kind==="device") device(host,context,update);
    else if(ctx.node.kind==="ovs") bridge(host,context,update);
  }
  const api = {initial,renderDock,render,readOnly,rows,warnings,validate,prepare,apply,deviceRole,devSummary,portRate,refreshTelemetry,newStream,measurement,generateFields,removeByPrefix,subscriberInfo};
  if(typeof module!=="undefined" && module.exports) module.exports=api;
  if(typeof window!=="undefined") window.GooseStandObjects=api;
})();
