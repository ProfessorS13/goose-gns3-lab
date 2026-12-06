from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import project_qos as qos
from background_node import CASCADE, STAR
from ovs_profiles import nps_project_ports


class ProjectQosTests(unittest.TestCase):
    def setUp(self):
        context = self.enterContext(ExitStack())
        state = Path(context.enter_context(tempfile.TemporaryDirectory()))
        self.panel = SimpleNamespace(args=SimpleNamespace(project=CASCADE, state=state), topology_lock=RLock(),
                                     ovs_lock=RLock(), scenario_runs=SimpleNamespace(lock=RLock(),status=lambda:None))
        self.wiring = nps_project_ports(CASCADE)
        self.configs = {p:qos.profile_config("nps-100",p) for ports in self.wiring.values() for p in ports}
        self.initial = deepcopy(self.configs)
        self.fail_at = None
        self.patches = []
        context.enter_context(patch.object(qos,"collect",self.collect))
        context.enter_context(patch.object(qos,"set_port",self.set_port))
        self.identity_check=context.enter_context(patch.object(qos,"verify_rollback_identity"))
        context.enter_context(patch.object(qos,"bridge_lock",lambda _:nullcontext()))

    def collect(self, panel, intent=None):
        intent = qos.intent_for(panel) if intent is None else intent
        ports = []
        for bridge, names in self.wiring.items():
            for i, p in enumerate(names):
                cfg = deepcopy(self.configs[p])
                state = {"verified":True, "drift":[], "kernel":{"offload":{k:{"enabled":False} for k in ("rx","tx","gro","tso","gso")}},
                         "effective":{"ovs_priority_tags":{"value":"always"}}, "ovs_qos":[], "openflow_normal":True,
                         "state_revision":"kernel-"+str(cfg["limit_kbps"])}
                ports.append({"bridge":bridge,"port":p,"ordinal":["switch",i],"config":cfg,
                              "status":state,"sources":None})
        return {"project_id":CASCADE,"revision":qos.sha256(qos.canonical([intent,self.configs])).hexdigest(),
                "ports":ports,"intent":deepcopy(intent),"bridge_configs":{},
                "preflight":{"passed":all(r["config"]==qos.expected(intent,r["port"]) for r in ports),"violations":[]}}

    def set_port(self, bridge, port, desired, kernel_revision, sources=None):
        self.patches.append((port,desired["limit_kbps"]))
        self.configs[port] = {k:v for k,v in desired.items() if not (v is None and k in {"profile_id","media","speed_mbps"})}
        if self.fail_at == port:
            self.fail_at = None
            raise ValueError("readback changed after write")

    def preview(self, **payload):
        return qos.post(self.panel,dict(payload,preview=True),set())

    def apply(self, token, **payload):
        return qos.post(self.panel,dict(payload,preview=False,token=token),set())

    def common(self, config, overwrite, *, token=None):
        body = {"config":config, "overwrite_exceptions":overwrite, "preview":token is None}
        if token is not None:
            body["token"] = token
        return qos.post(self.panel,body,set(),common=True)

    def test_custom_common_keeps_exception_then_overwrites_in_one_transaction(self):
        port = next(iter(self.configs))
        custom = {k:v for k,v in self.configs[port].items() if k != "port"}
        custom["limit_kbps"] = 66000
        metadata = {"profile_id":"installed-model", "media":"copper", "speed_mbps":100}
        self.configs[port].update(metadata)
        override = {"port":port, "exception":True, "config":dict(self.configs[port],limit_kbps=99000)}
        self.apply(self.preview(**override)["token"],**override)
        preview = self.common(custom,False)
        with self.assertRaises(qos.ProjectConflict):
            self.common(custom,True,token=preview["token"])
        self.common(custom,False,token=preview["token"])
        self.assertEqual(self.configs[port]["limit_kbps"],99000)
        self.assertTrue(all(c["limit_kbps"] == 66000 for p,c in self.configs.items() if p != port))
        self.assertIn(port,qos.intent_for(self.panel)["exceptions"])
        self.common(custom,True,token=self.common(custom,True)["token"])
        self.assertEqual(qos.intent_for(self.panel)["exceptions"],{})
        self.assertEqual(qos.intent_for(self.panel)["common_config"]["limit_kbps"],66000)
        self.assertTrue(all(c["limit_kbps"] == 66000 and c["offload_profile"] == "measurement" for c in self.configs.values()))
        self.assertEqual(metadata,{k:self.configs[port][k] for k in metadata})
        self.assertTrue(all(not qos.hard_drift(row["status"]) for row in self.collect(self.panel)["ports"]))
        for field in ("offload_profile", "priority_tags"):
            self.assertFalse(any(field in row["changes"] for row in preview["diff"]))
        # A rate-only edit inherits measured offload, HTB and FIFO structure.
        partial = self.common({"backend":"tc-ets", "limit_kbps":55000},False)
        self.assertTrue(all(row["changes"] == ["limit_kbps"] for row in partial["diff"]))
        # The original write contract continues to reject new-route-only payloads.
        with self.assertRaises(ValueError):
            self.preview(config=custom, overwrite_exceptions=False)

    def test_common_rollback_and_return_through_individual_port(self):
        port = next(iter(self.configs))
        custom = {k:v for k,v in self.configs[port].items() if k != "port"}
        custom["limit_kbps"] = 40000
        plan = self.common(custom,False)
        self.fail_at = list(self.configs)[2]
        with self.assertRaises(qos.ProjectConflict) as failure:
            self.common(custom,False,token=plan["token"])
        self.assertTrue(failure.exception.details["rollback_verified"])
        self.assertEqual(self.configs,self.initial)
        self.assertFalse(qos.state_path(self.panel).exists())
        self.common(custom,False,token=plan["token"])
        override = {"port":port,"exception":True,"config":dict(self.configs[port],limit_kbps=93000)}
        self.apply(self.preview(**override)["token"],**override)
        same = dict(override,config=dict(custom,port=port))
        self.apply(self.preview(**same)["token"],**same)
        self.assertEqual(qos.intent_for(self.panel)["exceptions"],{})
        self.assertEqual(self.configs[port],dict(custom,port=port))

    def test_project_changes_all_ports_and_persists_intent(self):
        payload = {"profile_id":"nps-10"}
        plan = self.preview(**payload)
        self.assertEqual(len(plan["diff"]),7)
        self.assertEqual(self.patches,[])
        result = self.apply(plan["token"],**payload)
        self.assertTrue(result["preflight"]["passed"])
        self.assertEqual(qos.intent_for(self.panel)["profile_id"],"nps-10")
        self.assertEqual(len(self.patches),7)
        with self.assertRaises(qos.ProjectConflict):
            self.apply(plan["token"],**payload)

    def test_partial_failure_restores_failed_port_and_prior_ports_reverse(self):
        payload={"profile_id":"nps-10"}
        plan=self.preview(**payload)
        order=[row["port"] for row in plan["diff"]]
        self.fail_at=order[2]
        with self.assertRaises(qos.ProjectConflict) as failure:
            self.apply(plan["token"],**payload)
        self.assertEqual(self.configs,self.initial)
        self.assertTrue(failure.exception.details["rollback_verified"])
        self.assertEqual([p for p,_ in self.patches],order[:3]+order[:3][::-1])
        self.assertFalse(qos.state_path(self.panel).exists())
        self.assertFalse(qos.state_path(self.panel).with_suffix(".pending.json").exists())

    def test_exception_requires_matching_body_and_can_be_cleared(self):
        port=next(iter(self.configs))
        cfg=dict(self.configs[port],limit_kbps=99000)
        payload={"exception":True,"port":port,"config":cfg}
        plan=self.preview(**payload)
        self.assertEqual([r["changes"] for r in plan["diff"] if r["changes"]],[["limit_kbps"]])
        with self.assertRaises(qos.ProjectConflict):
            self.apply(plan["token"],**dict(payload,config=dict(cfg,limit_kbps=98000)))
        self.apply(plan["token"],**payload)
        self.assertEqual(qos.intent_for(self.panel)["exceptions"][port]["limit_kbps"],99000)
        clear={"exception":False,"port":port}
        self.apply(self.preview(**clear)["token"],**clear)
        self.assertEqual(qos.intent_for(self.panel)["exceptions"],{})
        self.assertEqual(self.configs,self.initial)

    def test_hard_drift_even_for_exception(self):
        p=self.collect(self.panel)["ports"][0]
        status=p["status"]
        status["kernel"]["offload"]["gso"]["enabled"]=True
        status["kernel"]["qdiscs"]=[{"kind":"fq_codel"}]
        status["openflow_normal"]=False
        status["ovs_qos"]=["external"]
        self.assertEqual(set(qos.hard_drift(status)),{"offload_gso","fq_codel","actions=NORMAL","Port.qos"})

    def test_existing_five_port_template_preserves_vlan_and_explicit_empty_qos(self):
        self.panel.args.project=STAR
        self.wiring=nps_project_ports(STAR)
        self.configs={p:qos.profile_config("nps-100",p) for ports in self.wiring.values() for p in ports}
        self.panel.switch_presets=Path(__file__).resolve().parents[1]/"configs/switches/presets"
        self.panel.switch_templates=self.panel.args.state/"templates"
        bridge,names=next(iter(self.wiring.items()))
        vlan={"mode":"trunk","tag":None,"trunks":[],"priority_tags":"always","rate":0,"burst":0}
        matrix=self.collect(self.panel)
        matrix["bridge_configs"]={bridge:{"ports":{p:dict(vlan) for p in names},"mirror":None}}
        plan=qos.make_plan(self.panel,matrix,{"template_id":"8bb24153-9018-5b34-9d6d-5c3c08974303","bridge":bridge})
        self.assertEqual(len(plan["mapping"][bridge]),5)
        self.assertEqual([r["after"] is None for r in plan["diff"]],[False,True,True,True,True])
        target=plan["bridge_changes"][bridge]["after"]
        self.assertTrue(all(v["priority_tags"]=="never" and v["trunks"]==[100] for v in target["ports"].values()))
        self.assertEqual(len(plan["measurement_warnings"]),5)
        matrix["intent"]=plan["intent"]
        matrix["bridge_configs"][bridge]=target
        back=qos.make_plan(self.panel,matrix,{"profile_id":"nps-100"})
        self.assertTrue(all(v==vlan for v in back["bridge_changes"][bridge]["after"]["ports"].values()))
        self.assertTrue(all(r["after"]["offload_profile"]=="measurement" for r in back["diff"]))

    def test_pure_unmanaged_port_is_explicitly_unmeasurable_but_restorable(self):
        row=self.collect(self.panel)["ports"][0]
        row["config"]=None
        row["status"].update(verified=False,backend="unmanaged")
        row["status"]["kernel"]["qdiscs"]=[{"kind":"fq_codel","handle":"0:","root":True}]
        self.assertTrue(qos.reversible(row))
        self.assertIn("fq_codel",qos.hard_drift(row["status"]))
        row["status"]["kernel"]["qdiscs"][0]["handle"]="341:"
        self.assertFalse(qos.reversible(row))

    def test_interruption_before_first_write_can_retry_same_preview(self):
        body={"profile_id":"nps-10"}
        plan=self.preview(**body)
        with patch.object(qos,"set_port",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply(plan["token"],**body)
        marker=qos.state_path(self.panel).with_suffix(".pending.json")
        self.assertTrue(marker.exists())
        self.assertFalse(qos.get(self.panel)["preflight"]["passed"])
        self.assertTrue(marker.exists())
        result=self.apply(plan["token"],**body)
        self.assertEqual(result["recovery"],"original_verified")
        self.assertFalse(marker.exists())

    def test_interruption_after_saved_and_verified_intent_completes_journal(self):
        body={"profile_id":"nps-10"}
        plan=self.preview(**body)
        with patch.object(qos,"clear_journal",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply(plan["token"],**body)
        marker=qos.state_path(self.panel).with_suffix(".pending.json")
        self.assertTrue(marker.exists())
        self.assertEqual(qos.intent_for(self.panel)["profile_id"],"nps-10")
        repeat=self.preview(**body)
        result=self.apply(repeat["token"],**body)
        self.assertEqual(result["recovery"],"commit_verified")
        self.assertFalse(marker.exists())
        self.assertEqual(len(self.patches),7)

    def test_interruption_during_kernel_writes_reports_exact_mixed_state_without_writing(self):
        body={"profile_id":"nps-10"}
        plan=self.preview(**body)
        first=plan["diff"][0]["port"]
        second=plan["diff"][1]["port"]
        def interrupted(*args,**kwargs):
            if args[1]==second: raise KeyboardInterrupt
            return self.set_port(*args,**kwargs)
        with patch.object(qos,"set_port",interrupted), self.assertRaises(KeyboardInterrupt):
            self.apply(plan["token"],**body)
        with self.assertRaises(qos.ProjectConflict) as failure:
            self.apply(plan["token"],**body)
        recovery=failure.exception.details["recovery"]
        self.assertEqual(set(recovery["ports"]),{first})
        detail=recovery["ports"][first]
        self.assertEqual(detail["original"]["config"]["limit_kbps"],100000)
        self.assertEqual(detail["observed"]["config"]["limit_kbps"],10000)
        self.assertEqual([x["target"] for x in recovery["writes"]],[first,second])
        self.assertEqual(len(self.patches),1)

    def test_write_then_fsync_failure_restores_original_missing_intent_file(self):
        body={"profile_id":"nps-10"}
        plan=self.preview(**body)
        persist=qos.durable_json
        def persist_then_fail(path,data):
            persist(path,data)
            if path==qos.state_path(self.panel): raise OSError("directory sync failed after replace")
        with patch.object(qos,"durable_json",persist_then_fail), self.assertRaises(qos.ProjectConflict) as failure:
            self.apply(plan["token"],**body)
        self.assertTrue(failure.exception.details["rollback_verified"])
        self.assertEqual(self.configs,self.initial)
        self.assertFalse(qos.state_path(self.panel).exists())
        self.assertFalse(qos.state_path(self.panel).with_suffix(".pending.json").exists())

    def test_replaced_tap_is_not_written_during_rollback(self):
        body={"profile_id":"nps-10"}
        plan=self.preview(**body)
        last=plan["diff"][1]["port"]
        self.fail_at=last
        def check(bridge,rows):
            if rows[0]["port"]==last: raise ValueError("TAP was recreated")
        self.identity_check.side_effect=check
        with self.assertRaises(qos.ProjectConflict) as failure:
            self.apply(plan["token"],**body)
        self.assertFalse(failure.exception.details["rollback_verified"])
        self.assertEqual([rate for port,rate in self.patches if port==last],[10000])
        self.assertTrue(qos.state_path(self.panel).with_suffix(".pending.json").exists())
