const test = require("node:test");
const assert = require("node:assert/strict");
const {bindKernelLink, kernelReading} = require("../assets/panel/panel.js");

test("click or keyboard selection opens the two kernel outputs without a GNS3 link identifier", () => {
  const group = new EventTarget();
  const pair = {ends:[{tap:"west",node_id:"left"},{tap:"east",node_id:"right"}]};
  let linking = false;
  const opened = [];
  bindKernelLink(group, () => pair.ends, ends => opened.push(ends), () => linking);
  const dispatch = (type, props) => group.dispatchEvent(Object.assign(new Event(type,{cancelable:true}),props));
  assert.equal(dispatch("click",{button:0}),false);
  assert.equal(dispatch("keydown",{key:"Enter"}),false);
  assert.equal(dispatch("keydown",{key:"Escape"}),true);
  assert.equal(dispatch("click",{button:2}),true);
  linking = true;
  assert.equal(dispatch("click",{button:0}),true);
  assert.deepEqual(opened,[pair.ends,pair.ends]);
  assert.deepEqual(pair.ends,[{tap:"west",node_id:"left"},{tap:"east",node_id:"right"}]);
});

test("kernel directions use TX L1 windows, independent carriers and per-output queue drops", () => {
  const left = {tx_bytes:999, tx_l1:{"1s":{bps:7250}}, carrier:1, queues:{Q0:{drops:0},Q3:{drops:2}}};
  const right = {tx_bytes:400, tx_l1:{"1s":{bps:0}}, carrier:0, queues:{Q0:{drops:3}}};
  const snapshot = {ports:{west:left,east:right}};
  assert.deepEqual(kernelReading(snapshot,"west"),{bps:7250,carrier:1,queues:left.queues});
  assert.deepEqual(kernelReading(snapshot,"east"),{bps:0,carrier:0,queues:right.queues});
  assert.equal(kernelReading(snapshot,"unavailable").bps,undefined);
  assert.deepEqual(kernelReading({...snapshot,paused:true},"west"),{});
});
