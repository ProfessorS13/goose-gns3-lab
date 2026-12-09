"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {webcrypto} = require("node:crypto");

const first = "e149d494-4955-4db4-b14c-fe9b770f479f", second = "8b85b141-9967-422d-be73-337f3a5ab01f";
const flush = () => new Promise(resolve => setImmediate(resolve));
class Element extends EventTarget {
  constructor(tag, document) {
    super();
    Object.assign(this,{tag,document,children:[],dataset:{},attrs:{},textContent:"",className:"",
      classList:{add(){},toggle(){}}});
  }
  append(...items) { for(const el of items){el.parent=this;this.children.push(el);} }
  before(el) { const i=this.parent.children.indexOf(this); this.parent.children.splice(i,0,el);el.parent=this.parent; }
  replaceChildren(...items) { this.children=[]; this.append(...items); }
  remove() { if(this.parent) this.parent.children=this.parent.children.filter(el=>el!==this); }
  setAttribute(name,value) { this.attrs[name]=value; }
  showModal() { this.open=true; }
  close(value="") { this.returnValue=value;this.open=false;this.dispatchEvent(new Event("close")); }
  focus(){}
  click() {
    if(this.disabled) return;
    if(this.tag==="a")this.document.downloads.push(this.href);
    return this.onclick?.({preventDefault(){}});
  }
  findAll(fn) {return this.children.flatMap(n=>[...(fn(n)?[n]:[]),...n.findAll(fn)]);}
  querySelector(sel) {
    return this.findAll(el=>sel==="[role=status]"?el.attrs.role==="status":
      sel.startsWith(".")?el.className.split(" ").includes(sel.slice(1)):el.tag===sel)[0];
  }
}
async function browser(onPost, lock={status_known:true,blocked:false}, current=null) {
  const document={createElement(tag){return new Element(tag,this);},querySelector(){return null;},downloads:[]};
  document.body=document.createElement("body");
  const location=new URL("http://127.0.0.1:3181/static/web-ui/"+(current ? "server/1/project/"+current : "bundled"));
  const replacements=[];
  location.replace=target=>{replacements.push(target);location.href=new URL(target,location).href;};
  const history={pushState(state,_,url){location.href=url.href;this.state=state;},replaceState(state,_,url){location.href=url.href;this.state=state;}};
  const window=Object.assign(new EventTarget(),{setInterval(){}});
  const rows=[
    {name:"Cascade",project_id:first,mode:"ovs",status:"opened",running_nodes:7,running_containers:5},
    {name:"Loop",project_id:second,mode:"hsr",status:"closed",running_nodes:0,running_containers:0}];
  const calls=[];
  const fetch=async (url,options)=>{
    const body=options.body && JSON.parse(options.body), method=options.method || "GET";
    calls.push({url,method,body});
    let data;
    if(method==="POST") data=await onPost(url,body);
    else if(url.endsWith("/lock")) data=lock;
    else { assert.ok(url.endsWith("/projects")); data={projects:rows}; }
    return {ok:true,json:async()=>data};
  };
  const sandbox=vm.createContext({window,document,location,history,URL,AbortSignal,CustomEvent,fetch,crypto:webcrypto,btoa,
    localStorage:{getItem:k=>k==="serverIds"?"server-1":JSON.stringify({protocol:"http:",host:"127.0.0.1",port:3181})},
    MutationObserver:class {observe(){} disconnect(){}},queueMicrotask});
  for(const name of ["components","application"]) vm.runInContext(readFileSync(path.join(__dirname,"../assets/panel",name+".js"),"utf8"),sandbox);
  window.gooseLabApplication.openCatalog();
  await flush();
  const all=fn=>document.body.findAll(fn), one=fn=>{const el=all(fn)[0];assert.ok(el);return el;};
  return {document,rows,calls,all,one,window,replacements};
}

test("catalog shows measured activity, filters the real table, and export only downloads",async()=>{
  const b=await browser(()=>assert.fail("Unexpected project change"));
  assert.equal(b.all(n=>n.tag==="th").length,6);
  assert.ok(b.one(n=>n.textContent==="Узлы 7 · Контейнеры 5"));
  const search=b.one(n=>n.type==="search");
  search.value="hsr"; search.oninput();
  assert.equal(b.all(n=>n.textContent==="Cascade").length,0);
  const more=b.one(n=>n.attrs["aria-label"]==="Действия для Loop");
  more.value="archive";more.onchange();
  more.value="json";more.onchange();
  assert.deepEqual(b.document.downloads.map(v=>v.split("?")[1]),["format=archive","format=json"]);
  const filter=b.one(n=>n.attrs["aria-label"]==="Статус проекта");
  filter.value="opened";filter.onchange();
  assert.ok(b.one(n=>n.textContent==="Нет проектов с такими параметрами."));
  await b.one(n=>n.tag==="button"&&n.textContent==="Обновить").click();
  assert.equal(b.calls.filter(c=>c.method==="GET"&&c.url.endsWith("/projects")).length,2);
});

test("delete requires the exact typed project name and a freshly checked free lock",async()=>{
  const b=await browser((url,body)=>{
    assert.ok(url.endsWith("/"+second+"/delete"));assert.deepEqual(body,{name:"Loop"});
    return {project_id:second,status:"deleted"};
  });
  const more=b.one(n=>n.attrs["aria-label"]==="Действия для Loop");
  more.value="delete";const done=more.onchange();
  await flush();
  const popup=b.one(n=>n.className==="gu-confirm");
  const typed=popup.querySelector("input"), confirm=popup.querySelector(".gu-primary");
  assert.ok(confirm.disabled);
  typed.value="loop";typed.oninput();confirm.click();
  assert.ok(confirm.disabled);assert.equal(b.calls.filter(c=>c.method==="POST").length,0);
  typed.value="Loop";typed.oninput();confirm.click();await done;
  assert.equal(b.calls.filter(c=>c.url.endsWith("/lock")).length,1);
  assert.equal(b.calls.filter(c=>c.method==="POST").length,1);
  assert.deepEqual(b.replacements,[]);
  const busy=await browser(()=>assert.fail("Busy lock"),{status_known:true,blocked:true,owner:"test-run"});
  busy.one(n=>n.tag==="button"&&n.textContent==="Открыть").click();
  await flush();
  assert.ok(busy.one(n=>n.className==="gu-primary").disabled);
  assert.ok(busy.one(n=>n.textContent.includes("test-run")));
});

test("closing or deleting the displayed project checks drafts before POST and only leaves a confirmed result",async()=>{
  for (const [action,dirty,readback] of [["close",true,"closed"],["close",false,"closed"],
                                        ["delete",false,"deleted"],["delete",false,"opened"]]) {
    const order=[];
    const b=await browser((url,body)=>{
      order.push("POST");
      assert.ok(url.endsWith("/"+first+"/"+action));
      assert.deepEqual(body,action==="delete"?{name:"Cascade"}:{});
      return {project_id:first,status:readback};
    },undefined,first);
    b.window.addEventListener("goose-project-leave",event=>{
      order.push("drafts");
      if(dirty)event.preventDefault();
    });
    const more=b.one(n=>n.attrs["aria-label"]==="Действия для Cascade");
    let done;
    if(action==="close") done=more.parent.querySelector("button").click();
    else {more.value="delete";done=more.onchange();}
    await flush();
    const popup=b.one(n=>n.className==="gu-confirm");
    if(action==="delete"){const typed=popup.querySelector("input");typed.value="Cascade";typed.oninput();}
    popup.querySelector(".gu-primary").click();
    await done;
    assert.deepEqual(order,dirty?["drafts"]:["drafts","POST"]);
    assert.deepEqual(b.replacements,!dirty&&readback!=="opened"?["/static/web-ui/bundled?labCatalog=1"]:[]);
  }
});

test("import sends each bounded chunk once, with contiguous offsets, and finishes closed",async()=>{
  const chunk=384*1024, bytes=Buffer.alloc(chunk+17,137);
  const sent=[];
  const b=await browser((url,item)=>{
    assert.ok(url.endsWith("/projects/import"));sent.push(item);
    const next=item.offset+Buffer.from(item.data,"base64").length;
    return {offset:next,complete:next===item.total,project:next===item.total?{project_id:second,name:"Copy",status:"closed"}:undefined};
  });
  const picker=b.one(n=>n.type==="file");
  picker.files=[Object.assign(new Blob([bytes]),{name:"copy.gns3project"})];picker.onchange();
  await flush();b.one(n=>n.className==="gu-primary").click();
  for(let i=0;i<100 && !b.all(n=>n.textContent.includes("Импортирован закрытый проект")).length;i++) await new Promise(resolve=>setTimeout(resolve,2));
  assert.deepEqual(sent.map(row=>row.offset),[0,chunk]);
  assert.equal(sent[0].upload_id,sent[1].upload_id);
  assert.equal(sent[0].format,"archive");
  assert.deepEqual(Buffer.concat(sent.map(row=>Buffer.from(row.data,"base64"))),bytes);
  assert.ok(b.one(n=>n.textContent.includes("Импортирован закрытый проект")));
  assert.equal(b.calls.filter(r=>r.method==="POST"&&!r.url.endsWith("/import")).length,0);
});
