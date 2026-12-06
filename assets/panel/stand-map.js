/* Render the project's configured topology and the last observed subscriber states. */
(() => {
  "use strict";
  const W=420, H=150;
  const note="Статус подписок отражает состояние на момент последнего опроса, не непрерывный надзор в реальном времени";
  const titles={ok:"OK",exception:"Исключение",drift:"Drift",active:"Активна",expired:"Таймаут TAL",
    unconfigured:"Не настроена",waiting:"Ожидание кадра",unknown:"Нет данных"};
  const id=n=>n.node_id;
  function positions(nodes) {
    const placed=nodes.filter(n=>Number.isFinite(n.x) && Number.isFinite(n.y));
    const points=new Map();
    if (!nodes.length) return points;
    const xs=placed.map(n=>n.x), ys=placed.map(n=>n.y);
    const x0=Math.min(...xs), x1=Math.max(...xs), y0=Math.min(...ys), y1=Math.max(...ys);
    if (placed.length && (nodes.length===1 || x1>x0 || y1>y0)) {
      for (const n of placed) points.set(id(n),{
        x:x0===x1?W/2:44+(n.x-x0)/(x1-x0)*(W-88),
        y:y0===y1?H/2:19+(n.y-y0)/(y1-y0)*(H-61)
      });
    }
    const remaining=nodes.filter(n=>!points.has(id(n)));
    const bridges=remaining.filter(n=>n.kind==="ovs"), others=remaining.filter(n=>n.kind!=="ovs");
    bridges.forEach((n,i)=>points.set(id(n),{x:(i+1)*W/(bridges.length+1),y:64}));
    others.forEach((n,i)=>{
      const top=i%2===0, count=top?Math.ceil(others.length/2):Math.floor(others.length/2);
      points.set(id(n),{x:(Math.floor(i/2)+1)*W/(count+1),y:top?17:111});
    });
    return points;
  }
  function outputs(stand) {
    const directions=new Map();
    for (const link of stand.kernel_links || []) {
      if (link.ends?.length!==2) continue;
      const [a,b]=link.ends;
      directions.set(a.tap,b.node_id);directions.set(b.tap,a.node_id);
    }
    return Object.entries(stand.ports || {}).map(([port,row])=>({port,from:row.node_id,
      to:directions.get(port) || row.peer_node_id,transit:directions.has(port)}));
  }
  function flowModel(nodes,telemetry) {
    const devices=nodes.filter(n=>n.kind==="device");
    const owners=new Map(devices.filter(n=>n.config?.device).map(n=>[n.config.device.device_id,n]));
    const edges=[], info=new Map();
    const describe=(node,message)=>info.set(id(node),[...(info.get(id(node))||[]),message]);
    for (const sub of devices) {
      for (const s of sub.config?.subscriptions || []) {
        const pub=owners.get(s.publisher);
        const present=pub?.config.publications?.some(p=>p.stream_id===s.stream_id && p.publisher===s.publisher);
        if (!pub) {
          describe(sub,s.stream_id+" · внешний издатель "+s.publisher);
          continue;
        }
        const poll=telemetry[id(sub)];
        const obs=poll?.available && poll.subscriptions?.find(row=>row.stream===s.stream_id);
        const state=!present?"unconfigured":obs && ["active","expired","waiting"].includes(obs.status)?obs.status:"unknown";
        const label=pub.name+" → "+sub.name+" · "+s.stream_id+" · "+titles[state]+
          (obs?.age_ms!=null && obs.tal_ms!=null?" ("+obs.age_ms+" / "+obs.tal_ms+" мс)":"");
        edges.push({from:id(pub),to:id(sub),stream:s.stream_id,state,label});
      }
    }
    for (const pub of devices) {
      for (const stream of pub.config?.publications || []) {
        if (!edges.some(e=>e.from===id(pub) && e.stream===stream.stream_id))
          describe(pub,stream.stream_id+" · подписки не настроены");
      }
    }
    return {edges,info};
  }
  function svg(tag,attrs={},text) {
    const node=document.createElementNS("http://www.w3.org/2000/svg",tag);
    for(const [key,value] of Object.entries(attrs)) node.setAttribute(key,value);
    if(text!=null) node.textContent=text;
    return node;
  }
  function html(tag,cls,text) {
    const node=document.createElement(tag);node.className=cls;
    if(text!=null)node.textContent=text;
    return node;
  }
  function interactive(group,label,selected,action) {
    group.setAttribute("role","button");group.setAttribute("tabindex","0");
    group.setAttribute("aria-label",label);group.setAttribute("aria-pressed",String(selected));
    group.append(svg("title",{},label));
    group.onclick=action;
    group.onkeydown=e=>{
      if(e.key==="Enter" || e.key===" ") {e.preventDefault();action();}
    };
  }
  function labelPlace(p,name,obstacles,wires) {
    const width=Math.max(12,name.length*6.2), half=width/2;
    const spots=[{x:0,y:22},{x:0,y:-13},{x:16+half,y:4},{x:-16-half,y:4}];
    function score(s) {
      const box={left:p.x+s.x-half-1,right:p.x+s.x+half+1,top:p.y+s.y-10,bottom:p.y+s.y+2};
      const clipped=box.left<1 || box.right>W-1 || box.top<0 || box.bottom>H;
      const overlaps=obstacles.filter(b=>box.left<b.right && box.right>b.left && box.top<b.bottom && box.bottom>b.top).length;
      const crossed=wires.filter(pt=>pt.x>=box.left && pt.x<=box.right && pt.y>=box.top && pt.y<=box.bottom).length;
      return {box,cost:(clipped?10000:0)+overlaps*100+crossed};
    }
    const choices=spots.map(s=>({...s,...score(s)})).sort((a,b)=>a.cost-b.cost);
    obstacles.push(choices[0].box);
    return choices[0];
  }
  function draw(view,{stand,matrix,telemetry,selectedNode,selectedPort,layer,navigate}) {
    const points=positions(stand.nodes), byPort=new Map(matrix.ports.map(r=>[r.port,r]));
    const net=globalThis.GooseStandNetwork, names=globalThis.GooseTopology;
    const flows=layer==="flows";
    const model=flows?flowModel(stand.nodes,telemetry):null;
    const diagram=svg("svg",{viewBox:"0 0 "+W+" "+H,"class":"gs-map-diagram",role:"group",
      "aria-label":flows?"Издатели и подписчики GOOSE":"Рабочие выходы и каналы проекта"});
    const edges=flows?model.edges:outputs(stand), wires=[];
    function path(d,state,label,selected,attrs,action,arrow) {
      const g=svg("g",{"class":"gs-map-edge"+(selected?" is-selected":""),"data-status":state,...attrs});
      interactive(g,label,selected,action);
      if(selected)g.append(svg("path",{d,"class":"gs-map-halo"}));
      g.append(svg("path",{d,"class":"gs-map-wire"}),svg("path",{d,"class":"gs-map-hit"}));
      if(arrow)g.append(svg("path",{d:"M-7,-3.3L0,0L-7,3.3Z","class":"gs-map-arrow",
        transform:"translate("+arrow.x+" "+arrow.y+") rotate("+arrow.angle+")"}));
      diagram.append(g);
    }
    // Parallel streams/outputs have distinct curves even when the endpoints are identical.
    const groups=new Map();
    for(const edge of edges) {
      const key=JSON.stringify([edge.from,edge.to]);
      if(!groups.has(key))groups.set(key,[]);
      groups.get(key).push(edge);
    }
    for (const rows of groups.values()) for (const [i,e] of rows.entries()) {
      const a=points.get(e.from);
      // An unconnected OVS output can be selected as a short open-ended port.
      const b=e.to?points.get(e.to):a && {x:a.x+(a.x>W/2?-1:1)*35,y:a.y-18+i*19};
      if(!a || !b)continue;
      const dx=b.x-a.x,dy=b.y-a.y,len=Math.hypot(dx,dy);
      if(len<1)continue;
      const ux=dx/len,uy=dy/len;
      const bend=(i-(rows.length-1)/2)*22;
      const control={x:(a.x+b.x)/2-bend*uy,y:(a.y+b.y)/2+bend*ux};
      const start={x:a.x+ux*11,y:a.y+uy*11};
      const end={x:b.x-ux*12,y:b.y-uy*12};
      if(!flows && e.transit){end.x=(a.x+b.x)/2;end.y=(a.y+b.y)/2;}
      const mid=e.transit?{x:(start.x+end.x)/2-bend*uy,y:(start.y+end.y)/2+bend*ux}:control;
      const d="M"+start.x+" "+start.y+" Q"+mid.x+" "+mid.y+" "+end.x+" "+end.y;
      const sample=t=>({x:(1-t)**2*start.x+2*t*(1-t)*mid.x+t*t*end.x,
                        y:(1-t)**2*start.y+2*t*(1-t)*mid.y+t*t*end.y});
      for(let j=1;j<=16;j++)wires.push(sample(j/16));
      // Place each arrow inside its own direction, away from the node and the opposite transit arrow.
      const t=e.transit ? 0.6 : 0.8, angle=Math.atan2((1-t)*(mid.y-start.y)+t*(end.y-mid.y),
        (1-t)*(mid.x-start.x)+t*(end.x-mid.x))*180/Math.PI;
      const arrow={...sample(t),angle};
      if (flows) {
        path(d,e.state,e.label,e.from===selectedNode || e.to===selectedNode,
          {"data-map-flow":e.stream,"data-map-subscriber":e.to},()=>navigate({node:e.to,tab:"subscriptions"}),arrow);
      } else {
        const state=net.portState(byPort.get(e.port)), alias=names.port(stand,e.port,matrix);
        const label=alias.label+" · "+titles[state]+" ("+alias.system+")";
        path(d,state,label,e.port===selectedPort,{"data-map-port":e.port},()=>navigate({port:e.port}),arrow);
      }
    }
    const visible=stand.nodes.filter(n=>!flows || n.kind==="device");
    const obstacles=visible.map(n=>{const p=points.get(id(n));return {left:p.x-12,right:p.x+12,top:p.y-9,bottom:p.y+9};});
    for(const n of visible) {
      const p=points.get(id(n)), chosen=id(n)===selectedNode;
      const g=svg("g",{"class":"gs-map-node","data-map-node":id(n),transform:"translate("+p.x+" "+p.y+")"});
      const info=model?.info.get(id(n)) || [];
      const label=[n.name,n.bridge,...info].filter(Boolean).join(" · ");
      interactive(g,label,chosen,()=>navigate({node:id(n)}));
      g.append(svg("rect",{x:-12,y:-9,width:24,height:18,rx:n.kind==="ovs"?2:6,"class":"gs-map-node-box"}));
      if(n.kind==="ovs") {
        g.append(svg("path",{d:"M-7 -2h12m-2 -2 2 2-2 2M7 3H-5m2-2-2 2 2 2","class":"gs-map-symbol"}));
      } else {
        g.append(svg("path",{d:n.kind==="background"?"M-7 3l3-6 4 6 3-6 4 6":"M-5 -3h10v5H-5zM-3 5h6","class":"gs-map-symbol"}));
      }
      if(info.length)g.append(svg("circle",{cx:11,cy:-8,r:3.5,"class":"gs-map-missing"}));
      const name=n.name||id(n), short=name.length>19?name.slice(0,18)+"…":name;
      const place=labelPlace(p,short,obstacles,wires);
      g.append(svg("text",{x:place.x,y:place.y,"text-anchor":"middle"},short));
      diagram.append(g);
    }
    const oldFocus=view.contains(document.activeElement)?document.activeElement?.closest?.("[role=button]"):null;
    view.replaceChildren(diagram);
    if(oldFocus) {
      const attrs=["mapNode","mapPort","mapFlow","mapSubscriber"];
      const fresh=[...diagram.querySelectorAll("[role=button]")].find(g=>attrs.every(k=>g.dataset[k]===oldFocus.dataset[k]));
      fresh?.focus({preventScroll:true});
    }
  }
  function mount(host,{onNavigate,onView}) {
    const header=html("header","gs-map-head"), toggle=html("button","gs-map-toggle","Мнемосхема");
    const tabs=html("div","gs-map-layers"), view=html("div","gs-map-view"), legend=html("div","gs-map-legend"),
      memo=html("p","gs-map-note",note);
    let layer="links", open=true, snapshot=null;
    toggle.type="button";toggle.setAttribute("aria-expanded","true");
    tabs.setAttribute("role","group");tabs.setAttribute("aria-label","Слой мнемосхемы");
    for(const [key,text] of [["links","Линки"],["flows","GOOSE-потоки"]]) {
      const b=html("button","",text);b.type="button";b.dataset.mapLayer=key;
      b.onclick=()=>{if(layer!==key){layer=key;paint();onView();}};tabs.append(b);
    }
    function paint() {
      toggle.setAttribute("aria-expanded",String(open));tabs.hidden=view.hidden=legend.hidden=!open;
      memo.hidden=!open || layer!=="flows";
      for(const b of tabs.children)b.setAttribute("aria-pressed",String(b.dataset.mapLayer===layer));
      if(snapshot && open)draw(view,{...snapshot,layer,navigate:onNavigate});
      legend.replaceChildren();
      const states=layer==="links"?["ok","exception","drift"]:["active","expired","unconfigured","unknown"];
      for(const state of states){const badge=html("span","",titles[state]);badge.dataset.status=state;legend.append(badge);}
    }
    toggle.onclick=()=>{open=!open;paint();onView();};
    header.append(toggle,tabs);host.append(header,view,legend,memo);paint();
    return {update(data){snapshot=data;paint();}, watching:()=>open && layer==="flows"};
  }
  const api={positions,outputs,flowModel,mount,note};
  globalThis.GooseStandMap=api;
  if(typeof module!=="undefined" && module.exports)module.exports=api;
})();
