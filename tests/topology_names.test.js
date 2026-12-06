"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const {port,bridge,message}=require("../assets/panel/stand-topology.js");
const stand={
  nodes:[{node_id:"a",name:"North",kind:"ovs",bridge:"br-alpha"},
    {node_id:"b",name:"South",kind:"ovs",bridge:"br-beta"},{node_id:"c",name:"Station",kind:"device"}],
  ports:{
    beta:{bridge:"br-alpha",node_id:"a",peer_node_id:"c",port_number:0},
    alpha:{bridge:"br-alpha",node_id:"a",peer_node_id:"c"},
    loose:{bridge:"br-alpha",node_id:"a",peer_node_id:null,port_number:7},
    spare:{bridge:"br-alpha",node_id:"a",peer_node_id:null},
    upstream:{bridge:"br-alpha",node_id:"a",peer_node_id:"b"},
    downstream:{bridge:"br-beta",node_id:"b",peer_node_id:"a"},
  },
  kernel_links:[{ends:[{tap:"upstream",node_id:"a",bridge:"br-alpha"},{tap:"downstream",node_id:"b",bridge:"br-beta"}]}],
};
test("port names disambiguate parallel exits by actual Cloud ordinal including zero, retain raw keys",()=>{
  const raw=JSON.stringify(stand),matrix={ports:[{port:"alpha",ordinal:["a",3],bridge:"br-alpha",peer:"Station"}]};
  assert.equal(port(stand,"beta",matrix).label,"North → Station (порт 0)");
  assert.equal(port(stand,"alpha",matrix).tree,"→ Station (порт 3)");
  assert.equal(port(stand,"beta",matrix).system,"br-alpha · beta · порт 0");
  assert.equal(port(stand,"beta",matrix).ifname,"beta");
  assert.equal(port(stand,"loose").label,"North · порт 7");
  assert.equal(port(stand,"spare").label,"North · порт 2");
  assert.equal(port({nodes:stand.nodes},"missing",{ports:[{port:"missing",bridge:"br-beta"}]}).label,"South · missing");
  assert.equal(port({}, "unmapped").label,"unmapped");
  assert.equal(JSON.stringify(stand),raw);
});
test("parallel kernel exits get unique stable display ordinals across shuffled source order",()=>{
  const s=structuredClone(stand);
  s.ports.another={...s.ports.upstream};
  s.ports.otherEnd={...s.ports.downstream};
  s.kernel_links.push({ends:[{tap:"another",node_id:"a",bridge:"br-alpha"},{tap:"otherEnd",node_id:"b",bridge:"br-beta"}]});
  const x=port(s,"upstream"), y=port(s,"another");
  assert.notEqual(x.ordinal,y.ordinal);
  assert.match(x.label,/North → South \(транзит\) \(порт \d+\)/);
  assert.equal(x.label,port({...s,ports:Object.fromEntries(Object.entries(s.ports).reverse()),kernel_links:[...s.kernel_links].reverse()},"upstream").label);
});
test("preflight and warnings retain each exact kernel key once beside its alias",()=>{
  const msg="br-alpha: upstream / downstream; upstream-copy";
  const pretty=message(stand,msg);
  assert.equal(pretty,"North (br-alpha): North → South (транзит) (upstream) / South → North (транзит) (downstream); upstream-copy");
  assert.equal(message(stand,pretty),pretty);
  const metachar={...stand,ports:{"port.7":stand.ports.beta,"port+7":stand.ports.loose}};
  assert.equal(message(metachar,"portx7 port.7 / port+7"),"portx7 North → Station (port.7) / North · порт 7 (port+7)");
});
test("transit aliases follow actual kernel pair membership and the selected direction",()=>{
  assert.equal(bridge(stand,"br-alpha"),"North");
  assert.equal(port(stand,"upstream").tree,"Транзит → South");
  assert.equal(port(stand,"downstream").label,"South → North (транзит)");
  assert.equal(port({...stand,kernel_links:[]},"downstream").label,"South → North");
});
