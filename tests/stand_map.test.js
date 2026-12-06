"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const map=require("../assets/panel/stand-map.js");

function topology(cascade) {
  const command={publisher:"ctrl-A",stream_id:"signal"}, process={publisher:"ctrl-A",stream_id:"process"};
  const source={node_id:"source",name:"Control",kind:"device",config:{device:{device_id:"ctrl-A"},publications:[command,process]}};
  const sink={node_id:"sink",name:"Remote",kind:"device",config:{device:{device_id:"io-B"},subscriptions:[command,process]}};
  const west={node_id:"west",name:"West",kind:"ovs"};
  const east={node_id:"east",name:"East",kind:"ovs"};
  const nodes=[west,source,sink,...(cascade?[east]:[])];
  const ports={inA:{node_id:"west",peer_node_id:"source"},outB:{node_id:cascade?"east":"west",peer_node_id:"sink"}};
  const links=[];
  if(cascade) {
    Object.assign(ports,{vw:{node_id:"west",peer_node_id:"east"},ve:{node_id:"east",peer_node_id:"west"}});
    links.push({ends:[{tap:"vw",node_id:"west"},{tap:"ve",node_id:"east"}]});
  }
  return {nodes,ports,kernel_links:links};
}

for(const cascade of [false,true]) test((cascade?"Cascade":"Star")+" maps physical outputs and GOOSE observations independently",()=>{
  const stand=topology(cascade), edges=map.outputs(stand);
  assert.deepEqual(edges.map(e=>e.port),Object.keys(stand.ports));
  assert.deepEqual(edges.filter(e=>e.transit),cascade?[
    {port:"vw",from:"west",to:"east",transit:true},{port:"ve",from:"east",to:"west",transit:true}]:[]);
  assert.equal(edges.find(e=>e.port==="outB").from,cascade?"east":"west");
  assert.ok(edges.every(e=>!("link_id" in e)));
  const telemetry={sink:{available:true,subscriptions:[{stream:"signal",status:"active",age_ms:2,tal_ms:30},
    {stream:"process",status:"expired",age_ms:35,tal_ms:30}]}};
  const flows=map.flowModel(stand.nodes,telemetry);
  assert.deepEqual(flows.edges.map(({from,to,stream,state})=>[from,to,stream,state]),[
    ["source","sink","signal","active"],["source","sink","process","expired"]]);
  assert.match(flows.edges[1].label,/35 \/ 30 мс/);
  assert.equal(flows.info.size,0);
  const fallback=map.positions(stand.nodes);
  assert.equal(new Set([...fallback.values()].map(({x,y})=>x+","+y)).size,stand.nodes.length);
});

test("Coordinates preserve ordering and negative canvas offsets; a missing position remains visible",()=>{
  const nodes=[{node_id:"a",x:-900,y:-150},{node_id:"b",x:500,y:-150},{node_id:"c",x:500,y:120},{node_id:"d"}];
  const loc=map.positions(nodes);
  assert.ok(loc.get("a").x<loc.get("b").x);
  assert.equal(loc.get("a").y,loc.get("b").y);
  assert.equal(loc.get("b").x,loc.get("c").x);
  assert.ok(loc.get("c").y>loc.get("b").y);
  assert.ok([...loc.values()].every(p=>Number.isFinite(p.x) && Number.isFinite(p.y)));
});

test("A missing configured publication differs from unavailable telemetry; external sources create no fake devices",()=>{
  const {nodes}=topology(false), sink=nodes.find(n=>n.node_id==="sink");
  sink.config.subscriptions[1]={publisher:"ctrl-A",stream_id:"removed"};
  sink.config.subscriptions.push({publisher:"outside",stream_id:"external"});
  const model=map.flowModel(nodes,{sink:{available:false}});
  assert.deepEqual(model.edges.map(e=>e.state),["unknown","unconfigured"]);
  assert.match(model.info.get("sink")[0],/внешний издатель outside/);
  assert.match(model.info.get("source")[0],/process · подписки не настроены/);
  assert.equal(model.edges.length,2);
});
