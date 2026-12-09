"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {execFileSync} = require("node:child_process");
const ui = require("../assets/panel/live.js");
const root=path.resolve(__dirname,"..");
const contract=JSON.parse(execFileSync(process.platform==="win32"?"python":"python3",["-B","-c",
  "import sys,json; sys.path.insert(0,'tools'); from live_contract import specification; print(json.dumps(specification()))"],{cwd:root,encoding:"utf8"}));
const pin=JSON.parse(fs.readFileSync(path.join(root,"tools/goose_bg_build.json"),"utf8")).elf_sha256;
const saved={pcp:contract.pcp,frame_bytes:64,rate_kbps:30000,duration_s:15,tbf_mbps:contract.tbf_rate_mbps};
const free={active:null,recent:[],last:null,lock:{blocked:false,status_known:true}};
const bg={runtime:{qdisc:{kind:"fq_codel"},generator_count:0,elf_sha256:pin,expected_elf_sha256:pin,elf_ok:true,
  target_name:"uso-01",target_mac:"02:42:ef:34:69:00",route:["tap-bg-cascade","tap-nps-far","tap-nps-near","tap-uso"],tap:"tap-bg-cascade"},profile:{...saved}};
const ready={ready:true,topology:"cascade",ports_verified:7,ports_total:7,offload_off:35,port_rate_mbps:100,
  drift:[],subscriptions_active:6,subscriptions_total:6,confrev_ok:true,command_conf_rev:6,background:bg.runtime,lock:free.lock,issues:[]};

test("live calculator follows the server envelope, including strict integer L1 limits and PCP",()=>{
  const calc=(rate,frame,pcp)=>ui.calculate(contract,{rate_kbps:rate,frame_bytes:frame,pcp});
  assert.equal(calc(72727,64,0).max,72727);
  assert.equal(calc(72727,64,0).l1,99999.625);
  assert.equal(calc(72727,64,0).error,"");
  for(const [rate,frame,pcp] of [[72728,64,0],[95001,1500,0],[95000,60,0],[10,1500,4]])
    assert.ok(calc(rate,frame,pcp).error);
  const changed=ui.calculate({...contract,l1_overhead_bytes:10,l1_limit_kbps:15000,max_rate_l2_kbps:20000},
    {frame_bytes:64,rate_kbps:12972,pcp:0});
  assert.equal(changed.max,12972);
  assert.equal(ui.loadSpec(contract,"stationary",saved,30).frame_bytes,contract.matrix_frame_bytes);
  for(const m of ["event","trial"])assert.equal(ui.loadSpec(contract,m,saved,30).frame_bytes,64);
  assert.equal(ui.loadSpec(contract,"stationary",saved,0).rate_kbps,0);
  assert.throws(()=>ui.loadSpec(contract,"stationary",saved,110));
  assert.ok(ui.profileError(contract,{...saved,tbf_mbps:100}));
});

test("global contract and ingress alias read only the backend",async()=>{
  let publicCalls=0,aliasCalls=0;
  const alias=async route=>{assert.equal(route,"/live-contract");++aliasCalls;return contract;};
  assert.equal(await ui.getContract(async()=>{publicCalls++;return contract;},alias),contract);
  assert.equal(publicCalls,1);assert.equal(aliasCalls,0);
  assert.equal(await ui.getContract(async()=>{throw Error("old ingress");},alias),contract);
  assert.equal(aliasCalls,1);
  await assert.rejects(ui.getContract(async()=>null,async()=>({})),/контракт/);
  for(const quantity of [undefined,0,"16875000",contract.tbf_rate_bytes_per_sec+1]){
    const incomplete={...contract,tbf_rate_bytes_per_sec:quantity};
    await assert.rejects(ui.getContract(async()=>incomplete,async()=>incomplete),/контракт/);
  }
});

// Run the actual renderers and their handlers using the subset of DOM used by the console.
class Element {
  constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.attributes={};this.textContent="";this.disabled=false;}
  setAttribute(k,v){this.attributes[k]=v;}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  get valueAsNumber(){return this.value===""?NaN:Number(this.value);}
  all(){return [this,...this.children.flatMap(n=>n.all())];}
  text(){return this.all().map(x=>x.textContent).join(" ");}
  button(name){const b=this.all().find(n=>n.tag==="button"&&n.textContent===name);assert.ok(b,name);return b;}
  input(label){const box=this.all().find(n=>n.tag==="label"&&n.children[0]?.textContent===label);assert.ok(box,label);return box.children[1];}
}
function fixtures(t,initial=free,runtime=bg.runtime){
  global.document={hidden:false,createElement:n=>new Element(n)};
  global.location=new URL("http://localhost/projects/demo");
  t.after(()=>{delete global.document;delete global.location;});
  let state=structuredClone(initial),profile={...saved};
  const calls=[], workspaceUrl=(page,params={})=>new URL("?"+new URLSearchParams({lab:page,...params}),global.location);
  const steps=[{at_ms:0},{at_ms:500}];
  const options={project:"0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d",initialScenario:"plan",workspaceUrl,
    readContract:async()=>contract,request:async(route,body)=>{
      calls.push({route,body});
      if(route==="/live-preflight")return {...ready,lock:state.lock,ready:!state.lock.blocked&&!state.active};
      if(route==="/live-runs" && !body)return structuredClone(state);
      if(route==="/live-runs" && body){state.active={mode:body.mode,status:"running",id:"run",progress:{},outcomes:{}};return state.active;}
      if(route==="/scenarios")return {scenarios:[{id:"plan",name:"Переключения команд"}],deadline_defaults:{max_late_us:5000,max_skew_us:500}};
      if(route==="/scenarios/plan")return {id:"plan",revision:2,script:"mock",scenario:{name:"Переключения команд",actions:steps}};
      if(route==="/scenarios/check")return {scenario:{actions:steps}};
      if(route==="/scenarios/plan/prepare")return {ready:true,revision:"proof"};
      if(route==="/scenarios/plan/play")return {id:"event"};
      if(route==="/live-plan")return {timing:{settle_s:5,cooldown_s:2},windows:Array(body?.mode==="stationary"?1:30),
        total_seconds:1740,window_seconds:1140,switch_seconds:600,switches:30};
      if(route==="/background-profile"){if(body)profile=body.profile;return {runtime,profile:{...profile}};}
      throw Error("Unexpected route "+route);
    }};
  return {options,calls,setState:s=>{state=s;}};
}
const settled=()=>new Promise(r=>setImmediate(r));
test("both guarded launch modes keep read-only readiness available while another trial runs",async t=>{
  const {options,calls}=fixtures(t,{...free,active:{id:"other",mode:"trial",status:"running",progress:{}}});
  const host=new Element("main"), dispose=ui.scenarios(host,options);t.after(dispose);await settled();
  assert.ok(host.all().some(n=>n.className==="gl-left"));assert.ok(host.all().some(n=>n.className==="gl-right"));
  const css=fs.readFileSync(path.join(root,"assets/panel/live.css"),"utf8");
  assert.match(css,/\.gl-layout\s*\{[^}]*grid-template-columns:minmax\(0,3fr\) minmax\(320px,2fr\)/);
  assert.match(css,/\.gl-field :is\(input, select\)[^}]+color-scheme:light/);
  for(const [switchTo,start] of [["Событийный сценарий","Запустить сценарий"],["Стационарное окно / серия уровней","Запустить окно"]]){
    host.button(switchTo).onclick();assert.equal(host.button(start).disabled,true);
    assert.match(host.text(),/Стенд занят/);
    const count=calls.length;const probe=host.button("Проверить перед запуском");assert.equal(probe.disabled,false);
    await probe.onclick();assert.deepEqual(calls.slice(count),[{route:"/live-preflight",body:undefined}]);
    if(switchTo!=="Событийный сценарий"){
      assert.match(host.text(),new RegExp(contract.matrix_frame_bytes+" Б"));assert.match(host.text(),/Чистый базлайн GOOSE/);
      assert.equal(host.all().some(n=>n.tag==="label"&&n.children[0]?.textContent==="Кадр L2 без FCS, Б"),false);
    }
  }
  assert.ok(ui.gate({...free,lock:{blocked:true,status_known:true}}));assert.ok(ui.gate({...free,lock:{blocked:false,status_known:false}}));
  assert.equal(calls.some(c=>c.route==="/live-runs"&&c.body),false);
});
test("event defaults to the saved frame, replay uses native verified preparation",async t=>{
  const {options,calls}=fixtures(t);
  const host=new Element("main"),dispose=ui.scenarios(host,options);t.after(dispose);await settled();
  const enabled=host.all().find(n=>n.tag==="input"&&n.type==="checkbox");
  enabled.checked=true;enabled.onchange();
  assert.equal(host.input("Кадр L2 без FCS, Б").value,saved.frame_bytes);
  const rate=host.input("Скорость L2, кбит/с");rate.value="72728";rate.oninput();
  assert.equal(host.button("Запустить сценарий").disabled,true);
  rate.value="72727";rate.oninput();assert.equal(host.button("Запустить сценарий").disabled,false);
  await host.button("Запустить сценарий").onclick();
  const writes=calls.filter(c=>c.route.endsWith("/prepare")||c.route.endsWith("/play"));
  assert.equal(writes.length,2);assert.equal(writes[1].body.preparation_revision,"proof");
  assert.deepEqual(writes[1].body.traffic,{source:"bg-01",target:"uso-01",pcp:0,frame_bytes:64,rate_kbps:72727});
});
test("bg-01 renders real facts and stores editable parameters; destination and TBF have no controls",async t=>{
  const {options,calls}=fixtures(t);
  const host=new Element("main"),editor=ui.background(host,options);t.after(editor.dispose);await settled();
  assert.match(host.text(),/fq_codel/);assert.match(host.text(),/02:42:ef:34:69:00/);
  assert.match(host.text(),/Факт в Linux/);assert.match(host.text(),/Полный JSON/);
  assert.doesNotMatch(host.text(),/Нет данных|Только чтение/);
  assert.equal(host.all().some(n=>n.tag==="select"),false);
  assert.deepEqual(host.all().filter(n=>n.tag==="input").map(n=>n.type),["number","number","number"]);
  const rate=host.input("Скорость L2, кбит/с");rate.value="72728";rate.oninput();
  assert.equal(host.button("Сохранить параметры bg-01").disabled,true);
  assert.equal(host.button("Запустить проверку (live)").disabled,true);
  rate.value="72727";rate.oninput();assert.equal(host.button("Сохранить параметры bg-01").disabled,false);
  host.button("Сохранить параметры bg-01").onclick();await settled();
  assert.equal(editor.dirty(),false);
  assert.deepEqual(calls.find(c=>c.route==="/background-profile"&&c.body).body.profile,{...saved,rate_kbps:72727});
  assert.equal(host.button("Запустить проверку (live)").disabled,false);
  host.button("Запустить проверку (live)").onclick();await settled();
  assert.deepEqual(calls.filter(c=>c.route==="/live-runs"&&c.body).map(c=>c.body),[{mode:"trial"}]);
  assert.equal(host.button("Запустить проверку (live)").disabled,true);
  assert.equal(host.button("Остановить").disabled,false);
});

test("the TBF contract and its expected ELF remain visible at idle, under active TBF and on pin drift",async t=>{
  for(const active of [false,true]){
    const runtime={...bg.runtime,qdisc:{kind:active?"tbf":"fq_codel"},limit_bps:active?132000000:null,
      generator_count:active?1:0,elf_ok:!active,elf_sha256:active?null:pin};
    const {options}=fixtures(t,free,runtime);
    const host=new Element("main"),editor=ui.background(host,options);t.after(editor.dispose);await settled();
    const display=host.text().replace(/[\u00a0\u202f]/g," ");
    assert.match(display,/Лимит TBF 135 Мбит\/с \(16 875 000 Б\/с\)/);
    assert.ok(display.includes("Лимит жёстко проверяет закреплённый ELF "+pin.slice(0,8)+"…"));
    assert.ok(display.includes("Получатель uso-01 задан в этом ELF."));
    assert.match(display,/TBF действует только во время отправки/);
    assert.match(display,active?/Очередь eth0 tbf · 132 Мбит\/с/:/Очередь eth0 fq_codel/);
    assert.match(display,active?/Drift · проверка SHA-256 не пройдена/:/… · OK/);
    assert.equal(host.all().some(n=>n.tag==="select"),false);
  }
});

test("the stationary control submits the selected project and window duration",async t=>{
  const {options,calls}=fixtures(t);
  const original=options.request;
  let planned;
  const stationaryPlan=new Promise(resolve=>{planned=resolve;});
  options.request=async(route,body)=>{
    const result=await original(route,body);
    if(route==="/live-plan"&&body.mode==="stationary"&&body.measure_s===15)planned(body);
    return result;
  };
  const host=new Element("main"),dispose=ui.scenarios(host,options);t.after(dispose);await settled();
  assert.doesNotMatch(host.text(),/Матрица \(Звезда vs Каскад\)/);
  host.button("Стационарное окно / серия уровней").onclick();
  const length=host.input("Измерение, с");length.value="15";length.oninput();
  assert.deepEqual((await stationaryPlan).topologies,["cascade"]);
  await settled();
  await host.button("Запустить окно").onclick();
  assert.equal(calls.find(c=>c.route==="/live-runs"&&c.body?.mode==="stationary").body.measure_s,15);
  assert.equal(calls.some(c=>c.body?.mode==="matrix"),false);
});

test("stationary is visible but every level is blocked on an unsupported project", async t=>{
  const {options,calls}=fixtures(t);
  options.project="aaaa0000-0000-4000-8000-000000000001";
  const request=options.request;
  options.request=async(route,body)=>{
    if(route==="/live-preflight")return {ready:false,stationary_supported:false,event_ready:true,lock:free.lock,issues:[]};
    return request(route,body);
  };
  const host=new Element("main"),dispose=ui.scenarios(host,options);t.after(dispose);await settled();
  assert.equal(host.button("Запустить сценарий").disabled,false);
  host.button("Стационарное окно / серия уровней").onclick();
  assert.equal(host.button("Запустить окно").disabled,true);
  assert.match(host.text(),/c05a041c.*star и cascade/s);
  assert.match(host.text(),/ручная запись на вкладке «Схема и устройства»/);
  assert.ok(!host.all().some(n=>n.tag==="label" && n.children[0]?.textContent==="Уровень L2"));
  assert.ok(!calls.some(c=>c.route==="/background-profile" || c.route==="/live-plan" || (c.route==="/live-runs" && c.body)));
});

test("event editor preserves separate millisecond phases and derives measure from the last action",()=>{
  const defaults={settle_s:2,rx_tail_s:1,cooldown_s:2};
  const action='at(1750, "kc-01", "commands", [true])';
  assert.equal(ui.phaseScript(defaults),"warmup(2000)\nrx_tail(1000)\ncooldown(2000)\n");
  assert.deepEqual(ui.editorTiming(action,defaults),{...defaults,measure_s:1.75});
  const script="warmup(0)\n# example\nrx_tail(1525)\ncooldown(31)\nat(0, \"kc-01\", \"cmd\", [true])\n"+action;
  assert.deepEqual(ui.editorTiming(script,defaults),{settle_s:0,measure_s:1.75,rx_tail_s:1.525,cooldown_s:.031});
  assert.equal(ui.editorTiming(script+"\nrx_tail(25)",defaults),null);
  assert.equal(ui.editorTiming("cooldown(600001)",defaults),null);
  assert.equal(ui.editorTiming("# новый сценарий",defaults).measure_s,null);
});

test("preparation reflects server-approved timing, stationary defaults and collapsed scheduler limits",async t=>{
  const {options}=fixtures(t), read=options.request;
  global.location=new URL("http://localhost/?labMaxLateUs=621&labMaxSkewUs=340");
  options.request=async(route,body)=>{
    const data=await read(route,body);
    if(route==="/scenarios") data.window_defaults={settle_s:2,rx_tail_s:1,cooldown_s:2};
    if(route==="/scenarios/check") data.scenario.window={rx_tail_s:.125};
    if(route==="/live-plan") Object.assign(data.timing,{settle_s:5,measure_s:30,rx_tail_s:1,cooldown_s:2});
    return data;
  };
  const host=new Element("main"), dispose=ui.scenarios(host,options);t.after(dispose);await settled();
  const times=()=>host.all().filter(n=>n.dataset.phase).map(n=>n.children[1].textContent);
  assert.deepEqual(times(),["2 с","0,5 с","0,125 с","2 с"]);
  assert.match(host.text(),/Итого · 4,625 с/);
  const advanced=host.all().find(n=>n.tag==="details" && n.children[0]?.textContent==="Допуски точности планировщика (расширенные)");
  assert.ok(advanced && !advanced.open);
  assert.equal(advanced.input("Максимальное опоздание, мкс").value,621);
  assert.equal(advanced.input("Максимальный разброс группы, мкс").value,340);
  host.button("Стационарное окно / серия уровней").onclick();
  assert.deepEqual(times(),["5 с","30 с","1 с","2 с"]);
  const length=host.input("Измерение, с");length.value="15";length.oninput();
  assert.deepEqual(times(),["5 с","15 с","1 с","2 с"]);
  assert.match(host.text(),/Итого · 23 с/);
  host.button("Событийный сценарий").onclick();
  assert.deepEqual(times(),["2 с","0,5 с","0,125 с","2 с"]);
});
