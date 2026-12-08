/* Presentation names. Requests and topology membership always use the supplied system keys. */
(() => {
  "use strict";
  function bridge(stand, key) {
    return stand?.nodes?.find(n => n.kind === "ovs" && (n.bridge === key || (n.node_id ?? n.id) === key))?.name || key || "";
  }
  function port(stand, ifname, matrix) {
    const outputs = stand?.ports || {}, rows = matrix?.ports || [];
    const nodes = stand?.nodes || [];
    const edges = stand?.kernel_links || [];
    function identity(name) {
      const e = outputs[name], row = rows.find(r => r.port === name);
      const link = edges.find(l => l.ends?.some(end => end.tap === name));
      const end = link?.ends.find(end => end.tap === name);
      const other = link?.ends.find(end => end.tap !== name);
      const rawBridge = e?.bridge || end?.bridge || row?.bridge || "";
      const peerId = e?.peer_node_id ?? other?.node_id;
      const peer = (peerId!=null && nodes.find(n => (n.node_id ?? n.id) === peerId)?.name) || other?.name || row?.peer || "";
      const number = e?.port_number ?? (Array.isArray(row?.ordinal) ? row.ordinal[1] : row?.ordinal);
      const ordinal = Number.isInteger(number) && number >= 0 ? number : null;
      return {rawBridge, owner:bridge(stand,rawBridge) || end?.name || "", peer, transit:Boolean(link), ordinal,inInventory:Boolean(e || end)};
    }
    const {rawBridge,owner,peer,transit,ordinal:mapped,inInventory} = identity(ifname);
    const names = new Set([...Object.keys(outputs), ...rows.map(r => r.port), ...edges.flatMap(l => (l.ends || []).map(e => e.tap))]);
    const siblings = [...names].map(name=>({name,...identity(name)})).filter(s=>s.rawBridge===rawBridge);
    let ordinal = mapped;
    if (mapped===null && inInventory && rawBridge) {
      // Cloud numbering is authoritative. Allocate the remaining display numbers in
      // sorted ifname order, independent of JSON order or the selected output.
      const taken=new Set(siblings.filter(s=>s.ordinal!==null).map(s=>s.ordinal));
      const unnamed=siblings.filter(s=>s.inInventory && s.ordinal===null).map(s=>s.name).sort();
      let next=1;
      for (const name of unnamed) {
        while (taken.has(next)) next++;
        if (name===ifname) { ordinal=next; break; }
        next++;
      }
    }
    const duplicate = peer && siblings.some(s=>s.name!==ifname && s.peer===peer);
    const suffix = duplicate ? " (порт " + (ordinal ?? ifname) + ")" : "";
    const fallback = ordinal == null ? ifname : "порт " + ordinal;
    const label = peer ? [owner,peer].filter(Boolean).join(" → ") + (transit ? " (транзит)" : "") + suffix :
      [owner,fallback].filter(Boolean).join(" · ");
    const tree = peer ? (transit ? "Транзит → " : "→ ") + peer + suffix : label;
    const number = ordinal===null ? "" : mapped===null ? "выход №"+ordinal+" по инвентарю" : "порт "+ordinal;
    const system = [rawBridge,ifname,number].filter(Boolean).join(" · ");
    return {label,tree,system,ordinal,bridge:owner,peer,transit,ifname};
  }
  function message(stand, text, matrix) {
    const keys = new Map((stand?.nodes || []).filter(n=>n.kind==="ovs" && n.bridge).map(n=>[n.bridge,n.name]));
    for (const ifname of new Set([...Object.keys(stand?.ports || {}),...(matrix?.ports || []).map(r=>r.port)])) {
      if (ifname && text.includes(ifname)) keys.set(ifname,port(stand,ifname,matrix).label);
    }
    const found = [...keys.keys()].filter(k=>text.includes(k) && keys.get(k)!==k).sort((a,b)=>b.length-a.length);
    if (!found.length) return text;
    const escaped = found.map(k=>k.replace(/[.*+?^${}()|[\]\\]/g,"\\$&"));
    const identifierChar = /[\p{L}\p{N}_.-]/u;
    return text.replace(new RegExp(escaped.join("|"),"g"),(key,offset)=>{
      if (identifierChar.test(text[offset-1] || "") || identifierChar.test(text[offset+key.length] || "")) return key;
      const alias=keys.get(key);
      if (text.slice(0,offset).endsWith(alias+" (") && text[offset+key.length]===")") return key;
      return alias+" ("+key+")";
    });
  }
  const api = {bridge,port,message};
  globalThis.GooseTopology = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
