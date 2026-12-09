"""Offline HTTP, admission, source observation and restoration checks for the live console."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"tools"))
import background_node as bg
import lab_panel
import live_background as source
import live_contract as live
import live_jobs
import stand_console
from scenario_traffic import TARGETS


class LiveTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.panel = Mock()
        self.panel.args = SimpleNamespace(project=bg.CASCADE,root=ROOT,state=Path(folder),gns3="http://unused")
        self.panel.scenario_runs.status.return_value=None
        self.free={"blocked":False,"status_known":True,"reason":"","scenario_active":False,"measurement_active":False}
        self.enterContext(patch.object(stand_console,"lock_status",return_value=self.free))
        self.bg={"node_id":bg.node_id(bg.CASCADE),"name":"bg-01","node_type":"docker","status":"started",
                 "ports":[{"adapter_number":0,"port_number":0,"name":"eth0"}],"properties":{"container_id":"source"}}
        _, ident, mac, tap = TARGETS[bg.CASCADE]
        self.target={"name":"uso-01","node_id":ident,"status":"started","node_type":"docker",
                     "properties":{"container_id":"target","mac_address":mac}}
        nodes=[self.bg,self.target]
        links=[{"nodes":[{"node_id":n["node_id"]}],"tap":t} for n,t in zip(nodes,[bg.PORTS[bg.CASCADE][2],tap])]
        self.panel.request.side_effect={"nodes":nodes,"links":links}.__getitem__
        self.panel.switch_end.side_effect=lambda link,m:(None,link["tap"])
        eff={k:{"value":100000000} for k in ("rate_bps","ceil_bps")}
        self.matrix={"preflight":{"passed":True},"ports":[{"port":t,"status":{"verified":True,"effective":eff}}
                     for t in (tap,bg.PORTS[bg.CASCADE][2],"tap-nps-far","tap-nps-near")]}

    def server(self):
        origin="http://localhost"
        args = SimpleNamespace(origin=origin,root=ROOT)
        server=ThreadingHTTPServer(("127.0.0.1",0),lab_panel.handler(args,[self.panel]))
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        def request(path, data=None):
            req=Request(f"http://127.0.0.1:{server.server_port}"+path,
                        data=None if data is None else json.dumps(data).encode(),
                        headers={"Origin":origin,"Content-Type":"application/json"})
            with build_opener(ProxyHandler({})).open(req,timeout=4) as res:
                return json.load(res)
        return request

    def test_strict_integer_envelope_and_frozen_elf_vectors(self):
        self.assertEqual(live.max_allowed_l2_kbps(64),72727)
        self.assertEqual(live.rate_l1_kbps(72727,64),99999.625)
        live.validate_live(72727,64,0)
        live.validate_live(95000,1500,0)
        for rate,size,pcp in ((72728,64,0),(95001,1500,0),(95000,60,0),(30000,1500,4),(False,1500,0)):
            with self.subTest(rate=rate,size=size,pcp=pcp),self.assertRaises(ValueError):
                live.validate_live(rate,size,pcp)

    def test_http_contract_profile_tbf_and_read_only_preflight(self):
        request=self.server()
        path="/panel/"+bg.CASCADE
        spec=request("/api/live-contract")
        self.assertEqual(spec,live.specification())
        self.assertEqual(request(path+"/live-contract"),spec)
        self.assertEqual([(x["percent"],x["rate_l2_kbps"]) for x in spec["levels"]],list(live.LEVELS.items()))
        self.assertEqual((spec["tbf_rate_mbps"],spec["tbf_rate_bytes_per_sec"],spec["tbf_editable"]),(135,16875000,False))
        owner=[]
        @contextmanager
        def lease():
            owner.append("SH")
            try: yield
            finally: owner.pop()
        original=source.save_profile
        def save(panel,body):
            self.assertEqual(owner,["SH"])
            return original(panel,body)
        cfg=live.default_profile()
        with patch.object(stand_console,"shared_lease",lease),patch.object(source,"runtime",return_value={}),patch.object(source,"save_profile",save):
            data=request(path+"/background-profile?stand=1",{"profile":cfg})
            self.assertEqual(data["profile"],cfg)
            for tbf in (100,120,150):
                with self.assertRaises(HTTPError) as error:
                    request(path+"/background-profile",{"profile":dict(cfg,tbf_mbps=tbf)})
                self.assertEqual(error.exception.code,400)
                self.assertIn("ELF",json.load(error.exception)["error"])
            self.assertEqual(request(path+"/background-profile")["profile"],cfg)
        observed={"passed":False,"checks":[],"ports_verified":0,"opened_projects":[]}
        with patch("matrix_runtime.preflight",return_value=observed),patch.object(stand_console,"shared_lease",side_effect=AssertionError),patch.object(source,"run_guard",side_effect=AssertionError):
            self.assertFalse(request(path+"/live-preflight")["ready"])

    def test_live_preflight_returns_unmatched_container_mac(self):
        from test_matrix_runner import audit_with_changed_eth0

        observed = audit_with_changed_eth0("kc-01", "02:00:00:00:00:37", "cascade")
        request = self.server()
        with patch("matrix_runtime.preflight", return_value=observed), patch.object(source, "runtime", return_value={}), \
                patch.object(stand_console, "shared_lease", side_effect=AssertionError), \
                patch.object(source, "run_guard", side_effect=AssertionError):
            report = request("/panel/" + bg.CASCADE + "/live-preflight")
        self.assertFalse(report["ready"])
        self.assertEqual((report["macs_verified"], report["macs_total"]), (4, 5))
        kc = report["mac_audit"]["kc-01"]
        self.assertNotEqual(kc["registry_mac"], kc["live_mac"])
        self.assertEqual(kc["mac_filter_source"], "container_netns")
        self.assertTrue(any("kc-01" in issue for issue in report["issues"]))

    def test_runtime_qdisc_is_observed(self):
        project=bg.CASCADE
        for kind,rate,cmd in (("fq_codel",None,"/bin/sleep infinity"),("tbf",16875000,"/usr/local/bin/goose-bg-source live cascade 30000 1500 0 30")):
            row={"root":True,"kind":kind,"options":({} if rate is None else {"rate":rate})}
            with patch.object(bg,"running_container",return_value="source"),patch.object(subprocess,"check_output",
                        side_effect=[json.dumps([row]),"PID ARGS\n42 "+cmd]),patch.object(bg,"verified_binary",return_value=(b"",json.loads((ROOT/"tools/goose_bg_build.json").read_bytes())["elf_sha256"])):
                r=source.runtime(self.panel)
            self.assertEqual(r["qdisc"],row)
            self.assertEqual(r["generator_count"],int(kind=="tbf"))
            self.assertEqual(r["limit_bps"],rate*8 if rate else None)
            self.assertTrue(r["elf_ok"])

    def test_trial_verifies_before_sender_and_restores_under_exclusive_lease(self):
        lease=[]
        @contextmanager
        def guard(*a,**kw):
            self.assertIs(kw["switch"],False)
            lease.append("EX")
            try: yield
            finally: lease.pop()
        def restore(*a):
            self.assertEqual(lease,["EX"])
            return {"qdisc":{"kind":"fq_codel"}}
        initial={"elf_ok":True,"generator_count":0,"qdisc":{"kind":"fq_codel"}}
        cfg=dict(live.default_profile(),rate_kbps=30000)
        with patch.object(source,"run_guard",guard),patch.object(source,"runtime",return_value=initial),patch.object(source.project_qos,"get",return_value=self.matrix),patch.object(bg,"source_qdisc",side_effect=restore) as restored,patch.object(bg,"ensure_binary",side_effect=ValueError("drift SHA256")),patch.object(source,"_send") as send:
            with self.assertRaisesRegex(ValueError,"SHA256"):
                source.trial(self.panel,self.panel.args.state,cfg,Event(),lambda p:None)
            send.assert_not_called()
            restored.assert_called_once_with(bg.CASCADE,self.bg,"restore")
            self.assertEqual(lease,[])
        with patch.object(source,"run_guard",guard),patch.object(source,"runtime",return_value=initial),patch.object(source.project_qos,"get",return_value=self.matrix),patch.object(bg,"source_qdisc",side_effect=restore) as restored,patch.object(bg,"ensure_binary",return_value=("/fixed","pin")) as ensure,patch.object(source,"_send",side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                source.trial(self.panel,self.panel.args.state,cfg,Event(),lambda p:None)
            ensure.assert_called_once_with(bg.CASCADE,self.bg)
            restored.assert_called_once_with(bg.CASCADE,self.bg,"restore")
            self.assertEqual(lease,[])

    def test_one_admission_across_modes_and_projects(self):
        jobs=live_jobs.Jobs({bg.CASCADE:self.panel})
        with patch.object(source,"profile",return_value=dict(live.default_profile(),rate_kbps=30000)),patch.object(live_jobs,"Thread"):
            job=jobs.start(self.panel,{"mode":"trial"})
            for body in ({"mode":"trial"},{"mode":"matrix"},{"mode":"stationary"}):
                with self.assertRaises(stand_console.ConsoleLocked): jobs.start(self.panel,body)
            legacy=Mock()
            with self.assertRaises(stand_console.ConsoleLocked): jobs.legacy_start(self.panel,legacy)
            legacy.assert_not_called()
            self.assertTrue(jobs.stop(job["id"])["stopping"])
        self.assertTrue(jobs.cancel.is_set())

    def test_fdb_summary_uses_only_windows_with_an_active_source(self):
        windows = []
        for i, flood in enumerate((None, True, False)):
            path = self.panel.args.state / f"{i}.json"
            window = {"background": {"generator_invoked": flood is not None},
                      "fdb": {"zero_flood": flood}, "outcomes": {"rules": []},
                      "goose_transport": {"pairs": {}}}
            path.write_text(json.dumps(window))
            windows.append(path)
        self.assertIsNone(live_jobs.window_criteria(windows[:1], {})["fdb"])
        self.assertTrue(live_jobs.window_criteria(windows[:2], {})["fdb"])
        self.assertFalse(live_jobs.window_criteria(windows, {})["fdb"])
