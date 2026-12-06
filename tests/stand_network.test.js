// Run with Node or call runStandNetworkTests() in a browser with stand-network.js loaded.
(() => {
  function runStandNetworkTests(api = globalThis.GooseStandNetwork) {
    let count = 0;
    function check(ok, message) {
      if (!ok) throw new Error(message);
      count++;
    }
    function reference() {
      return {
        backend:"tc-ets", port:"port-test", limit_kbps:100000,
        htb:{burst_bytes:32768, cburst_bytes:32768}, strict_bands:1,
        queue_limits:Array.from({length:4}, () => ({unit:"bytes", limit:131072})),
        ets_quanta_bytes:[6056,3028,1514], default_queue:3, offload_profile:"measurement",
        untagged_goose_queue:null, tagged_goose_queue:null, pcp_to_queue:[3,2,1,1,0,0,0,0],
      };
    }
    const config = reference();
    const flags = patch => api.detectGroups({...config, ...patch});
    let cfg = reference(), state = api.detectGroups(cfg);
    check(!state.manualBuffer && !state.manualBurst && state.timeUs === 10485.76, "canonical readback");
    api.changeRate(cfg, 10000, state);
    check(cfg.queue_limits.every(q => q.limit === 13108) && cfg.htb.cburst_bytes === 3277, "decimal ceil at 10 Mb/s");
    check(api.detectGroups(cfg).timeUs === 10485.76, "prefer calibrated time at ambiguous rates");
    state.timeUs = 10490;
    api.changeRate(cfg, 100000, state);
    check(cfg.queue_limits[0].limit === 131125 && api.detectGroups(cfg).timeUs === 10490, "operator time on 10-us grid");
    const exceptional = {...config, limit_kbps:99000};
    check(flags({limit_kbps:99000}).manualBuffer && flags({limit_kbps:99000}).manualBurst, "detect both manual groups after readback");
    check(!flags({ets_quanta_bytes:[1,1,1],offload_profile:null,pcp_to_queue:[1,1,1,1,1,1,1,1]}).manualBuffer, "independent from classifier, weights and offload");
    for (const [title, limits] of [
      ["non-grid", config.queue_limits.map(q => ({...q, limit:100001}))],
      ["mixed", config.queue_limits.map((q,i) => ({...q, limit:q.limit+i}))],
      ["packet FIFO", config.queue_limits.map(q => ({...q, unit:"packets"}))],
      ["three leaves", config.queue_limits.slice(1)],
    ]) check(flags({queue_limits:limits}).manualBuffer && !flags({queue_limits:limits}).manualBurst, title + " is manual only for buffers");
    const precise = {...config, limit_kbps:99999, htb:{burst_bytes:32768,cburst_bytes:32768}};
    check(api.validate(precise).length === 0, "valid backend kbit rates need not be multiples of the model input step");
    check(flags({htb:{burst_bytes:32768,cburst_bytes:32767}}).manualBurst, "non-equal burst and cburst");
    cfg = reference(); state = api.detectGroups(cfg); state.manualBurst = true; cfg.htb.burst_bytes = 40000;
    api.changeRate(cfg, 90000, state);
    check(cfg.queue_limits[0].limit === 117965 && cfg.htb.burst_bytes === 40000 && cfg.htb.cburst_bytes === 32768, "manual burst group survives speed edit");
    api.restoreAuto(cfg, state);
    check(!state.manualBurst && !state.manualBuffer && cfg.htb.burst_bytes === 29492 && cfg.htb.cburst_bytes === 29492, "restore both burst values");
    cfg = reference(); state = api.detectGroups(cfg); state.manualBuffer = true;
    api.changeRate(cfg, 90000, state);
    check(cfg.queue_limits[0].limit === 131072 && cfg.htb.burst_bytes === 29492, "explicit manual edit of an auto-compatible group is sticky");
    check(api.shares(config).map(d => d.toFixed(1)).join("/") === "57.1/28.6/14.3", "weighted residual shares");
    check(api.diff(config, exceptional).length === 1 && api.diff(config, exceptional)[0].parameter === "Скорость портов", "only speed changes on the exception");
    const nonstandard = {...config, backend:"other", strict_bands:0, ets_quanta_bytes:[1,2,3,4], offload_profile:null,
      htb:{burst_bytes:800,cburst_bytes:900}, queue_limits:config.queue_limits.map(() => ({limit:8,unit:"packets"}))};
    const labels = api.diff(nonstandard, config).map(row => row.parameter).join("/");
    for (const label of ["Дисциплина Q0","Буфер очереди Q0","Квант очереди Q1","Допустимая микропачка (burst)",
      "Предельная микропачка (cburst)","Очередей со строгим приоритетом","Режим точных измерений","priority-tags"])
      check(labels.includes(label), "reset diff: " + label);
    check(api.validate({...config,limit_kbps:10000000}).length === 0 && api.validate({...config,limit_kbps:10000001}).length > 0, "rate validation");
    check(api.validate({...config,htb:{burst_bytes:4294967296}}).length > 0, "overflow rejected");
    const inherited = api.fromProfile({...exceptional,profile_id:"passport",media:"fiber"}, config);
    check(inherited.profile_id === "passport" && inherited.port === config.port && api.diff(inherited,config).length === 0, "port passport retained when restoring inheritance");
    for (const [k,d,label] of [[0,0,"4/4 OK"],[1,0,"3/4 OK + 1 искл."],[0,1,"3/4 OK + 1 drift"],[1,1,"2/4 OK + 1 искл. + 1 drift"]]) {
      const rows = Array.from({length:4}, (_,i) => ({verified:i>=d, drift:i<d?["gso"]:[], exception:i<d+k}));
      check(api.networkBadge(rows) === label, "exclusive badge counts " + label);
    }
    if (typeof document !== "undefined") {
      const host = document.createElement("section");
      document.body.append(host);
      try {
        let next, issues, edits, uiState;
        const show = (cfg = reference(), more = {}) => {
          next = cfg; issues = []; edits = 0; uiState = {};
          api.editor(host,{config:cfg, standard:config, common:config, uiState, ...more,
            onChange:(v,errors) => {next=v; issues=errors; edits++;}});
        };
        const elt = key => host.querySelector('[data-net="'+key+'"]');
        const type = (key, v) => {const e=elt(key); e.value=String(v); e.dispatchEvent(new Event("input"));};
        const choose = (key,v) => {const e=elt(key); e.value=v; e.dispatchEvent(new Event("change"));};
        const btn = name => [...host.querySelectorAll("button")].find(b => b.textContent === name);
        show();
        check(elt("tc") && !elt("tc").open && elt("chip").textContent === "Реализация tc: авто", "collapsed automatic implementation");
        elt("buffer-ms").focus(); elt("buffer-ms").blur();
        check(!edits && elt("buffer-ms").value === "10,49" && next.queue_limits[0].limit===131072, "read-only focus/blur retains canonical value");
        check(!!elt("common-unit") && !!elt("common-limit") && !elt("q0-limit") && !elt("q0-quantum"), "one shared unit and limit, strict quantum read-only");
        check(host.querySelectorAll(".gs-net-pcp-row").length===8 && host.textContent.includes("0,1219 мс") && host.textContent.includes("0,0122 мс"), "8 PCP entries and L1 serialization");
        elt("tc").open=true;
        elt("equal").click();
        check(elt("q3-limit").value === "131072" && !elt("common-unit"), "unlinked limits are initialized, no implicit unit conversion");
        choose("q2-unit","packets");
        check(elt("q2-limit").value === "" && next.queue_limits[1].limit === 131072 && issues.length>0, "discipline change alone clears limit in that group");
        type("q2-limit",250);
        check(!issues.length && next.queue_limits[2].limit===250, "new limit accepted");
        show(); elt("tc").open=true;
        type("burst_bytes",40000); type("rate",90);
        check(next.queue_limits[0].limit===117965 && next.htb.burst_bytes===40000 && elt("chip").textContent.endsWith("(burst)"), "live Rule A");
        elt("auto").click();
        check(next.htb.burst_bytes===29492 && next.htb.cburst_bytes===29492 && elt("tc").open && elt("chip").textContent.endsWith("авто"), "restore button stays in disclosure");
        type("rate",99); type("common-limit",131072); type("burst_bytes",32768); type("cburst_bytes",32768);
        check(api.diff(config,next).length===1 && elt("chip").textContent.endsWith("(буфер, burst)"), "manual limit and burst after changing rate");
        show(next,{exception:true});
        check(elt("chip").textContent.endsWith("(буфер, burst)") && !elt("rate").readOnly, "99-Mbit readback still has working speed knob");
        btn("Вернуть к общему профилю").click();
        check(!api.diff(config,next).length && elt("chip").textContent.endsWith("авто"), "return button clears exception and manual settings");
        type("q1-quantum",1514);
        check(host.querySelector(".gs-net-priorities").textContent.includes("25,0%"), "live weight update");
        show(); type("buffer-ms","10,499"); type("rate",10);
        check(issues.length>0 && next.queue_limits.every(q => q.limit===null), "invalid time preserved across unrelated changes");
        show(); type("buffer-ms","10,49");
        check(next.queue_limits[0].limit===131125 && !issues.length, "explicit time entry differs from reading rounded text");
        btn("Сбросить к стандарту").click();
        check(next.queue_limits[0].limit===131072 && !api.diff(next,config).length, "reset standard from server");
      } finally {host.remove();}
    }
    return count;
  }
  globalThis.runStandNetworkTests = runStandNetworkTests;
  if (typeof module !== "undefined" && module.exports)
    console.log(runStandNetworkTests(require("../assets/panel/stand-network.js")) + " QoS checks passed");
})();
