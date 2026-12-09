/* The engineering console uses the Python live contract for every traffic limit. */
(() => {
  "use strict";
  const projects = {
    "0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d": "cascade",
    "70513301-9584-4153-8d63-efad9f24c7f8": "star",
  };
  const stationaryReason="Стационарный исполнитель и закреплённый ELF c05a041c… поддерживают только профили star и cascade.";
  const topologyNames = {cascade:"Каскад", star:"Звезда"};
  const modeNames = {event:"Событийный сценарий", manual:"Ручная запись", stationary:"Стационарное окно / серия уровней", trial:"Пробный запуск bg-01"};
  const statuses = {starting:"ПОДГОТОВКА", running:"ВЫПОЛНЯЕТСЯ", passed:"PASS", completed:"ЗАВЕРШЁН", warn:"WARN", failed:"FAIL", stopped:"ОСТАНОВЛЕН", cancelled:"ОСТАНОВЛЕН"};
  const phases = {prepare:"Переключение",switching:"Переключение",switch:"Переключение",window:"Прогрев",settle:"Прогрев",settling:"Прогрев",
    measure:"Измерение",measuring:"Измерение",rx_tail:"Дозапись RX",queues:"Чтение очередей",cooldown:"Выдержка",readback:"AC-5",restore:"AC-5",restoring:"AC-5",running:"Выполнение"};
  const ui = typeof module !== "undefined" && module.exports ? require("./components.js") : window.GooseUI;
  const phaseFields = {warmup:"settle_s", rx_tail:"rx_tail_s", cooldown:"cooldown_s"};
  function eventTiming(defaults, scenario) {
    const actions = scenario?.actions || [];
    return {...defaults, ...scenario?.window, measure_s:actions.length ? actions[actions.length-1].at_ms/1000 : null};
  }
  function phaseScript(timing) {
    return Object.entries(phaseFields).filter(([,key])=>Number.isFinite(timing?.[key]))
      .map(([directive,key])=>directive+"("+Math.round(timing[key]*1000)+")\n").join("");
  }
  // Preview only the timestamps and phase durations. The server validates the complete script before saving or running.
  function editorTiming(script, defaults) {
    const timing = {...defaults, measure_s:null};
    const explicit = new Set();
    for (const raw of script.split("\n")) {
      const line = raw.trim();
      if (!line || line.startsWith("#")) continue;
      const phase = /^(warmup|rx_tail|cooldown)\s*\(\s*(\d{1,6})\s*\)$/.exec(line);
      if (phase) {
        const key = phaseFields[phase[1]], ms = Number(phase[2]);
        if (ms > 600000 || explicit.has(key)) return null;
        explicit.add(key); timing[key] = ms/1000;
        continue;
      }
      const action = /^(?:at\s*)?\(\s*(\d+)\s*,/.exec(line);
      if (!action || !Number.isSafeInteger(Number(action[1]))) return null;
      const seconds=Number(action[1])/1000;
      if (timing.measure_s !== null && seconds < timing.measure_s) return null;
      timing.measure_s=seconds;
    }
    return timing;
  }
  function phaseSummary(timing) {
    const group = el("div", "gl-phase-summary");
    const seconds = ["settle_s","measure_s","rx_tail_s","cooldown_s"].map(k=>timing?.[k]);
    const total = seconds.every(Number.isFinite) ? seconds.reduce((sum,n)=>sum+Math.round(n*1000),0)/1000 : null;
    group.append(ui.PhaseTimeline(timing),el("p","gp-muted",`Итого · ${fmt(total,3)} с`));
    return group;
  }
  function runDeadlines(defaults, params) {
    const result = {...defaults};
    for (const [field,param] of [["max_late_us","labMaxLateUs"], ["max_skew_us","labMaxSkewUs"]]) {
      const value=Number(params.get(param));
      if (Number.isSafeInteger(value) && value>=1 && value<=1000000) result[field]=value;
    }
    return result;
  }
  const fmt = (n, digits=2) => Number.isFinite(n) ? n.toLocaleString("ru-RU",{maximumFractionDigits:digits}) : "—";
  const duration = s => !Number.isFinite(s) ? "—" : s >= 60 ? Math.floor(s/60)+" мин "+fmt(s%60)+" с" : fmt(s)+" с";
  function usable(c) {
    return c && Array.isArray(c.levels) && c.levels.length > 0 && Array.isArray(c.frame_bytes_presets) &&
      Array.isArray(c.duration_s_presets) && c.tbf_editable === false && c.tbf_rate_mbps > 0 &&
      c.tbf_rate_bytes_per_sec * 8 === c.tbf_rate_mbps * 1_000_000 &&
      ["l1_overhead_bytes","max_rate_l2_kbps","l1_limit_kbps","frame_bytes_min","frame_bytes_max","matrix_frame_bytes",
       "duration_s_min","duration_s_max","duration_s_default","vid","pcp","tbf_rate_mbps","tbf_rate_bytes_per_sec"].every(k => Number.isSafeInteger(c[k]));
  }
  async function getContract(globalRead, scopedRead) {
    let contract;
    try { contract = await globalRead(); } catch { /* Older GNS3 ingress exposes the scoped alias. */ }
    if (!usable(contract)) contract = await scopedRead("/live-contract");
    if (!usable(contract)) throw Error("Сервер вернул неполный контракт live.");
    return contract;
  }
  function calculate(c, profile) {
    const {rate_kbps:rate, frame_bytes:frame, pcp} = profile;
    const validFrame = Number.isSafeInteger(frame) && frame >= c.frame_bytes_min && frame <= c.frame_bytes_max;
    const max = validFrame ? Math.min(c.max_rate_l2_kbps,Math.floor((c.l1_limit_kbps*frame-1)/(frame+c.l1_overhead_bytes))) : null;
    const l1 = validFrame && Number.isFinite(rate) ? rate*(frame+c.l1_overhead_bytes)/frame : null;
    let error = "";
    if (!validFrame) error = `Введите длину от ${c.frame_bytes_min} до ${c.frame_bytes_max} Б.`;
    else if (!Number.isSafeInteger(rate) || rate < 0 || rate > max) error = `Для кадра ${frame} Б допустимо 0–${fmt(max)} кбит/с L2. Лимит L1 строго ниже ${fmt(c.l1_limit_kbps/1000)} Мбит/с.`;
    else if (pcp !== c.pcp) error = `Фоновый поток требует PCP ${c.pcp}.`;
    return {max,l1,error};
  }
  function profileError(c,p) {
    if (!Number.isSafeInteger(p.duration_s) || p.duration_s < c.duration_s_min || p.duration_s > c.duration_s_max)
      return `Длительность от ${c.duration_s_min} до ${c.duration_s_max} с.`;
    if (p.tbf_mbps !== c.tbf_rate_mbps) return "Значение TBF не совпадает с закреплённым ELF.";
    return calculate(c,p).error;
  }
  function gate(state, pending=false) {
    if (pending) return "Запрос выполняется.";
    if (!state?.lock || state.lock.status_known !== true) return "Состояние блокировки ещё не подтверждено.";
    if (state.active) return "Стенд занят · активен " + (modeNames[state.active.mode] || "прогон") + ".";
    if (state.lock.blocked !== false) return state.lock.reason || "Стенд занят · удерживается console-lock.";
    return "";
  }
  function loadSpec(c,mode,profile,level) {
    if (mode === "event" || mode === "trial") return {...profile};
    const row = c.levels.find(l => l.percent===level);
    if (!row) throw Error("Уровень отсутствует в контракте live.");
    return {rate_kbps:row.rate_l2_kbps,frame_bytes:c.matrix_frame_bytes,pcp:c.pcp};
  }
  function el(tag, cls, text) {
    const n=document.createElement(tag);
    if (cls) n.className=cls;
    if (text != null) n.textContent=text;
    return n;
  }
  function button(label, fn, cls="gl-button") {
    const b=el("button",cls,label); b.type="button"; b.onclick=fn; return b;
  }
  function section(parent,title) {
    const card=el("section","gl-card");
    card.append(el("h3","",title)); parent.append(card); return card;
  }
  function row(parent) { const g=el("div","gl-fields");parent.append(g);return g; }
  function field(parent,label,input) {
    const l=el("label","gl-field");l.append(el("span","",label),input);parent.append(l);return input;
  }
  function numeric(parent,label,value,min,max,write) {
    const i=el("input"); Object.assign(i,{type:"number",step:"1",required:true,min,max,value});
    i.oninput=()=>write(i.value==="" ? null : i.valueAsNumber);
    return field(parent,label,i);
  }
  function pick(parent,label,options,selected,change) {
    const i=el("select");
    for (const [value,name] of options) {const o=el("option","",name);o.value=value;i.append(o);}
    i.value=selected;i.onchange=()=>change(i.value);return field(parent,label,i);
  }
  function chips(parent,label,numbers,set,caption=n=>fmt(n)) {
    const group=el("div","gl-chips");group.setAttribute("role","group");group.setAttribute("aria-label",label);
    for(const n of numbers) group.append(button(caption(n),()=>set(n),"gl-chip"));
    parent.append(group);
  }
  function dl(parent,items) {
    const d=el("dl","gl-kv");
    for(const [k,v] of items) d.append(el("dt","",k),el("dd","",v ?? "—"));
    parent.append(d);
  }
  function note(parent,text,cls="gl-note") {const x=el("p",cls,text);parent.append(x);return x;}
  function disclosure(parent,title,data) {
    const d=el("details","gl-details"); d.append(el("summary","",title),el("pre","",JSON.stringify(data,null,2)));parent.append(d);
  }
  function facts(runtime) {
    const q=typeof runtime.qdisc==="string"?runtime.qdisc:runtime.qdisc?.kind;
    return [["Очередь eth0",q ? q+(q==="tbf" && Number.isFinite(runtime.limit_bps)?" · "+fmt(runtime.limit_bps/1e6)+" Мбит/с":"") : "Чтение qdisc не подтверждено"],
      ["Процессы генератора",runtime.generator_count],["Интерфейс / TAP",runtime.tap ? "eth0 · "+runtime.tap : "—"],
      ["SHA-256 ELF",runtime.elf_sha256 ? runtime.elf_sha256.slice(0,12)+"… · "+(runtime.elf_ok?"OK":"Drift")
        : runtime.elf_ok===false ? "Drift · проверка SHA-256 не пройдена" : "Пиннинг не подтверждён"]];
  }
  function charge(parent,c,p,edited,{time=false}={}) {
    const g=row(parent);
    const rate=numeric(g,"Скорость L2, кбит/с",p.rate_kbps,0,c.max_rate_l2_kbps,n=>update("rate_kbps",n));
    const size=numeric(g,"Кадр L2 без FCS, Б",p.frame_bytes,c.frame_bytes_min,c.frame_bytes_max,n=>update("frame_bytes",n));
    const sec=time?numeric(g,"Длительность, с",p.duration_s,c.duration_s_min,c.duration_s_max,n=>update("duration_s",n)):null;
    const presets=el("div","gl-presets");parent.append(presets);
    const presetRow=(label,values,key,input,caption)=>{
      const part=el("div","gl-preset-row");part.append(el("span","",label));presets.append(part);
      chips(part,label,values,n=>{input.value=n;update(key,n);},caption);
    };
    presetRow("Скорость L2",c.levels.map(l=>l.rate_l2_kbps),"rate_kbps",rate,n=>fmt(n/1000)+" Мбит/с");
    presetRow("Длина кадра",c.frame_bytes_presets,"frame_bytes",size,n=>n+" Б");
    if(sec) presetRow("Длительность",c.duration_s_presets,"duration_s",sec,n=>n+" с");
    const result=el("p","gl-calculation");result.setAttribute("aria-live","polite");parent.append(result);
    function paint() {
      const calc=calculate(c,p);rate.max=calc.max ?? c.max_rate_l2_kbps;
      result.dataset.invalid=String(Boolean(calc.error));
      result.textContent=calc.error || `L1 ${fmt(calc.l1/1000,6)} Мбит/с · потолок L2 ${fmt(calc.max)} кбит/с · +${c.l1_overhead_bytes} Б на кадр`;
    }
    function update(k,v) {p[k]=v;paint();edited();}
    paint();
  }
  function safeLink(parent,label,raw) {
    if(!raw) return;
    try {
      const url=new URL(raw,location.href);
      if (url.origin!==location.origin || !/^https?:$/.test(url.protocol)) return;
      const a=el("a","gl-button",label); a.href=url.href;parent.append(a);
    } catch { /* An incomplete artifact has no download link. */ }
  }
  function tick(callback, signal, ms) {
    let timer;
    const run=async()=>{
      if(signal.aborted)return;
      try{if(!document.hidden)await callback();} finally{if(!signal.aborted)timer=setTimeout(run,ms);}
    };
    timer=setTimeout(run,ms);signal.addEventListener("abort",()=>clearTimeout(timer),{once:true});
  }
  function background(host, options) {
    const {request,readContract}=options, ctl=new AbortController();
    const screen=el("div","gl-live gl-bg");
    host.append(screen);
    let contract, saved, draft, runtime, runs, pending=false, loadError="", message="";
    let save,reset,start,stop,reason,linux,raw,trial,profileFields,limiterNote;
    const dirty=()=>!!saved && Object.keys(saved).some(k=>draft[k]!==saved[k]);
    const alive=()=>!ctl.signal.aborted;
    function actions() {
      if(!start)return;
      const lock=gate(runs,pending), invalid=profileError(contract,draft);
      save.disabled=Boolean(lock||invalid||!dirty());
      reset.disabled=Boolean(lock);
      const target=runtime?.target_name;
      const startError=lock || invalid || (dirty()?"Сохраните параметры перед проверкой.":"") ||
        (!runtime?.elf_ok?"Проверка SHA-256 ELF не пройдена.":"") ||
        (!target?"Получатель не подтверждён.":"") || (draft.rate_kbps===0?"Выберите положительную скорость для проверки генератора.":"");
      start.disabled=Boolean(startError);start.title=startError;
      stop.disabled=pending || runs?.active?.mode!=="trial";
      reason.textContent=loadError || message || startError;
      profileFields.disabled=pending;
    }
    function observed() {
      if(!linux)return;
      linux.replaceChildren();dl(linux,facts(runtime));
      const pin=runtime.expected_elf_sha256;
      const source=/^[a-f0-9]{64}$/i.test(pin) ? pin.slice(0,8)+"…" : "(эталон SHA-256 не получен)";
      const target=runtime.target_name ? "Получатель "+runtime.target_name+" задан в этом ELF. " : "";
      limiterNote.textContent="Лимит жёстко проверяет закреплённый ELF "+source+". "+target+
        "TBF действует только во время отправки. После неё восстанавливается fq_codel.";
      const active=runs?.active, latest=active?.mode==="trial"?active:runs?.last?.mode==="trial"?runs.last:null;
      trial.replaceChildren();
      if(latest) {
        const p=latest.progress || {};
        dl(trial,[["Состояние",statuses[latest.status]||latest.status],["Время",fmt(p.elapsed_s)+" / "+fmt(p.duration_s ?? saved.duration_s)+" с"],
          ["Предложено L2 / L1",fmt(p.offered_l2_mbps)+" / "+fmt(p.offered_l1_mbps)+" Мбит/с"],["Кадры",p.frames],["seq64",p.seq64]]);
      }
      raw.replaceChildren();disclosure(raw,"Факт в Linux",runtime);disclosure(raw,"Полный JSON",{profile:saved,runtime,run:latest});
    }
    async function poll() {
      try {
        const [bg,state]=await Promise.all([request("/background-profile"),request("/live-runs")]);
        if(!alive())return;
        const editing=dirty();
        runs=state;runtime=bg.runtime;loadError="";
        if(!editing && !pending && JSON.stringify(saved)!==JSON.stringify(bg.profile)){
          saved={...bg.profile};draft={...saved};draw();
        } else {observed();actions();}
      } catch(e){if(alive()){runs=null;loadError=e.message;actions();}}
    }
    async function act(fn) {
      if(pending)return;
      pending=true;message="";actions();
      try{await fn();}catch(e){if(alive())message=e.message;}
      finally{if(alive()){await poll();pending=false;actions();}}
    }
    async function persist(profile) {
      const result=await request("/background-profile",{profile});
      if(!alive())return;
      saved={...result.profile};draft={...saved};runtime=result.runtime || runtime;message="Параметры bg-01 сохранены.";draw();
    }
    function draw() {
      screen.replaceChildren();
      const observedCard=section(screen,"Фактическое состояние");linux=el("div");observedCard.append(linux);
      const config=section(screen,"Параметры bg-01");
      profileFields=el("fieldset","gl-plain");profileFields.setAttribute("aria-label","Профиль генератора");config.append(profileFields);
      charge(profileFields,contract,draft,()=>{message="";actions();},{time:true});
      note(profileFields,`Длина кадра применяется к ручным и событийным запускам. В матрице и стационарном окне — ${contract.matrix_frame_bytes} Б.`);
      dl(config,[["Получатель",[runtime.target_name,runtime.target_mac].filter(Boolean).join(" · ") || "Не подтверждён"],["Маршрут",Array.isArray(runtime.route)?runtime.route.join(" → "):runtime.route],
        ["Тег",`802.1Q VID ${contract.vid} / PCP ${contract.pcp} → Q3 · строгая Q0 для GOOSE`],
        ["Лимит TBF",fmt(contract.tbf_rate_mbps)+" Мбит/с ("+fmt(contract.tbf_rate_bytes_per_sec,0)+" Б/с)"]]);
      limiterNote=note(config,"");
      const buttons=el("div","gl-actions");config.append(buttons);
      save=button("Сохранить параметры bg-01",()=>{if(!save.disabled)act(()=>persist({...draft}));},"gl-button gl-primary");
      reset=button("Сбросить к эталону",()=>{if(!reset.disabled)act(()=>persist({pcp:contract.pcp,frame_bytes:contract.matrix_frame_bytes,rate_kbps:0,duration_s:contract.duration_s_default,tbf_mbps:contract.tbf_rate_mbps}));});
      reset.title=`${contract.matrix_frame_bytes} Б · PCP ${contract.pcp} · ${contract.duration_s_default} с · TBF ${contract.tbf_rate_mbps} Мбит/с`;
      buttons.append(save,reset);
      const test=section(screen,"Пробный запуск генератора");
      const bar=el("div","gl-actions");start=button("Запустить проверку (live)",()=>{if(!start.disabled)act(async()=>{
        const job=await request("/live-runs",{mode:"trial"});runs={...runs,active:job};message="";});},"gl-button gl-primary");
      stop=button("Остановить",()=>{if(!stop.disabled)act(async()=>{await request("/live-runs/"+encodeURIComponent(runs.active.id)+"/stop",{});message="Запрошена остановка.";});});
      bar.append(start,stop);test.append(bar);
      reason=note(test,"");reason.setAttribute("role","status");trial=el("div");test.append(trial);
      raw=el("div","gl-disclosures");screen.append(raw);observed();actions();
    }
    async function init() {
      const [c,bg,state]=await Promise.all([getContract(readContract,request),request("/background-profile"),request("/live-runs")]);
      if(!alive())return;contract=c;runtime=bg.runtime;saved={...bg.profile};draft={...saved};runs=state;draw();
      tick(poll,ctl.signal,3000);
    }
    note(screen,"Чтение параметров bg-01…");
    init().catch(e=>{if(alive()){screen.replaceChildren();note(screen,e.message,"gl-error");}});
    return {dirty,pending:()=>pending,dispose:()=>ctl.abort()};
  }
  function badge(text,tone="neutral") {
    const b=el("span","gl-badge",text);b.dataset.tone=tone;return b;
  }
  function preflightCard(parent,p) {
    const badges=el("div","gl-badges");parent.append(badges);
    if(!p) {badges.append(badge("Ожидает проверки"));return;}
    const b=p.background||{}, lock=p.lock||{};
    badges.append(badge(topologyNames[p.topology] || p.topology || "Топология неизвестна"),
      badge(lock.status_known && !lock.blocked?"console-lock свободен":"console-lock занят",lock.status_known && !lock.blocked?"ok":"warn"),
      badge("OVS "+fmt(p.ports_verified)+"/"+fmt(p.ports_total)+(p.port_rate_mbps?" × "+fmt(p.port_rate_mbps)+" Мбит/с":""),p.ports_total>0 && p.ports_verified===p.ports_total?"ok":"warn"),
      badge("offload off "+fmt(p.offload_off)+" · drift "+(Array.isArray(p.drift)?p.drift.length:"—"),p.drift?.length===0?"ok":"warn"),
      badge("GOOSE "+fmt(p.subscriptions_active)+"/"+fmt(p.subscriptions_total)+" active",p.subscriptions_total>0 && p.subscriptions_active===p.subscriptions_total?"ok":"warn"),
      badge("confRev "+(p.command_conf_rev==null?"":p.command_conf_rev+" · ")+(p.confrev_ok?"OK":"проверить"),p.confrev_ok?"ok":"warn"),
      badge("bg-01 · "+(typeof b.qdisc==="string"?b.qdisc:b.qdisc?.kind||"очередь неизвестна")+" · "+fmt(b.generator_count)+" ген."),
      badge("ELF "+(b.elf_sha256?.slice(0,8)||"—")+" · "+(b.elf_ok?"OK":"проверить"),b.elf_ok?"ok":"warn"));
    for(const issue of p.issues||[])note(parent,typeof issue==="string"?issue:issue.detail || issue.message,"gl-error");
  }
  function runCard(parent,job,active,stopCb,stopPending,analysisUrl) {
    if(!job){parent.append(badge("ГОТОВ"));note(parent,"Сейчас нет активного прогона.");return;}
    const p=job.progress||{}, stat=job.status;
    const top=el("div","gl-card-line");top.append(badge(statuses[stat]||stat,active?"active":stat==="passed"?"ok":stat==="failed"?"bad":"neutral"),
      el("strong","",modeNames[job.mode]||job.scenario||"Прогон"));parent.append(top);
    if(active) {
      const phase=phases[p.phase]||p.phase||"Подготовка";
      note(parent,[phase,p.n?`окно ${p.k ?? 0}/${p.n}`:"",topologyNames[p.topology],p.percent!=null?p.percent+"% L2":""].filter(Boolean).join(" · "));
      const bar=el("progress","gl-progress");bar.setAttribute("aria-label","Ход прогона");
      if(["matrix","stationary"].includes(job.mode)){
        const stages=["Переключение","Прогрев","Измерение","Чтение очередей","AC-5"];
        const stage=stages.indexOf(phase);
        if(stage>=0){bar.max=stages.length;bar.value=stage+1;}
        const steps=el("div","gl-stages");
        for(const [i,name] of stages.entries()) {
          const label=el("span","",name);if(i===stage)label.setAttribute("aria-current","step");
          steps.append(label);
        }
        parent.append(steps);
      }else if(p.duration_s>0){bar.max=p.duration_s;bar.value=p.elapsed_s||0;}
      parent.append(bar);
    }
    if(["matrix","stationary"].includes(job.mode)){
      const crit=job.criteria || {};
      if(!active && job.mode==="matrix")note(parent,"Худшие значения по измеренным окнам и парам.");
      const verdict=b=>b==null?"—":b?"Подтверждено":"Проверка не пройдена";
      dl(parent,[["Сбросы Q0",crit.q0_drops],["Потери GOOSE",crit.goose_lost],
        ["P95 / P99, мс",fmt(crit.p95_ms,3)+" / "+fmt(crit.p99_ms,3)],["Чистота FDB",verdict(crit.fdb)],["Возврат AC-5",verdict(crit.ac5)]]);
    }else if(job.mandatory_checks?.status){
      note(parent,"Обязательные критерии · "+job.mandatory_checks.status);
    }
    if(job.error)note(parent,job.error,"gl-error");
    const links=el("div","gl-actions");parent.append(links);
    if(active) {
      const s=button("Остановить прогон",stopCb);s.title="Безопасное завершение и возврат AC-5";s.disabled=stopPending;links.append(s);
    }
    if(analysisUrl && (job.links?.report || job.archive))safeLink(links,"Открыть отчёт",analysisUrl(job));
    safeLink(links,"Скачать архив",job.links?.archive || (["event","manual"].includes(job.mode) && job.archive && job.project &&
      "/goose-lab/panel/"+encodeURIComponent(job.project)+"/scenario-runs/"+encodeURIComponent(job.id)+"/archive"));
    safeLink(links,"JSON (run.schema)",job.links?.json);
  }
  function recent(parent,runs,analysisUrl) {
    if(!runs?.length){note(parent,"Сохранённых прогонов пока нет.");return;}
    const list=el("ol","gl-history");parent.append(list);
    for(const run of runs.slice(0,8)){
      const li=el("li"), x=run.started_ns?new Date(run.started_ns/1e6):new Date(run.started_at_utc || run.started_at || NaN);
      const side=el("div");side.append(el("strong","",modeNames[run.mode]||run.scenario||"Прогон"),
        el("small","",[Number.isFinite(x.getTime())?x.toLocaleString("ru-RU"):"",topologyNames[run.progress?.topology || run.topology],run.progress?.percent!=null?run.progress.percent+"%":""].filter(Boolean).join(" · ")));
      li.append(side,badge(statuses[run.status]||run.status || "—",run.status==="passed"?"ok":"neutral"));
      if(run.id && (run.links?.report || run.archive))safeLink(li,"Анализ",analysisUrl(run));list.append(li);
    }
  }
  function scenarios(host,options) {
    const {project,request,readContract,initialScenario,workspaceUrl}=options, ctl=new AbortController();
    const supported=Object.hasOwn(projects,project);
    const screen=el("section","gl-live gl-lab"), title=el("h1","gp-page-title","Сценарии и испытания");
    const nav=el("nav","gp-experiment-nav");nav.setAttribute("aria-label","Сценарии и испытания");
    const edit=el("a","","Редактор сценариев"), test=el("a","","Подготовка и запуск"), manual=el("a","","Ручная запись");
    edit.href=workspaceUrl("tests",{labMode:"edit",labScenario:initialScenario});test.href=workspaceUrl("tests");test.setAttribute("aria-current","page");
    manual.href=workspaceUrl("tests",{labMode:"manual"});nav.append(edit,test,manual);
    screen.append(title,nav);host.append(screen);
    const layout=el("div","gl-layout"),left=el("div","gl-left"),right=el("aside","gl-right");
    layout.append(left,right);screen.append(layout);
    const config=section(left,"Подготовка и запуск"), modes=el("div","gl-modes");modes.setAttribute("role","group");modes.setAttribute("aria-label","Режим запуска");config.append(modes);
    const form=el("div","gl-form"), summary=el("div","gl-budget"), actions=el("div","gl-actions");
    config.append(form,summary,actions);
    const start=button("Запустить",()=>launch(),"gl-button gl-primary");actions.append(start);
    const reason=note(config,"Чтение параметров стенда…");reason.setAttribute("role","status");
    const prep=section(right,"Готовность стенда"), preButton=button("Проверить перед запуском",()=>observe());
    const pf=el("div","gl-readiness");prep.append(pf,preButton);
    const current=section(right,"Текущий / последний прогон"),currentBody=el("div");current.append(currentBody);
    const history=section(right,"Недавние прогоны"),list=el("div");history.append(list);
    let c,bg,draft,collection=[],eventId="",item,validPlan=false,planMsg="",deadlines={},withBg=false;
    let mode="event",level,settle,cooldown,measure,rxTail,estimate,eventDefaults;
    let runs,checks,checkBusy=false,pending=false,ready=false,loading=false,stopPending=false,message="",planError="",planTimer,planGen=0,scenarioGen=0,stateGen=0;
    const alive=()=>!ctl.signal.aborted;
    const analysisUrl=job=>workspaceUrl("analysis",["event","manual"].includes(job.mode)?{labRun:job.id}:{labLive:job.id}).href;
    for(const k of ["event","stationary"]) {
      const label={event:"Событийный сценарий",stationary:modeNames.stationary}[k];
      const b=button(label,()=>{if(mode===k||pending)return;mode=k;message="";draw();},"gl-mode");
      b.dataset.mode=k;modes.append(b);
    }
    function payload() {
      return {mode,topologies:[projects[project]],levels:[level],
        repeats:1,settle_s:settle,measure_s:measure,cooldown_s:cooldown};
    }
    function eventBody() {
      return {revision:item.revision,deadlines:{...deadlines},traffic:withBg && draft.rate_kbps>0 ?
        {source:"bg-01",target:bg.runtime.target_name,pcp:draft.pcp,frame_bytes:draft.frame_bytes,rate_kbps:draft.rate_kbps}:null};
    }
    function inputError() {
      if(mode==="stationary" && !supported)return checks?.stationary_reason || stationaryReason;
      if(!ready)return "Читаем параметры стенда.";
      if(mode==="event"){
        if(!item||!validPlan)return planMsg || "Выберите и проверьте сценарий.";
        if(!Object.values(deadlines).every(v=>Number.isSafeInteger(v)&&v>0&&v<=1000000))return "Проверьте сроки сценария в микросекундах.";
        if(withBg)return calculate(c,draft).error || (!bg.runtime.target_name?"Не подтверждён получатель фона.":"");
      } else {
        if(!Number.isSafeInteger(settle)||settle<0||!Number.isSafeInteger(cooldown)||cooldown<0)return "Проверьте длительности фаз.";
        if(mode==="stationary" && (!Number.isSafeInteger(measure)||measure<c.duration_s_min||measure>c.duration_s_max))return "Длительность окна вне диапазона.";
        if(!estimate)return planError || "Вычисляется план окон.";
      }
      return "";
    }
    function controls(){
      const readyForMode=mode==="event" && !supported ? checks?.event_ready : checks?.ready;
      const why=gate(runs,pending) || inputError() || (!readyForMode?"Проверка готовности стенда ещё не пройдена.":"");
      start.disabled=Boolean(why);start.title=why;
      reason.textContent=message || why || "Стенд готов к запуску.";
      reason.dataset.state=why?"wait":"ok";
      for(const b of modes.children){b.disabled=pending;b.setAttribute("aria-pressed",String(b.dataset.mode===mode));}
      start.textContent={event:"Запустить сценарий",stationary:"Запустить окно"}[mode];
      preButton.disabled=checkBusy;preButton.textContent=checkBusy?"Проверяем…":"Проверить перед запуском";
    }
    function paintRight(){
      pf.replaceChildren();preflightCard(pf,checks);
      currentBody.replaceChildren();runCard(currentBody,runs?.active || runs?.last,Boolean(runs?.active),stop,stopPending,analysisUrl);
      list.replaceChildren();recent(list,runs?.recent,analysisUrl);controls();
    }
    async function state(){
      const stamp=++stateGen;
      try {
        const observed=await request("/live-runs"); if(!alive() || stamp!==stateGen)return;
        const finished=Boolean(runs?.active && !observed.active);
        runs=observed;if(!runs.active)stopPending=false;paintRight();
        if(finished && !ready)await init();
      } catch(e){if(alive()&&stamp===stateGen){runs=null;message=e.message;paintRight();}}
    }
    async function observe(){
      if(checkBusy)return;
      checkBusy=true;controls();
      try{const x=await request("/live-preflight");if(alive()){checks=x;message="";}}
      catch(e){if(alive()){checks=null;message=e.message;}}
      finally{if(alive()){checkBusy=false;paintRight();}}
    }
    function budget() {
      summary.replaceChildren();
      if(mode==="event"){
        if(item && validPlan) summary.append(phaseSummary(eventTiming(eventDefaults,item.scenario)));
        return;
      }
      if(!supported)return;
      summary.append(phaseSummary({settle_s:settle,measure_s:measure,rx_tail_s:rxTail,cooldown_s:cooldown}));
      summary.append(el("h4","","Бюджет серии"));
      if(!estimate){note(summary,planError||"Рассчитываем план…");return;}
      const n=Array.isArray(estimate.windows)?estimate.windows.length:estimate.window_count;
      dl(summary,[["Окна",fmt(n)+" · "+duration(estimate.window_seconds)],
        ["Переключения",fmt(estimate.switches)+" · "+duration(estimate.switch_seconds)],["Всего",duration(estimate.total_seconds)]]);
    }
    function plan(){
      const stamp=++planGen;clearTimeout(planTimer);estimate=null;planError="";budget();controls();
      if(mode==="event" || !supported)return;
      const body=payload();
      if(!body.topologies.length || !body.levels.length || !Number.isSafeInteger(body.repeats) || body.repeats<1 || body.repeats>3 ||
        !Number.isSafeInteger(body.settle_s) || body.settle_s<0 || !Number.isSafeInteger(body.cooldown_s) || body.cooldown_s<0 ||
        !Number.isSafeInteger(body.measure_s) || body.measure_s<c.duration_s_min || body.measure_s>c.duration_s_max)return;
      planTimer=setTimeout(async()=>{
        try{const v=await request("/live-plan",body);if(stamp===planGen)estimate=v;}
        catch(e){if(stamp===planGen)planError=e.message;}
        if(alive()&&stamp===planGen){budget();controls();}
      },180);
    }
    async function selectScenario(id){
      const stamp=++scenarioGen;eventId=id;item=null;validPlan=false;planMsg=id?"Проверяем сохранённый план…":"Выберите сохранённый план.";draw();
      if(!id)return;
      try{
        const saved=await request("/scenarios/"+encodeURIComponent(id));
        if(stamp!==scenarioGen||!alive())return;
        const checked=await request("/scenarios/check",{name:saved.scenario.name,revision:saved.revision,
          ...(saved.source?{source:saved.source}:{script:saved.script})});
        if(stamp!==scenarioGen||!alive())return;
        validPlan=checked.scenario?.actions?.length===saved.scenario.actions.length && !(checked.errors?.length);
        item={...saved,scenario:{...saved.scenario,...checked.scenario}};planMsg=validPlan?"План проверен":"Валидация плана не пройдена";
      }catch(e){if(stamp===scenarioGen)planMsg=e.message;}
      if(alive()&&stamp===scenarioGen)draw();
    }
    function drawEvent(){
      const g=row(form), opts=collection.map(s=>[s.id,s.name]);
      pick(g,"Сохранённый сценарий",[["","Выберите сценарий"],...opts],eventId,selectScenario);
      const steps=item?.scenario.actions;
      note(form,steps ? `${steps.length} шагов · ${duration(Math.max(0,...steps.map(a=>a.at_ms))/1000)} · ${planMsg}` : planMsg);
      edit.href=workspaceUrl("tests",{labMode:"edit",labScenario:eventId});
      const advanced=el("details","gl-details");
      advanced.append(el("summary","","Допуски точности планировщика (расширенные)"));
      form.append(advanced);
      const time=row(advanced);
      numeric(time,"Максимальное опоздание, мкс",deadlines.max_late_us,1,1000000,n=>{deadlines.max_late_us=n;controls();});
      numeric(time,"Максимальный разброс группы, мкс",deadlines.max_skew_us,1,1000000,n=>{deadlines.max_skew_us=n;controls();});
      if(!supported)return;
      form.append(el("h4","","Фоновая нагрузка (live)"));
      const l=el("label","gl-toggle"),check=el("input");check.type="checkbox";check.checked=withBg;check.onchange=()=>{withBg=check.checked;draw();};
      l.append(check,el("span","","Использовать bg-01"));form.append(l);
      if(withBg){charge(form,c,draft,controls);note(form,`bg-01 → ${bg.runtime.target_name || "—"} · VID ${c.vid} / PCP ${c.pcp} · ${c.ethertype}`);}
    }
    function drawWindow(){
      if(!supported){
        note(form,checks?.stationary_reason || stationaryReason,"gl-error");
        note(form,"Доступны событийный сценарий и ручная запись на вкладке «Схема и устройства».");
        return;
      }
      pick(row(form),"Уровень L2",c.levels.map(l=>[String(l.percent),l.percent+"% · "+fmt(l.rate_l2_kbps)+" кбит/с"]),String(level),v=>{level=Number(v);draw();});
      const g=row(form);
      numeric(g,"Измерение, с",measure,c.duration_s_min,c.duration_s_max,n=>{measure=n;plan();});
      numeric(g,"Прогрев, с",settle,0,600,n=>{settle=n;plan();});
      numeric(g,"Выдержка, с",cooldown,0,600,n=>{cooldown=n;plan();});
      const spec=loadSpec(c,mode,draft,level);
      note(form,`Кадр L2 · ${spec.frame_bytes} Б без FCS · PCP ${spec.pcp}`);
      if(level===0)note(form,"0% · Чистый базлайн GOOSE · генератор не запускается.","gl-baseline");
      note(form,"Предлагаемый L1 · "+fmt(calculate(c,spec).l1/1000,3)+" Мбит/с");
    }
    function draw(){
      if(!alive() || !c)return;
      form.replaceChildren();
      if(mode==="event")drawEvent();else drawWindow();
      plan();
    }
    async function launch(){
      if(start.disabled || pending)return;
      pending=true;message="";controls();
      try{
        ++stateGen;
        const fresh=await request("/live-runs");runs=fresh;
        const why=gate(fresh)||inputError();if(why)throw Error(why);
        if(mode==="event"){
          const body=eventBody(), path="/scenarios/"+encodeURIComponent(eventId);
          const preview=await request(path+"/prepare",body);
          if(!preview.ready)throw Error((preview.checks||[]).filter(x=>x.level==="error").map(x=>x.detail).join(" · ") || "Подготовка сценария не пройдена.");
          await request(path+"/play",{...body,preparation_revision:preview.revision});
        }else await request("/live-runs",payload());
      }catch(e){if(alive())message=e.message;}
      finally{if(alive()){await state();pending=false;controls();}}
    }
    async function stop(){
      const job=runs?.active;if(!job || stopPending)return;
      stopPending=true;paintRight();
      const url=["event","manual","scenario"].includes(job.mode)?"/scenario-runs/":"/live-runs/";
      try{await request(url+encodeURIComponent(job.id)+"/stop",{});}
      catch(e){message=e.message;stopPending=false;}
      if(alive())await state();
    }
    async function init(){
      if(loading || !alive())return;loading=true;
      try{
        const [contract,background,scen,defaults]=await Promise.all([getContract(readContract,request),supported?request("/background-profile"):null,request("/scenarios"),supported?request("/live-plan",{mode:"stationary"}):null]);
        if(!alive())return;
        c=contract;bg=background;draft={...bg?.profile};collection=scen.scenarios;eventDefaults=scen.window_defaults;
        deadlines=runDeadlines(scen.deadline_defaults,new URL(location.href).searchParams);
        level=c.levels[0].percent;measure=defaults?.timing.measure_s ?? c.duration_s_default;ready=true;
        settle=defaults?.timing.settle_s;cooldown=defaults?.timing.cooldown_s;rxTail=defaults?.timing.rx_tail_s;
        const id=collection.some(s=>s.id===initialScenario)?initialScenario:collection[0]?.id || "";
        await Promise.all([selectScenario(id),observe()]);
      }catch(e){if(alive()){message=e.message;controls();}}finally{loading=false;}
    }
    controls();state();tick(state,ctl.signal,2200);init();
    return ()=>{ctl.abort();clearTimeout(planTimer);};
  }
  async function review(host,{request,id,workspaceUrl}) {
    const screen=el("section","gl-live gl-lab");host.append(screen);
    screen.append(el("h1","gp-page-title","Анализ прогона"));
    safeLink(screen,"К сценариям и испытаниям",workspaceUrl("tests").href);
    const result=section(screen,"Результат"),loading=note(result,"Чтение отчёта…");
    try {
      const job=await request("/live-runs/"+encodeURIComponent(id)+"/report");
      if(!screen.isConnected)return;
      loading.remove();runCard(result,job,false,null,false,null);
      const windows=job.outcomes?.windows;
      if(Array.isArray(windows) && windows.length) {
        const card=section(screen,"Измеренные окна"), table=el("table","gl-window-table");
        const h=table.createTHead().insertRow();
        for(const text of ["Окно","Пара","Топология","Уровень L2","Результат"])h.append(el("th","",text));
        const b=table.createTBody();
        for(const w of windows) {
          const tr=b.insertRow();
          for(const text of [w.index,w.pair,topologyNames[w.topology]||w.topology,w.percent+"%",String(w.status).toUpperCase()])tr.insertCell().textContent=text;
        }
        card.append(table);
      }
    }catch(e){if(screen.isConnected)loading.textContent=e.message;}
  }
  const api={projects,getContract,calculate,profileError,gate,loadSpec,background,scenarios,review,
    eventTiming,editorTiming,phaseSummary,phaseScript,runDeadlines};
  if(typeof module!=="undefined"&&module.exports)module.exports=api;
  if(typeof window!=="undefined")window.GooseLive=api;
})();
