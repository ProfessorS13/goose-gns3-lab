"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const ui = require("../assets/panel/stand-objects.js");
const copy = structuredClone;
const device = () => ({
  device:{device_id:"station-A",interface:"eth0"},
  publications:[{publisher:"station-A",stream_id:"command-trip",goose:{appid:11,destination_mac:"01:0c:cd:01:00:0a",gocb_ref:"ST/LLN0$GO$g1",dataset_ref:"ST/LLN0$Data1",go_id:"command-trip",conf_rev:1,vlan:{enabled:true,vid:0,pcp:4},
    timing:{profile_kind:"nps",retransmission_intervals_ms:[1,3],steady_interval_ms:100,tal_ms:201}},dataset:[{name:"command",type:"BOOLEAN",initial:false}]}],
  subscriptions:[],
});
function deviceContext() {
  const config=device();
  const node={node_id:"publisher-id",name:"station-A",kind:"device",config};
  const receiver={node_id:"subscriber-id",name:"remote-B",kind:"device",config:{publications:[],subscriptions:[copy(config.publications[0])]}};
  const ctx={node,nodes:[node,receiver],detail:{initial:config,draft:{revision:3,config:copy(config)}},section:"device"};
  ctx.base=ui.initial(ctx);ctx.value=copy(ctx.base);
  return ctx;
}
function bridgeContext() {
  const node={node_id:"ovs-left",name:"Left",kind:"ovs",bridge:"br-L"};
  const peer={node_id:"switch-right",name:"Right",kind:"ovs",bridge:"br-R"};
  const port={mode:"access",tag:5,trunks:[],priority_tags:"always",rate:0,burst:0};
  const ctx={node,nodes:[node,peer],section:"vlan",
    detail:{initial:{ports:{interA:port},mirror:null},port_inventory:[{name:"interA",peers:[{name:"Right"}]}],ovs_revision:"bridge-version"},
    matrix:{ports:[{port:"interA",peer:"Right",bridge:"br-L"}]}};
  ctx.base=ui.initial(ctx);ctx.value=copy(ctx.base);
  return ctx;
}

// Keep a valid reviewed plan to exercise Apply after the draft becomes invalid.
async function checkDeviceBoundary(edit, error) {
  const ctx=deviceContext();
  const plan={config:copy(ctx.value.config),revision:ctx.detail.draft.revision};
  edit(ctx.value.config);
  if (!error) {
    assert.deepEqual(ui.validate(ctx),[]);
    return;
  }
  assert.match(ui.validate(ctx).join("\n"),error);
  let requests=0;
  ctx.request=async()=>{requests++; throw Error("Unexpected request");};
  await assert.rejects(ui.prepare(ctx),error);
  await assert.rejects(ui.apply(ctx,plan),error);
  assert.equal(requests,0);
}
for(const [name,t0,schedule,tal,error] of [
  ["TAL equal to T0",100,[20,50],100,/строго больше T0.*101 мс/],
  ["TAL equal to the longest retransmission",40,[10,100,30],100,/строго больше T0.*101 мс/],
  ["TAL above T0 and every retransmission",40,[10,100,30],101,null],
]){
  test(name,()=>checkDeviceBoundary(cfg=>{
    cfg.publications[0].goose.timing={profile_kind:"debug",steady_interval_ms:t0,retransmission_intervals_ms:schedule,tal_ms:tal};
  },error));
}
for(const count of [0,1,128,129]){
  test("DataSet signal count "+count,()=>checkDeviceBoundary(cfg=>{
    cfg.publications[0].dataset=Array.from({length:count},(_,i)=>({name:"signal_"+i,type:"BOOLEAN",initial:false}));
  },count===0||count>128?/Допустимо от 1 до 128/:null));
}
for(const [pubs,subs,error] of [[64,64,null],[65,64,/Публикаций: 65/],[64,65,/Подписок: 65/]]){
  test("device with "+pubs+" publications and "+subs+" subscriptions",()=>checkDeviceBoundary(cfg=>{
    const example=cfg.publications[0];
    function streams(start,count,publisher){
      return Array.from({length:count},(_,i)=>{
        const s=copy(example), serial=start+i;
        s.publisher=publisher;s.stream_id="stream-"+serial;s.goose.gocb_ref="ST/LLN0$GO$g"+serial;s.goose.appid=serial;
        return s;
      });
    }
    cfg.publications=streams(0,pubs,cfg.device.device_id);
    cfg.subscriptions=streams(pubs,subs,"other-publisher");
  },error));
}
test("publisher inspection uses live telemetry separately from project QoS",()=>{
  const ctx=deviceContext();
  const info=Object.fromEntries(ui.devSummary(ctx.node.config,{available:true,publications:[{status:"active"}],subscriptions:[]}));
  assert.equal(info["Активные публикации"],"1 из 1");
  assert.equal(info["Роль"],"Издатель");
  assert.equal(info["TAL-надзор"],"Нет подписок");
  assert.equal(info["Маркировка"],"VID 0 / PCP 4");
  const sub = Object.fromEntries(ui.devSummary(ctx.nodes[1].config,{available:true,subscriptions:[{status:"expired"}]}));
  assert.equal(sub["TAL-надзор"],"Истёк TAL");
});
test("publisher and subscriber role, external subscriptions, TAL and restart warnings are independent",()=>{
  const ctx=deviceContext(), pub=ctx.value.config.publications[0], remote=copy(pub);
  assert.equal(ui.deviceRole({publications:[],subscriptions:[]}),"Не настроено");
  Object.assign(remote,{publisher:"remote-ext",stream_id:"remote-stream"});
  Object.assign(remote.goose,{appid:15,gocb_ref:"EXT/LLN0$GO$g2"});
  ctx.value.config.subscriptions.push(remote);
  assert.equal(ui.deviceRole(ctx.value.config),"Издатель + подписчик");
  assert.equal(ui.deviceRole({subscriptions:[remote]}),"Подписчик");
  assert.deepEqual(ui.validate(ctx),[]);
  assert.equal(ui.warnings(ctx).length,1);
  assert.match(ui.warnings(ctx)[0],/перезапустит приёмник/);
  assert.match(ui.warnings(ctx)[0],/прервутся все его публикации.*remote-B/);
  assert.equal(ui.subscriberInfo(ctx,pub),"Подписчики: 1");
  ctx.peerTelemetry={"subscriber-id":{available:true,subscriptions:[{stream:"command-trip",status:"active"}]}};
  assert.match(ui.subscriberInfo(ctx,pub),/1 из 1/);
  pub.goose.timing.steady_interval_ms++;
  assert.equal(ui.warnings(ctx).length,2);
  assert.match(ui.warnings(ctx)[0],/remote-B/);
});
test("adding a GoCB warns listeners of unchanged publications without authorizing runtime rewrites on those peers",async()=>{
  const ctx=deviceContext(), before=ctx.value.config.publications[0], added=copy(before);
  added.stream_id="new-stream";added.goose.appid=14;added.goose.gocb_ref="A/LLN0$GO$new";
  ctx.value.config.publications.push(added);
  const warnings=ui.warnings(ctx);
  assert.equal(warnings.length,1);assert.match(warnings[0],/прервутся все его публикации.*remote-B/);
  let applied=false;
  ctx.request=async(_path,body)=>{
    if(!body)return ctx.detail;
    if(body.validate_only)return {errors:[]};
    if(body.config)return {revision:4,errors:[]};
    if(body.preview_config)return {devices:[{name:"station-A"},{name:"remote-B"}],token:"additional-rewrite"};
    applied=true;
  };
  await assert.rejects(ui.apply(ctx,await ui.prepare(ctx)),/подписчиков/);
  assert.equal(applied,false);
});
test("new GoCB inherits project timing and VLAN, allocating MAC and APPID around registry and local changes",()=>{
  const ctx=deviceContext(), cfg=ctx.value.config, p=cfg.publications[0];
  const catalog={streams:[copy(p)],project_profile:{
    template:copy(p),address_pool:{appid_first:11,appid_last:13,mac_prefix:"01:0c:cd:01:00:",mac_first:10,mac_last:12,step:1},
    occupied:{appids:[12],macs:["01:0C:CD:01:00:0B"],stream_ids:[],gocb_refs:[]},
  }};
  catalog.project_profile.template.goose.timing.tal_ms=2987;
  const s=ui.newStream(catalog,cfg);cfg.publications.push(s);
  assert.equal(s.goose.conf_rev,1);assert.equal(s.goose.appid,13);assert.equal(s.goose.destination_mac,"01:0c:cd:01:00:0c");
  assert.equal(s.goose.timing.tal_ms,2987);assert.deepEqual(s.goose.vlan,p.goose.vlan);
  assert.notEqual(s.goose.timing,catalog.project_profile.template.goose.timing);
  assert.deepEqual(ui.validate(ctx),[]);
  const next=ui.newStream(catalog,cfg);
  assert.equal(next.goose.appid,0);assert.equal(next.goose.destination_mac,"01:0c:cd:01:00:00");assert.notEqual(s.stream_id,next.stream_id);
  assert.throws(()=>ui.newStream({streams:[],project_profile:null},cfg),/профиль/);
});
test("measurement expands to three flat, typed entries atomically and round-trip restores the config",()=>{
  const ctx=deviceContext(), cfg=ctx.value.config, original=JSON.stringify(cfg);
  const tmp=copy(cfg.publications[0]);cfg.publications.push(tmp);
  tmp.dataset.push(...ui.measurement(tmp.dataset,"line_current"));
  assert.deepEqual(tmp.dataset.slice(-3),[
    {name:"line_current.val",type:"FLOAT32",initial:0},{name:"line_current.q",type:"QUALITY",initial:0},
    {name:"line_current.t",type:"UTC_TIME",initial:"0000000000000000"}]);
  assert.throws(()=>ui.measurement(tmp.dataset,"line_current"),/уже используется/);
  assert.equal(tmp.dataset.length,4);
  assert.throws(()=>ui.measurement(Array(126).fill(tmp.dataset[0]),"a"),/128/);
  cfg.publications.pop();assert.equal(JSON.stringify(cfg),original);
  assert.deepEqual(ui.rows(ctx),[]);
});
test("device preview/apply uses runtime revision, affected subscribers and approved backend token",async()=>{
  const ctx=deviceContext(),calls=[];
  ctx.value.config.publications[0].goose.timing.steady_interval_ms=110;
  assert.equal(ui.rows(ctx).length,1);
  assert.match(ui.warnings(ctx)[0],/TAL.*remote-B/);
  ctx.request=async(path,body)=>{
    calls.push({path,body});
    if(body?.validate_only)return {errors:[]};
    if(!body)return ctx.detail;
    if(body?.config)return {revision:4,errors:[]};
    if(body.preview_config)return {devices:[{name:"station-A"},{name:"remote-B"}],token:"verified"};
    return {updated_subscribers:1};
  };
  const plan=await ui.prepare(ctx);
  assert.equal(await ui.apply(ctx,plan).then(r=>r.updated_subscribers),1);
  assert.deepEqual(calls.map(c=>c.path),["/node/publisher-id","/node/publisher-id","/node/publisher-id",
    "/node/publisher-id/topology","/node/publisher-id/topology"]);
  assert.deepEqual(calls.at(-1).body,{apply_config:4,preview_token:"verified"});
  assert.deepEqual(calls[2].body.config,ctx.value.config);
  assert.equal(calls[2].body.revision,3);
});
test("device apply refuses to restart an unexpected additional subscriber",async()=>{
  const ctx=deviceContext();
  ctx.value.config.publications[0].goose.appid=42;
  let applied=false;
  ctx.request=async(_path,body)=>{
    if(!body)return ctx.detail;
    if(body.validate_only)return {errors:[]};
    if(body.config)return {revision:5,errors:[]};
    if(body.preview_config)return {devices:[{name:"extra-receiver"}],token:"new"};
    applied=true;
  };
  await assert.rejects(ui.apply(ctx,await ui.prepare(ctx)),/подписчиков/);
  assert.equal(applied,false);
});
test("device rejects out-of-range VID, PCP and APPID, reports duplicates for distinct multicast flows",()=>{
  const ctx=deviceContext();
  const g=ctx.value.config.publications[0].goose;
  g.vlan.vid=4095; g.vlan.pcp=8;g.appid=65536;
  assert.match(ui.validate(ctx).join(" "),/0x0000.*0xFFFF.*VID 0–4094, PCP 0–7/);
  g.vlan.vid=4094;g.vlan.pcp=7;g.appid=65535;
  assert.deepEqual(ui.validate(ctx),[]);
  ctx.value.config.publications.push({...copy(ctx.value.config.publications[0]),stream_id:"another-id"});
  assert.ok(ui.warnings(ctx).some(s=>s.includes("APPID 0xFFFF")));
});
test("arbitrary veth names resolve to switches; bridge writes preserve the existing one-transaction API",async()=>{
  const ctx=bridgeContext();
  ctx.value.config.ports.interA.tag=9;
  ctx.value.config.ports.interA.priority_tags="never";
  assert.deepEqual(ui.rows(ctx).map(row=>row.before).sort(),["5","always"]);
  assert.ok(ui.warnings(ctx).some(s=>s.includes("весь межкоммутаторный канал")));
  assert.ok(ui.warnings(ctx).some(s=>s.includes("предстартовой проверки")));
  const calls=[];
  ctx.request=async(path,body)=>{calls.push({path,body});return {initial:copy(ctx.base.config),desired:body.config};};
  const plan=await ui.prepare(ctx);
  await ui.apply(ctx,plan);
  assert.equal(calls.length,2);
  assert.deepEqual(calls[0],{path:"/node/ovs-left/ovs",body:{revision:"bridge-version",preview:true,config:ctx.value.config}});
  assert.deepEqual(calls[1],{path:"/node/ovs-left/ovs",body:{revision:"bridge-version",config:ctx.value.config}});
  ctx.nodes[1].kind="device";
  assert.ok(!ui.warnings(ctx).some(s=>s.includes("межкоммутаторный")));
});
test("topology previews are write-free and cannot be mixed with OVSDB settings",async()=>{
  const ctx=bridgeContext(),calls=[];
  ctx.request=async(...args)=>{calls.push(args);return {};};
  ctx.value.operation={kind:"add",name:"tap-custom"};
  const preview=await ui.prepare(ctx);
  assert.equal(calls.length,0);
  await ui.apply(ctx,preview);
  assert.deepEqual(calls, [["/node/ovs-left/ovs-port",{name:"tap-custom"}]]);
  ctx.value.config.ports.interA.tag=10;
  await assert.rejects(ui.prepare(ctx),/по отдельности/);
});
test("bridge port removal uses the reviewed interface and refuses busy, referenced or permanent ports",async()=>{
  const ctx=bridgeContext(),calls=[];
  ctx.request=async(...args)=>{calls.push(args);};
  ctx.detail.port_inventory.push({name:"tap-extra",in_cloud:true,peers:[],removable:true});
  ctx.detail.port_inventory[0].in_cloud=true;
  ctx.value.operation={kind:"remove",name:"tap-extra"};
  const plan=await ui.prepare(ctx);
  ctx.detail.port_inventory[1].peers.push({name:"Device"});
  await assert.rejects(ui.apply(ctx,plan),/отсоедините/);
  ctx.detail.port_inventory[1].peers=[];
  ctx.matrix.ports.push({port:"tap-extra",config:{enabled:true}});
  await assert.rejects(ui.prepare(ctx),/QoS/);
  ctx.matrix.ports.pop();
  ctx.base.config.mirror={output:"tap-extra",ingress:["interA"],egress:[]};
  ctx.value.config.mirror=copy(ctx.base.config.mirror);
  await assert.rejects(ui.prepare(ctx),/зеркала/);
  ctx.base.config.mirror=ctx.value.config.mirror=null;
  ctx.detail.port_inventory[0].in_cloud=false;
  await assert.rejects(ui.prepare(ctx),/хотя бы один/);
  ctx.detail.port_inventory[0].in_cloud=true;
  ctx.lock={blocked:true};
  await assert.rejects(ui.apply(ctx,plan),/блокировка/);
  ctx.lock={blocked:false,status_known:true};
  assert.equal(calls.length,0);
  await ui.apply(ctx,plan);
  assert.deepEqual(calls,[["/node/ovs-left/ovs-port-remove",{name:"tap-extra"}]]);
  ctx.value.operation={kind:"remove",name:"interA"};
  assert.match(ui.validate(ctx).join(" "),/дополнительный TAP/);
  ctx.value.operation={kind:"rename",name:"tap-extra"};
  assert.match(ui.validate(ctx).join(" "),/создание и удаление/);
});
test("dock rate comes from measured TX counters, tolerates repeated paint, pauses and resets",()=>{
  const reading=(at,n)=>ui.portRate("n","new-egress",{sampled_at:at,ports:{"new-egress":{tx_bytes:n}}});
  assert.equal(reading(10,30),null);
  assert.equal(reading(11,125030),1);
  assert.equal(reading(11,125030),1);
  assert.equal(reading(12,5),null);
  assert.equal(ui.portRate("n","new-egress",{paused:true}),null);
  assert.equal(reading(14,1000),null);
});
test("background has no write entry point",async()=>{
  const ctx={node:{kind:"background",node_id:"source"},section:"background",base:{config:{}},value:{config:{}}};
  assert.equal(ui.readOnly(ctx),true);
  await assert.rejects(ui.apply(ctx,{}),/Только чтение/);
  await assert.rejects(ui.prepare(ctx),/Только чтение/);
});
