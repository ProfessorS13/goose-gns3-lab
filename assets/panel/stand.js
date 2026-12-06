/* Engineering console. The project API owns topology, policy and the write lease. */
(() => {
  "use strict";
  const N = window.GooseStandNetwork;
  const O = window.GooseStandObjects;
  const clone = value => value == null ? value : structuredClone(value);
  const pendingLock = () => ({blocked:true, status_known:false, reason:"Проверяем измерительную блокировку…"});
  const tabs = {queues:"Очереди и приоритеты", vlan:"Порты, VLAN и зеркало", facts:"Факт в ядре и паспорт"};
  const deviceTabs = {publications:"Публикации (GoCB и DataSet)", subscriptions:"Подписки"};

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function button(label, fn, cls) {
    const btn = el("button", cls, label);
    btn.type = "button";
    btn.onclick = fn;
    return btn;
  }
  function endpoints(project, call, signal) {
    return (path, data) => call("/panel/" + encodeURIComponent(project) + path +
      (data !== undefined && !new URL(path, location.origin).searchParams.has("stand")
        ? (path.includes("?") ? "&" : "?") + "stand=1" : ""), data, signal);
  }
  async function inventory(request) {
    const [stand, matrix] = await Promise.all([request("/stand"), request("/project-qos").catch(error => {
      if (error.status !== 404) throw error;
      return {ports:[], profiles:[], preflight:{passed:false, violations:[error.message]}};
    })]);
    const nodes=stand.nodes.map(n => ({...n, id:n.node_id}));
    const reports=new Set(matrix.ports.map(r=>r.port));
    for (const [port,link] of Object.entries(stand.ports)) {
      if (reports.has(port)) continue;
      const reason=port+" · выход отсутствует в проверенной матрице проекта.";
      matrix.ports.push({port,bridge:link.bridge,peer:nodes.find(n=>n.id===link.peer_node_id)?.name,
        verified:false,unmanaged:true,drift:[reason],status:{},config:null});
      matrix.preflight={passed:false,violations:[...matrix.preflight.violations,reason]};
    }
    return {stand, matrix, nodes};
  }
  function lockMessage(lock) {
    return lock.status_known === false ? (lock.reason || "Не удалось подтвердить состояние измерительной блокировки.")
      : lock.reason || "Идёт измерение. Применение изменений и опрос счётчиков приостановлены.";
  }
  function blocked(lock) { return !lock || lock.status_known !== true || lock.blocked !== false; }
  function poll(request, tick, alive) {
    let timer;
    async function run() {
      if (!alive()) return;
      try {
        if (!document.hidden) {
          let lock;
          try { lock = await request("/console-lock"); }
          catch (error) { lock = {status_known:false, blocked:true, reason:error.message}; }
          if (alive()) await tick(lock);
        }
      } finally { if (alive()) timer = setTimeout(run, 1000); }
    }
    run().catch(() => {});
    return () => clearTimeout(timer);
  }
  function dock(host, project, id, call, configure, closeDock) {
    const controller = new AbortController();
    const request = endpoints(project, call, controller.signal);
    let ctx, stop, active = true, locked = true;
    const alive = () => active && host.isConnected;
    async function load() {
      const {stand, matrix, nodes} = await inventory(request);
      const node = nodes.find(n => n.id === id);
      if (!node) throw Error("Узел отсутствует в текущем проекте.");
      const detail = ["device","ovs"].includes(node.kind) ? await request("/node/"+id) : {};
      if (!alive()) return;
      ctx = {node,nodes,stand,matrix,detail,background:node.background,summary:N.networkBadge(matrix.ports),
        configure:() => configure(node),closeDock,request,lock:pendingLock()};
      const paint = () => { if (alive()) O.renderDock(host, ctx); };
      paint();
      stop = poll(request, async lock => {
        locked = blocked(lock);
        ctx.lock = lock;
        if (!locked && node.kind === "ovs") {
          try {
            ctx.counters = await request("/stand-counters");
            if(ctx.counters.topology_revision && ctx.counters.topology_revision!==ctx.stand.topology_revision) {
              const next=await inventory(request);
              Object.assign(ctx,next,{summary:N.networkBadge(next.matrix.ports)});
            }
          }
          catch { ctx.counters = null; }
        } else if (locked) ctx.counters = {paused:true,ports:{}};
        paint();
      }, alive);
    }
    load().catch(e => { if (alive()) host.replaceChildren(el("p","gs-error",e.message),button("Закрыть",closeDock)); });
    return {dispose() { active=false; stop?.(); controller.abort(); }, paused:() => locked};
  }

  function mount(host, options) {
    const {project, call, objectId} = options;
    const controller = new AbortController();
    const request = endpoints(project, call, controller.signal);
    let data, target, detail, base, value, errors=[], plan, overwrite=false, baseline=null;
    let section="queues", focusBridge, busy=false, loading=true, generation=0, stopPoll, modal, active=true;
    let uiState={}, catalog=null, peerTelemetry={}, telemetryAt=0;
    let lock=pendingLock(), counters=null, lastMessage="", badMessage=false;
    const expanded = new Set();
    const shell=el("section","gs-shell"), tree=el("nav","gs-tree"), right=el("section","gs-work");
    const header=el("header","gs-header"), heading=el("h1");
    const children=el("nav","gs-tabs"), banners=el("div","gs-banners");
    const body=el("div","gs-content"), footer=el("footer","gs-footer");
    const footText=el("div","gs-foot-info"), scope=el("strong"), count=el("span");
    const cancel=button("Отменить",reset,"gs-action"), preview=button("Показать изменения",() => showPreview(),"gs-action"),
      apply=button("Применить",() => execute(),"gs-primary");
    tree.setAttribute("aria-label","Объекты проекта");
    body.setAttribute("aria-label","Параметры выбранного объекта");
    footer.setAttribute("aria-label","Действия с выбранным объектом");
    footText.append(scope,count); footer.append(footText,cancel,preview,apply);
    header.append(heading); right.append(header,banners,children,body,footer); shell.append(tree,right);
    host.classList.add("gs-page"); host.append(shell);
    body.textContent="Чтение параметров стенда…";

    const alive = () => active && shell.isConnected;
    const rowFor = () => data?.matrix.ports.find(r => r.port === target?.port);
    const nodeById = id => data?.nodes.find(n => n.id === id);
    const bridgeNode = bridge => data?.nodes.find(n => n.kind === "ovs" && n.bridge === bridge);
    const standard = () => data.matrix.profiles.find(p => p.id === "nps-100")?.config;
    function common() {
      return data.matrix.common_config || data.matrix.profiles.find(p => p.id === data.matrix.profile_id)?.config;
    }
    function ovsNode() {
      return bridgeNode(rowFor()?.bridge || focusBridge) || data.nodes.find(n => n.kind === "ovs");
    }
    function selectedNode() { return target?.kind === "node" ? nodeById(target.id) : ovsNode(); }
    function network() { return target && target.kind !== "node"; }
    function isQos() { return network() && section === "queues"; }
    function ctx() {
      const node=selectedNode(), r=rowFor();
      return {...data, node, detail, catalog, peerTelemetry, matrix:data.matrix, background:node?.background, base, value,
        section, port:r?.port, request, setValue, openPort:port=>navigate({kind:"port",port},"vlan",node.bridge),
        counters, lock, summary:N.networkBadge(data.matrix.ports)};
    }
    function readonly() {
      return !target || loading || (network() ? section === "facts" || (section === "queues" && (!base || rowFor()?.unmanaged)) : O.readOnly(ctx()));
    }
    const exceptionRows = () => data.matrix.ports.filter(r => r.exception);
    function changes() {
      if (!data || !target || loading || base == null || value == null || (network() && section === "facts")) return [];
      return isQos() ? N.diff(base,value,scope.textContent) : O.rows(ctx());
    }
    function setValue(next, redraw=false) {
      value=clone(next); plan=null; lastMessage="";
      errors=isQos() ? N.validate(next) : O.validate(ctx());
      if (redraw) { paintBody(); if (selectedNode()?.kind==="device") paintTree(); }
      paintFooter(); paintBanners();
    }
    function showError(err) {
      lastMessage=err.message || String(err); badMessage=true;
      const result=err.body || err.details;
      if (result) {
        const parts = [result.report,result.rollback,result.recovery,result.ports,result.bridges].filter(Boolean);
        if (typeof result.rollback_verified === "boolean") parts.unshift(result.rollback_verified ? "Откат подтверждён" : "Откат требует проверки");
        if (parts.length) lastMessage += "\n" + parts.map(v => typeof v==="string" ? v : JSON.stringify(v,null,2)).join("\n");
      }
      paintBanners();
    }
    function paintBanners() {
      banners.replaceChildren();
      if (blocked(lock)) banners.append(el("p","gs-warn",lockMessage(lock)));
      if (target?.kind==="node" && selectedNode()?.kind==="device" && errors.length) {
        banners.append(el("div","gs-error",errors.join("\n")));
      }
      const issues=data?.matrix.preflight?.violations || [];
      if (issues.length) {
        const box=el("details","gs-warn"); box.append(el("summary","","Preflight · замечаний: "+issues.length));
        for (const msg of issues) {
          const r=data.matrix.ports.find(r => msg.includes(r.port));
          box.append(r ? button(msg,()=>navigate({kind:"port",port:r.port},"facts"),"gs-issue") : el("p","",msg));
        }
        banners.append(box);
      }
      if (lastMessage) { const msg=el("div",badMessage?"gs-error":"gs-success",lastMessage); msg.setAttribute("role","status"); banners.append(msg); }
    }
    function label() {
      if (!target) return "Настройка стенда";
      if (!network()) return selectedNode()?.name || "Узел";
      if (section==="vlan") return target.kind==="port" ? "Порт "+target.port : "Мост "+(ovsNode()?.name || "—");
      return target.kind==="port" ? "Порт "+target.port : "Общий профиль сети";
    }
    function paintFooter() {
      scope.textContent = !target ? "" : section==="vlan" && network() ? label()+" (VLAN/зеркало)"
        : target.kind==="common" ? label()+" ("+data.matrix.ports.length+" выходов)"
        : target.kind==="port" ? label()+" (исключение)" : "Устройство "+label();
      const ro=readonly(), k=changes().length;
      count.textContent=ro?"Только чтение":"Изменено полей: "+k;
      count.dataset.count=String(k);
      for (const b of [cancel,preview,apply]) b.hidden=ro;
      cancel.disabled=busy || (!k && !errors.length && !plan);
      const canChoose=target?.kind==="common" && isQos() && exceptionRows().length>0;
      preview.disabled=busy || !!errors.length || (!k && !canChoose);
      apply.disabled=busy || blocked(lock) || !!errors.length || !plan || (!k && !(canChoose && overwrite));
    }
    function paintTree() {
      tree.replaceChildren(el("h2","","Объекты проекта"));
      function entry(parent,title,text,selected,action,cls="") {
        const b=button("",action,"gs-tree-entry "+cls);
        b.append(el("span","",title)); if (text) b.append(el("small","gs-badge",text));
        if(selected)b.setAttribute("aria-current","true");
        parent.append(b); return b;
      }
      tree.append(el("h3","","Сеть (OVS)"));
      entry(tree,"Общий профиль сети",N.networkBadge(data.matrix.ports),target?.kind==="common" && section!=="vlan",
        ()=>navigate({kind:"common"},"queues"), "gs-common");
      for (const n of data.nodes.filter(n=>n.kind==="ovs")) {
        const row=el("div","gs-bridge-row");
        const toggle=button(expanded.has(n.bridge)?"▾":"▸",()=>{ expanded.has(n.bridge)?expanded.delete(n.bridge):expanded.add(n.bridge);paintTree(); },"gs-toggle");
        toggle.setAttribute("aria-label","Порты "+n.name); toggle.setAttribute("aria-expanded",expanded.has(n.bridge));
        row.append(toggle); entry(row,n.name,n.bridge,network() && focusBridge===n.bridge,
          ()=>navigate({kind:"common"},"vlan",n.bridge)); tree.append(row);
        if (expanded.has(n.bridge)) for (const r of data.matrix.ports.filter(r=>r.bridge===n.bridge)) {
          const state=N.portState(r);
          const peer=nodeById(data.stand.ports?.[r.port]?.peer_node_id)?.name || r.peer;
          const portButton=entry(tree,peer || r.port,state==="exception"?"Исключение":state==="ok"?"OK":"Drift",target?.port===r.port,
            ()=>navigate({kind:"port",port:r.port},network()?section:"queues",n.bridge),"gs-port gs-"+state);
          portButton.dataset.port=r.port;
          if(peer)portButton.firstElementChild.append(el("small","gs-ifname"," ("+r.port+")"));
        }
      }
      for (const [kind,title] of [["device","Устройства GOOSE"],["background","Генератор фона"],["other","Прочие узлы"]]) {
        const group=data.nodes.filter(n=>n.kind===kind);
        if (!group.length) continue;
        tree.append(el("h3","",title));
        for (const n of group) entry(tree,n.name,kind==="device" ? O.deviceRole(target?.id===n.id && value?.config ? value.config : n.config)+" · "+(n.status==="started"?"запущено":n.status)
          : n.background?.state==="idle"?"Простой":n.background?.state==="running"?"Работает":n.status,target?.id===n.id,
          ()=>navigate({kind:"node",id:n.id},kind==="device"?"publications":kind));
      }
    }
    function paintHeader() {
      heading.textContent=label(); children.replaceChildren();
      const available=network()?tabs:selectedNode()?.kind==="device"?deviceTabs:{};
      children.hidden=!Object.keys(available).length;
      for(const [id,title] of Object.entries(available)) {
        const b=button(title,()=>navigate(target,id,focusBridge),"gs-tab"); b.setAttribute("aria-current",section===id?"page":"false");children.append(b);
      }
    }
    function paintBody() {
      body.replaceChildren();
      if (loading) { body.textContent="Чтение параметров…";return; }
      if (section==="facts" && network()) {
        N.facts(body,{rows:rowFor()?[rowFor()]:data.matrix.ports,profiles:detail?.profiles || [],counters,baseline,
          onBaseline:v=>{baseline=v;paintBody();}});return;
      }
      if (!isQos()) {
        const form=el("div","gs-object");body.append(form);O.render(form,ctx());return;
      }
      if(!value || rowFor()?.unmanaged) {body.textContent="Выход отсутствует в проверенной матрице проекта. Доступен осмотр состояния."; return;}
      const r=rowFor(), priorityTags=(r?.status.effective?.ovs_priority_tags?.value) || (value.offload_profile==="measurement"?"always":null);
      N.editor(body,{config:value,standard:standard(),common:common(),portScope:!!r,exception:!!r?.exception,priorityTags,
        uiState,onChange:(next,issues)=>{value=next;errors=issues||[];plan=null;lastMessage="";paintFooter();paintBanners();}});
    }
    async function select(t, tab, bridge) {
      const ticket=++generation;
      target=t; section=tab; plan=null; overwrite=false; baseline=null; lastMessage="";errors=[]; loading=true;
      uiState={}; catalog=null; peerTelemetry={}; telemetryAt=0;
      focusBridge=t.kind==="node"?null:bridge || (t.port && rowFor()?.bridge) || (tab==="vlan"?data.nodes.find(n=>n.kind==="ovs")?.bridge:null);
      if(focusBridge)expanded.add(focusBridge);
      base=value=detail=null;paintTree();paintHeader();paintBody();paintFooter();paintBanners();
      try {
        const n=selectedNode();
        const address=n ? "/node/"+encodeURIComponent(n.id) : null;
        let fresh=null;
        let nextCatalog=null, nextTelemetry={};
        if (address && t.kind==="node" && n.kind==="device") {
          [fresh,nextCatalog,nextTelemetry]=await Promise.all([request(address),request("/streams"),readSubscribers(n)]);
        } else if (address && section==="vlan") fresh=await request(address);
        if (address && network() && section==="facts") fresh=await request(address+"/qos");
        if(ticket!==generation || !alive())return;
        detail=fresh; catalog=nextCatalog; peerTelemetry=nextTelemetry; telemetryAt=Date.now();
        base=isQos()?clone(rowFor()?.config || common()):section==="facts"?null:clone(O.initial(ctx()));
        value=clone(base);loading=false;paintBody();paintFooter();
      } catch(e) { if(ticket===generation && alive()){body.textContent="Не удалось прочитать параметры.";showError(e);} }
    }
    function reset() {value=clone(base);uiState={};errors=[];plan=null;lastMessage="";overwrite=false;paintBody();paintFooter();paintTree();paintBanners();}
    function navigate(t,tab,bridge) {
      if(busy)return;
      if (target?.kind===t.kind && target.id===t.id && target.port===t.port && tab===section && (!bridge || bridge===focusBridge))return;
      leave(()=>select(t,tab,bridge));
    }
    function dialog(title) {
      modal?.close();
      const d=el("dialog","gs-dialog"), head=el("header");
      head.append(el("h2","",title),button("Закрыть",()=>d.close(),"gs-action"));d.append(head);
      document.body.append(d);d.addEventListener("close",()=>{d.remove();if(modal===d)modal=null;},{once:true});
      modal=d;d.showModal();return d;
    }
    function leave(next) {
      if (busy) return false;
      if (!changes().length && !errors.length) {next?.(); return true;}
      const d=dialog("Несохранённые изменения"), actions=el("div","gs-dialog-actions");
      const submit=button("Применить и перейти",async()=>{d.close();await showPreview(next);},"gs-primary");
      submit.disabled=blocked(lock)||!!errors.length;
      actions.append(button("Остаться",()=>d.close(),"gs-action"),button("Отменить изменения",()=>{d.close();reset();next?.();},"gs-action"),submit);
      d.append(el("p","","Сохранить правки выбранного объекта перед переходом?"),actions);
      return false;
    }
    function configBody(cfg) {
      const result=clone(cfg);delete result.port;return result;
    }
    function qosRequest() {
      const r=rowFor();
      if(r) {
        const equal=N.diff(configBody(common()),configBody(value),"").length===0;
        return {url:"/project-qos",body:equal?{port:r.port,exception:false}:{port:r.port,exception:true,config:{...value,port:r.port}}};
      }
      if(data.matrix.ports.some(row=>row.unmanaged)) throw Error("Состав рабочих выходов изменился. Проверьте перечень портов в замечаниях preflight.");
      if(data.matrix.common_write) return {url:data.matrix.common_write,body:{config:configBody(value),overwrite_exceptions:overwrite}};
      const preset=data.matrix.profiles.find(p=>!N.diff(configBody(p.config),configBody(value),"").length);
      if(!preset || (exceptionRows().length && !overwrite)) throw Error("Действующий API не поддерживает применение этого общего профиля с выбранным порядком обработки исключений.");
      return {url:"/project-qos",body:{profile_id:preset.id}};
    }
    function table(rows) {
      const t=el("table","gs-diff"), tr=el("tr");
      for(const item of ["Объект","Параметр","Было","Станет"])tr.append(el("th","",item));
      t.createTHead().append(tr);const b=t.createTBody();
      for(const r of rows) {const line=b.insertRow();for(const k of ["object","parameter","before","after"])line.insertCell().textContent=r[k]??"—";}
      return t;
    }
    async function prepare() {
      if(errors.length)throw Error(errors.join("\n"));
      if (!isQos()) return O.prepare(ctx());
      const command=qosRequest(), raw=await request(command.url,{...command.body,preview:true});
      const rows=raw.diff.flatMap(r=>N.diff(r.before||{},r.after||{},r.port));
      return {command,raw,rows:rows.length ? rows : changes(),warnings:raw.measurement_warnings || []};
    }
    async function showPreview(after=null) {
      if(busy)return;
      const d=dialog("Предпросмотр изменений"), result=el("div"), choices=exceptionRows();
      if(target.kind==="common" && isQos() && choices.length) {
        d.append(el("p","","Индивидуальные профили: "+choices.map(r=>r.port).join(", ")));
        const l=el("label","gs-overwrite"),c=el("input");c.type="checkbox";c.checked=overwrite;
        l.append(c,document.createTextNode("Перезаписать "+choices.length+" исключений (вернуть их к общему профилю)"));d.append(l);
        c.onchange=()=>{overwrite=c.checked;plan=null;refresh();};
      }
      d.append(result);
      let seq=0;
      async function refresh() {
        const attempt=++seq; plan=null;paintFooter();result.textContent="Проверяем изменения…";
        try {
          const checked=await prepare();
          if(!alive() || attempt!==seq || !d.open)return;
          plan=checked;result.replaceChildren();
          if(checked.rows.length)result.append(table(checked.rows));else result.append(el("p","","Заданные параметры совпадают."));
          for(const w of checked.warnings || [])result.append(el("p","gs-warn",w));
          const det=el("details");det.append(el("summary","","Технический diff"),el("pre","",JSON.stringify(checked.raw,null,2)));result.append(det);
          const close=button(after?"Подтвердить и перейти":"К параметрам",()=>{d.close();if(after)execute(after);},"gs-action");result.append(close);
        } catch(e) { if(d.open && attempt===seq) {plan=null;result.replaceChildren(el("p","gs-error",e.message));showError(e);} }
        paintFooter();
      }
      await refresh();
    }
    async function execute(after=null) {
      if (!plan || busy || errors.length || blocked(lock)) return;
      const reviewed=plan;busy=true;paintFooter();
      try {
        lock=await request("/console-lock");
        if(blocked(lock)) throw Error(lockMessage(lock));
        if(isQos()) {
          const {url,body}=reviewed.command;
          const applied=await request(url,{...body,preview:false,token:reviewed.raw.token});
          if(!applied.applied)throw Error("Сервер не подтвердил применение профиля.");
        } else await O.apply(ctx(),reviewed);
        data=await inventory(request);
        await select(target,section,focusBridge);
        lastMessage="Изменения применены. Фактическое состояние прочитано.";badMessage=false;
        if(after)after();
      } catch(e) {plan=null;showError(e);}
      finally {busy=false;if(alive()){paintFooter();paintBanners();}}
    }
    function readSubscribers(publisher) {
      const pubs = new Set((publisher.config?.publications || []).map(p=>p.stream_id));
      const peers = data.nodes.filter(n=>n.config?.subscriptions?.some(s=>
        s.publisher===publisher.config?.device?.device_id && pubs.has(s.stream_id)));
      return Promise.all(peers.map(async n=>{
        try { return [n.id,(await request("/node/"+encodeURIComponent(n.id))).telemetry]; }
        catch { return [n.id,null]; }
      })).then(Object.fromEntries);
    }
    async function init() {
      data=await inventory(request); if(!alive())return;
      const n=nodeById(objectId);
      await select(n && n.kind!=="ovs"?{kind:"node",id:n.id}:{kind:"common"},n?.kind==="device"?"publications":n && n.kind!=="ovs"?n.kind:"queues",n?.bridge);
      if(!alive())return;
      stopPoll=poll(request,async found=>{
        lock=found;paintBanners();paintFooter();
        if (!blocked(lock) && !loading && !busy && target?.kind==="node" && selectedNode()?.kind==="device" && Date.now()-telemetryAt>=2000) {
          const ticket=generation,n=selectedNode();telemetryAt=Date.now();
          try {
            const [device,peers]=await Promise.all([request("/node/"+encodeURIComponent(n.id)),readSubscribers(n)]);
            if(ticket===generation && alive() && detail) { detail.telemetry=device.telemetry;peerTelemetry=peers;O.refreshTelemetry(body,ctx()); }
          } catch { if(ticket===generation && alive() && detail) {detail.telemetry={available:false};peerTelemetry={};O.refreshTelemetry(body,ctx());} }
        }
        if(network() && section==="facts" && !loading) {
          try {
            counters=blocked(lock)?{paused:true,ports:{}}:await request("/stand-counters");
            if(counters.topology_revision && counters.topology_revision!==data.stand.topology_revision) {
              data=await inventory(request); if(alive())paintTree();
            }
          }
          catch {counters=null;}
          if(alive() && section==="facts")paintBody();
        }
      },alive);
    }
    init().catch(e=>{if(alive()){body.textContent="Данные стенда недоступны.";showError(e);}});
    function beforeUnload(e) { if(changes().length || errors.length){e.preventDefault();e.returnValue="";} }
    window.addEventListener("beforeunload",beforeUnload);
    return {leave,dirty:()=>!!changes().length || !!errors.length,dispose() {
      active=false;generation++;stopPoll?.();controller.abort();modal?.close();host.classList.remove("gs-page");shell.remove();
      window.removeEventListener("beforeunload",beforeUnload);
    }};
  }
  window.GooseStand={mount,dock};
})();
