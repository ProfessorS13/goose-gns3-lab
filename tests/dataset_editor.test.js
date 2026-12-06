"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const ui=require("../assets/panel/stand-objects.js");
const example=require("../generated/multipub/kc-01.json");

const opts={type:"BOOLEAN",count:1,prefix:"new_",initial:false};
const fields=n=>Array.from({length:n},(_,i)=>({name:"old_"+i,type:"BOOLEAN",initial:false}));
for(const [type,initial] of [["BOOLEAN",true],["FLOAT32",-1.25],["INT32",-2147483648],["QUALITY",8191],["UTC_TIME","a1b2000000000000"]]){
  test("bulk generation keeps "+type+" initial values",()=>{
    const batch=ui.generateFields([],{...opts,type,initial,count:2});
    assert.deepEqual(batch,[1,2].map(n=>({name:"new_"+n,type,initial})));
  });
}
test("measurement allocation skips a whole unit when any suffix is occupied",()=>{
  const prior=[{name:"new_1.q",type:"QUALITY",initial:0}];
  const batch=ui.generateFields(prior,{...opts,type:"MEASUREMENT",count:2,initial:3.75});
  assert.deepEqual(batch,[2,3].flatMap(n=>[
    {name:"new_"+n+".val",type:"FLOAT32",initial:3.75},
    {name:"new_"+n+".q",type:"QUALITY",initial:0},
    {name:"new_"+n+".t",type:"UTC_TIME",initial:"0000000000000000"},
  ]));
});
test("repeated generation fills unused numbers and never changes earlier fields",()=>{
  const prior=[{name:"new_2",type:"INT32",initial:1}];
  const first=ui.generateFields(prior,{...opts,count:2});
  const second=ui.generateFields([...prior,...first],{...opts,count:2});
  assert.deepEqual([...first,...second].map(f=>f.name),["new_1","new_3","new_4","new_5"]);
  assert.equal(prior.length,1);
});
for(const [start,count,measurement,total] of [[127,1,false,128],[128,1,false,129],[125,1,true,128],[126,1,true,129],[127,2,true,133]]){
  test("limit "+start+" + "+count+(measurement?" measurements":" signals")+" = "+total,()=>{
    const current=fields(start);
    const generate=()=>ui.generateFields(current,{...opts,count,type:measurement?"MEASUREMENT":"BOOLEAN",initial:measurement?0:false});
    if(total<=128)assert.equal(current.length+generate().length,total);
    else assert.throws(generate,new RegExp("лимит 128.*"+total));
    assert.equal(current.length,start);
  });
}
test("invalid counts and excessive requests are stopped before signal allocation",()=>{
  const unread={length:1,get map(){throw Error("allocated before capacity check");}};
  for(const count of [0,null,0.5,-1,Infinity,Number.MAX_SAFE_INTEGER+1])
    assert.throws(()=>ui.generateFields(unread,{...opts,count}),/целым числом/);
  assert.throws(()=>ui.generateFields(unread,{...opts,count:Number.MAX_SAFE_INTEGER}),/лимит 128/);
});
test("generator enforces schema, signal identifiers, length and typed value bounds",()=>{
  for(const change of [{type:"UNKNOWN"},{type:"constructor"},{prefix:""},{prefix:"~bad"},{prefix:"a".repeat(64)},
    {type:"BOOLEAN",initial:"true"},{type:"FLOAT32",initial:1e40},{type:"INT32",initial:2147483648},
    {type:"QUALITY",initial:8192},{type:"UTC_TIME",initial:"0"},{type:"MEASUREMENT",initial:null}])
    assert.throws(()=>ui.generateFields([],{...opts,...change}));
});
test("prefix deletion is literal, case-sensitive, stable and local to the selected draft",()=>{
  const current=["ana.1","other","ana.2","ANA.3","analogue","signal_ana."].map(name=>({...fields(1)[0],name}));
  const kept=ui.removeByPrefix(current,"ana.");
  assert.deepEqual(kept,[current[1],current[3],current[4],current[5]]);
  for(const prefix of ["nothing",""])assert.deepEqual(ui.removeByPrefix(current,prefix),current);
  assert.equal(current.length,6);
});
test("deleting all matching fields triggers the existing Z3 gate before a request",async()=>{
  const cfg=structuredClone(example),stream=cfg.publications[0];
  stream.dataset=ui.removeByPrefix(ui.generateFields([],{...opts,count:3}),"new_");
  assert.deepEqual(stream.dataset,[]);
  await assert.rejects(ui.prepare({node:{kind:"device"},value:{config:cfg},
    request(){assert.fail("invalid draft reached the server");}}),/в DataSet 0 сигналов/);
});

// Only the native DOM primitives used by the object editor. Button clicks and event listeners
// below run the actual rendered handlers, including the draft update and read-only branches.
class Element {
  constructor(tag){
    this.tag=tag;this.children=[];this.dataset={};this.attributes={};this.listeners={};
    this.classList={add(){},remove(){}};
  }
  append(...children){for(const node of children){if(typeof node==="object")node.parentElement=this;this.children.push(node);}}
  replaceChildren(...children){this.children=[];this.append(...children);}
  add(node){this.append(node);}
  get options(){return this.children;}
  get lastChild(){return this.children.at(-1);}
  get valueAsNumber(){return this.value===""?NaN:Number(this.value);}
  setAttribute(name,value){this.attributes[name]=value;}
  addEventListener(name,fn){this.listeners[name]=fn;}
  input(value){this.value=value;this.listeners[this.tag==="select"?"change":"input"]();}
  insert(tag){const item=new Element(tag);this.append(item);return item;}
  createTHead(){return this.insert("thead");} createTBody(){return this.insert("tbody");}
  insertRow(){return this.insert("tr");} insertCell(){return this.insert("td");}
  focus(){}
  *descendants(){yield this;for(const c of this.children)if(c instanceof Element)yield* c.descendants();}
}
test("stable controls select, add and remove draft fields and keep project subscriptions read-only",t=>{
  global.document={createElement:tag=>new Element(tag)};
  global.Option=class extends Element {constructor(caption,value){super("option");this.textContent=caption;this.value=value;}};
  t.after(()=>{delete global.document;delete global.Option;});
  const host=new Element("div"),config=structuredClone(example),node={kind:"device",config,name:"КЦ",node_id:"kc"};
  const ctx={node,nodes:[node],value:{config},section:"publications",setValue(next){ctx.value=next;},
    catalog:{streams:config.subscriptions}};
  const find=(attr)=>[...host.descendants()].find(el=>Object.hasOwn(el.dataset,attr));
  ui.render(host,ctx);
  assert.equal(find("gooseAdd").textContent,"Добавить GoCB");
  assert.equal(typeof find("gooseSelect").onclick,"function");
  assert.equal(typeof find("gooseDelete").onclick,"function");
  assert.equal(find("gooseSignal").textContent,"Добавить сигнал");
  assert.equal(find("gooseMeasure").textContent,"Добавить измерение");
  assert.equal(find("gooseGenerator").children[0].textContent,"Сгенерировать поля");
  assert.equal(find("gooseDeleteMatches").disabled,true);
  const dataset=()=>ctx.value.config.publications[0].dataset;
  const original=structuredClone(dataset());
  find("gooseSignal").onclick();assert.equal(dataset().length,original.length+1);
  find("gooseMeasure").onclick();find("gooseBase").value="meter";find("gooseInsert").onclick();
  assert.deepEqual(dataset().slice(-3).map(f=>f.name),["meter.val","meter.q","meter.t"]);
  find("gooseType").input("MEASUREMENT");find("goosePrefix").input("batch_");find("gooseCount").input("2");
  assert.match(find("goosePreview").textContent,/batch_1.val.*batch_2.t/);
  find("gooseGenerate").onclick();assert.equal(dataset().length,original.length+10);
  find("gooseDeletePrefix").input("batch_");
  assert.match(find("gooseDeleteCount").textContent,/совпадений: 6 из /);
  find("gooseDeleteMatches").onclick();assert.equal(dataset().length,original.length+4);
  assert.equal(find("gooseDeleteMatches").disabled,true);
  assert.deepEqual(config.publications[0].dataset,original);
  ctx.section="subscriptions";ui.render(host,ctx);
  assert.equal(find("gooseSubscribe").textContent,"Подписаться на GoCB");
  find("gooseSubscribe").onclick();assert.equal(find("gooseSubscribe").attributes["aria-expanded"],"true");
  for(const attr of ["gooseSignal","gooseMeasure","gooseGenerator","gooseBulkDelete"])assert.equal(find(attr),undefined);
});
test("legacy add buttons retain their handlers after caption normalization",()=>{
  const source=fs.readFileSync(require.resolve("../assets/panel/panel.js"),"utf8");
  for(const [name,title] of Object.entries({addPublication:"Добавить GoCB",addSubscription:"Подписаться на GoCB",
    addField:"Добавить сигнал",openBatch:"Добавить GoCB пакетом",addGroup:"Добавить группу DataSet"})){
    assert.ok(source.includes('const '+name+' = element("button", "gp-secondary", "'+title+'")'),name);
    assert.match(source,new RegExp(name+"\\.onclick\\s*="));
  }
});
