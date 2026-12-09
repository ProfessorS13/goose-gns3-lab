"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const ui = require("../assets/panel/components.js");

class Element extends EventTarget {
  constructor(tag) {
    super();
    Object.assign(this,{tag,children:[],dataset:{},attrs:{},textContent:""});
  }
  append(...children) { this.children.push(...children); }
  setAttribute(name,value) { this.attrs[name]=value; }
  remove() { this.removed=true; }
  showModal() { this.open=true; }
  close(value="") { this.returnValue=value;this.open=false;this.dispatchEvent(new Event("close")); }
}
function dom(t) {
  const d=Object.assign(new EventTarget(),{visibilityState:"visible",body:new Element("body"),createElement:tag=>new Element(tag)});
  const was=global.document;
  global.document=d;
  t.after(()=>{if(was===undefined)delete global.document;else global.document=was;});
  return d;
}
test("engineering readings distinguish intent, observed zero, drift and missing evidence", t=>{
  dom(t);
  for (const [state,value,expected,text] of [["intent",100,null,"100"],["fact",0,null,"✓ 0"],["drift",10,100,"100 → 10"],["missing",null,null,"— нет снимка"]]) {
    const row=ui.KeyValueRow({name:"Скорость",state,value,expected,source:"tc",reason:"нет снимка"});
    assert.equal(row.dataset.state,state); assert.equal(row.children[1].textContent,text);
    assert.equal(row.children[1].title,"tc");
  }
  assert.equal(ui.StatusBadge({ok:7,total:7}).textContent,"7/7 OK");
  assert.equal(ui.StatusBadge({ok:2,total:7}).textContent,"5/7 drift");
  assert.equal(ui.StatusBadge({ok:0,total:0}).textContent,"—");
});
test("four independent phases and per-pair delivery thresholds preserve zeros",t=>{
  dom(t);
  const phases=ui.PhaseTimeline({settle_s:2,measure_s:30,rx_tail_s:1,cooldown_s:0}).children;
  assert.deepEqual(phases.map(p=>p.dataset.phase),["settle_s","measure_s","rx_tail_s","cooldown_s"]);
  assert.deepEqual(phases.map(p=>p.children[1].textContent),["2 с","30 с","1 с","0 с"]);
  const matrix=ui.PairMatrix([{publisher:"kc",subscriber:"uso",stream:"cmd",tx:3,delivered_by_ms:{3:0,10:1,20:2,100:3}}]);
  assert.deepEqual(matrix.children[1].children[0].children.map(n=>n.textContent),["kc → uso","cmd","0/3","1/3","2/3","3/3"]);
});
test("confirmation reads the owner and disables action while exclusive or unobservable",t=>{
  dom(t);let applied=0;
  for (const lock of [{blocked:true,status_known:true,owner:"run-42"},{blocked:false,status_known:false},{blocked:false,status_known:true}]) {
    const d=ui.ConfirmDialog({title:"Изменить",message:"Применить профиль",lock,onConfirm:()=>applied++});
    const ok=d.children.at(-1).children.at(-1);
    assert.equal(ok.disabled,lock.blocked || !lock.status_known);
    if(lock.owner) assert.match(d.children[2].children[1].textContent,/run-42/);
    ok.onclick();
  }
  assert.equal(applied,1);
});
test("conditional polling sleeps while hidden, aborts stale views, uses 30/2 s and retains last successful read",async t=>{
  const d=dom(t),ctl=new AbortController(),received=[],signals=[],waits=new Map();
  let active=false, allowed=true, next=0, finish;
  t.mock.method(global,"setTimeout",(cb,ms)=>{waits.set(++next,{cb,ms});return next;});
  t.mock.method(global,"clearTimeout",id=>waits.delete(id));
  d.visibilityState="hidden";
  const run=()=>new Promise(r=>setImmediate(r));
  const stop=ui.visiblePoll({signal:ctl.signal,allowed:()=>allowed,active:()=>active,read:s=>{signals.push(s);return new Promise(r=>{finish=r;});},update:v=>received.push(v)});
  t.after(stop);
  assert.equal(signals.length,0);
  d.visibilityState="visible";d.dispatchEvent(new Event("visibilitychange"));
  finish("снимок");await run();assert.equal([...waits.values()].at(-1).ms,30000);
  const fired=[...waits.values()].at(-1);waits.clear();active=true;fired.cb();
  finish("активно");await run();assert.equal([...waits.values()].at(-1).ms,2000);
  d.visibilityState="hidden";d.dispatchEvent(new Event("visibilitychange"));assert.equal(waits.size,0);
  allowed=false;d.visibilityState="visible";d.dispatchEvent(new Event("visibilitychange"));assert.equal(signals.length,2);
  allowed=true;d.dispatchEvent(new Event("visibilitychange"));ctl.abort();
  assert.equal(signals.at(-1).aborted,true);finish("старое");await run();
  assert.deepEqual(received,["снимок","активно"]);assert.equal(waits.size,0);
});
test("stand loads inventory and summary concurrently, renders cached evidence before full readback",async()=>{
  const order=[],fst={},full={ports:[{port:"p"}]},cached={ports:[]};
  const result=ui.standSnapshot(path=>{order.push(path);return new Promise(resolve=>{fst[path]=resolve;});},
    summary=>{order.push("paint");assert.equal(summary.readback,cached);});
  assert.deepEqual(order,["/stand","/project-qos?mode=summary"]);
  fst["/stand"]({project:"p"});fst["/project-qos?mode=summary"]({intent:{},readback:cached});
  await new Promise(resolve=>setImmediate(resolve));assert.deepEqual(order.slice(2),["paint","/project-qos?mode=full"]);
  fst["/project-qos?mode=full"](full);assert.equal((await result).matrix,full);
});
test("utilization uses only the selected egress sample and its own configured capacity",()=>{
  assert.deepEqual(ui.utilizationSeries({status:"available",tx_bps:96000000,tx_l2_bps:90000000,limit_bps:100000000}),[96,90]);
  assert.deepEqual(ui.utilizationSeries({status:"available",tx_bps:0,tx_l2_bps:0,limit_bps:10000000}),[0,0]);
  assert.deepEqual(ui.utilizationSeries({status:"discontinuous",tx_bps:1,tx_l2_bps:1,limit_bps:2}),[null,null]);
});
