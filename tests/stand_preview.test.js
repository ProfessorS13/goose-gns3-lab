"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const ui=require("../assets/panel/stand-objects.js");
const fixture=require("../generated/multipub/kc-01.json");

const signals=(prefix,n)=>Array.from({length:n},(_,i)=>({name:prefix+i,type:"BOOLEAN",initial:false}));
async function preview(before,after) {
  const config=structuredClone(fixture);
  before(config);
  const value={config:structuredClone(config)};
  after(value.config);
  const plan=await ui.prepare({node:{id:"kc",name:"КЦ",kind:"device"},detail:{draft:{revision:1}},
    base:{config},value,request:async(path,body)=>{
      assert.equal(path,"/node/kc");
      assert.equal(body.validate_only,true);
      assert.deepEqual(body.config,value.config);
      return {errors:[]};
    }});
  assert.deepEqual(plan.raw,value.config);
  assert.deepEqual(plan.config,value.config);
  return plan;
}

test("bulk preview matches signals by name, preserves unrelated edits and the complete reviewed document",async()=>{
  const plan=await preview(cfg=>{
    cfg.publications[0].dataset=[...signals("old_",50),...signals("keep_",3)];
  },cfg=>{
    const stream=cfg.publications[0];
    stream.dataset=stream.dataset.slice(50);
    stream.dataset[0].initial=true;
    stream.dataset.splice(1,0,...signals("new_",100));
    stream.goose.conf_rev++;
  });
  assert.equal(plan.datasetGroups.length,1);
  const [group]=plan.datasetGroups;
  assert.equal(group.scope,"Публикации · kc01.commands");
  assert.deepEqual([group.added,group.removed,group.rows.length],[100,50,150]);
  assert.equal(group.rows.filter(row=>row.dataset.operation==="added").length,100);
  assert.ok(group.rows.every(row=>!row.parameter.includes("keep_")));
  assert.deepEqual(plan.rows.map(r=>r.parameter.split(" · ").at(-1)).sort(),["confRev","Начальное значение"]);
});

test("small changes stay visible while larger publication and subscription edits fold independently",async()=>{
  const plan=await preview(()=>{},cfg=>{
    cfg.publications[0].dataset.push(...signals("batch_",10));
    cfg.subscriptions[0].dataset.push(...signals("batch_",9));
    cfg.subscriptions[1].dataset.push(...signals("extra_",2));
  });
  assert.deepEqual(plan.datasetGroups.map(g=>[g.scope,g.added,g.removed]),[
    ["Публикации · kc01.commands",10,0],["Подписки · uso01.measurements",9,0]]);
  assert.equal(plan.rows.length,2);
  assert.ok(plan.rows.every(row=>row.parameter.includes("extra_")));
});

test("whole GoCB addition and removal keep metadata outside the collapsed DataSet",async()=>{
  const plan=await preview(cfg=>{
    cfg.publications[0].dataset=signals("old_",64);
  },cfg=>{
    cfg.publications[0].stream_id="another.stream";
    cfg.publications[0].dataset=signals("new_",65);
  });
  assert.deepEqual(plan.datasetGroups.map(g=>[g.added,g.removed]),[[0,64],[65,0]]);
  assert.equal(plan.rows.length,2);
  assert.ok(plan.rows.every(row=>(row.before+row.after).includes("APPID") && !/old_0|new_0/.test(row.before+row.after)));
});

test("reordering retained signals remains visible alongside bulk changes",async()=>{
  const plan=await preview(()=>{},cfg=>{
    cfg.publications[0].dataset.reverse();
    cfg.publications[0].dataset.unshift(...signals("insert_",50));
  });
  assert.equal(plan.rows.length,1);
  assert.ok(plan.rows[0].parameter.endsWith("Порядок"));
  assert.ok(!plan.rows[0].after.includes("insert_"));
  assert.equal(plan.datasetGroups[0].added,50);
});
