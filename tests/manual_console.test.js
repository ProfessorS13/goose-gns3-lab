"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const {manualBar,manualDatasetPayload}=require("../assets/panel/panel.js");

class Element extends EventTarget {
  constructor(tag) {
    super();Object.assign(this,{tag,children:[],dataset:{},attrs:{},classList:{add(){},toggle(){}},style:{removeProperty(){}}});
  }
  append(...els){for(const e of els){e.parent=this;this.children.push(e);}}
  replaceChildren(...els){this.children=els;if(this.tag==="select")this.value=els[0]?.value || "";}
  setAttribute(k,v){this.attrs[k]=v;}
  remove(){this.removed=true;if(this.parent)this.parent.children=this.parent.children.filter(e=>e!==this);}
  all(){return [this,...this.children.flatMap(e=>e.all())];}
}
const project="0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d";
const item={id:"9d827d01134948eeb6138035849f6b6a",project,mode:"manual",status:"running",phase:"measure"};
const free={blocked:false,status_known:true};
const tick=()=>new Promise(r=>setImmediate(r));

test("topology bar confirms devices and lock, shows time and actions, opens DataSet, finalizes and releases listeners",async t=>{
  const doc=Object.assign(new EventTarget(),{createElement:n=>new Element(n),body:new Element("body"),hidden:false});
  const previous=global.document;global.document=doc;
  t.after(()=>{if(previous===undefined)delete global.document;else global.document=previous;});
  let interval; t.mock.method(global,"setInterval",f=>{interval=f;return 101;});
  t.mock.method(global,"clearInterval",()=>{interval=undefined;});
  const scope=new AbortController(), seen=[],opened=[], states=[];
  let current=null,poll,confirm,disposed=false;
  const ui={visiblePoll:opts=>{poll=opts;return ()=>{disposed=true;};},
    ConfirmDialog:opts=>{confirm=opts;return {open:false};}};
  const path="/scenario-runs/"+item.id;
  const request=async (route,body)=>{
    seen.push([route,body]); if(route==="/console-lock") return current?.status==="running"?{blocked:true,status_known:true}:free;
    if(route==="/scenario-runs")return {run:current};
    if(route==="/stand")return {project_id:project,nodes:[{node_id:"dev",name:"kc-01",kind:"device",status:"started",config:{publications:[{}]}},
      {node_id:"stop",name:"spare",kind:"device",status:"stopped"}]};
    if(route==="/scenario-runs/manual" && body)return current={...item};
    if(route===path+"/manual-actions")return {elapsed_ms:65000,total:1,actions:[{t_ms:12,node:"kc-01",stream:"commands",status:"applied"}]};
    if(route===path+"/stop" && body)return current={...item,status:"recording",phase:"rx_tail"};
    throw Error(route);
  };
  const host=new Element("main");
  const bar=manualBar(host,{project,base:"/panel/"+project,ui,signal:scope.signal,request,
    link:(page,args)=>page+"/"+JSON.stringify(args),inspect:(...args)=>opened.push(args),state:(...args)=>states.push(args)});
  const by=label=>host.all().find(n=>n.textContent===label);
  const refresh=async()=>poll.update(await poll.read(scope.signal));
  assert.equal(by("Начать ручную запись").disabled,true);
  await refresh();
  const start=by("Начать ручную запись").onclick(); await tick();
  assert.match(confirm.message,/kc-01/);assert.doesNotMatch(confirm.message,/spare/);assert.equal(confirm.lock,free);
  assert.equal(seen.some(([,body])=>body),false);
  confirm.onConfirm();await start;interval();
  assert.ok(by("1:05"));assert.ok(by("12 мс · kc-01 · commands · applied"));
  by("Открыть DataSet").onclick();assert.deepEqual(opened,[["dev",item.id]]);
  await by("Завершить ручную запись").onclick();assert.equal(by("Открыть DataSet").hidden,true);
  current={...item,status:"completed",archive:true,artifact_schema_version:"1.1.0",replay_scenario_id:"saved"};
  await refresh();
  assert.equal(by("Скачать ZIP").href,"/panel/"+project+path+"/archive");
  assert.match(by("Открыть сценарий").href,/saved/);assert.match(by("Анализ").href,/analysis/);
  assert.match(by("Метрики").href,/metrics/);
  scope.abort();bar.dispose();assert.equal(disposed,true);assert.equal(interval,undefined);
  assert.equal(host.children.length,0);assert.equal(states.at(-1)[1].status,"completed");
});

test("the public project shell preserves native worker controls and shows both guarded scenario modes",async()=>{
  const vm=require("node:vm"),fs=require("node:fs"),path=require("node:path");
  const id="00000000-0000-4000-8000-000000000033";
  for(const kind of ["generic","hsr"]) {
    const location=new URL("http://127.0.0.1:3181/static/web-ui/server/1/project/"+id+"?lab=tests");
    const doc={createElement:n=>new Element(n),body:new Element("body"),querySelector:()=>null};
    const win=Object.assign(new EventTarget(),{setInterval(){}});
    const calls=[];
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,"../assets/panel/application.js"),"utf8"),
      {window:win,document:doc,location,URL,AbortSignal,queueMicrotask,MutationObserver:class {disconnect(){}observe(){}},
        localStorage:{getItem:k=>k==="serverIds"?"server-1":JSON.stringify({protocol:"http:",host:"127.0.0.1",port:3181})},
        fetch:async url=>{calls.push(url);return {ok:true,json:async()=>({projects:[{project_id:id,name:"Test",mode:kind,scenario_runtime:false}]})};}});
    await tick();
    const find=label=>doc.body.all().find(n=>n.textContent===label);
    assert.ok(find("Редактор сценариев"));assert.ok(find("Подготовка и запуск"));
    assert.ok(find("Событийный сценарий"));assert.ok(find("Запустить сценарий").disabled);
    find("Стационарное окно / серия уровней").onclick();
    assert.ok(find("Запустить окно").disabled);
    assert.ok(doc.body.all().some(n=>n.textContent?.includes("только профили star и cascade")));
    if(kind==="hsr")assert.ok(find("Испытания HSR"));
    assert.deepEqual(calls,["/goose-lab/panel/projects"]);
  }
});

test("DataSet uses the active manual run and rejects old or foreign recording context",()=>{
  const data={run:"device-instance-a",revision:6,values:[true]};
  assert.equal(manualDatasetPayload(project,"commands",data,null,null).run,"device-instance-a");
  assert.deepEqual(manualDatasetPayload(project,"commands",data,item.id,item,item.id),
    {stream:"commands",run:item.id,revision:6,values:[true]});
  for(const [read,now,expect] of [[item.id,{...item,project:"other"},item.id],[item.id,{...item,status:"recording"},item.id],
    [item.id,null,item.id],[null,item,item.id],[item.id,{...item,id:"later"},item.id]]) {
    assert.throws(()=>manualDatasetPayload(project,"commands",data,read,now,expect),/Состояние записи/);
  }
  assert.throws(()=>manualDatasetPayload(project,"commands",{...data,run:""},item.id,item,item.id),/Сначала прочитайте/);
});
