import copy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from manual_run_artifact import summarize_actions, write_manual_run
from run_artifact import evidence, render_run, validate_run
from scenario_lifecycle import ScenarioRuns


class EngineeringArtifact(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        project = str(uuid4())
        panel = Mock()
        panel.args.project, panel.args.state = project, Path(state.name)
        runs = ScenarioRuns(panel)
        self.item = dict(id=uuid4().hex, project=project, mode="manual", capture_start_ns=time.time_ns())
        self.folder = runs.root / self.item["id"]
        self.folder.mkdir(parents=True)
        self.item = runs.update(self.item, "running")
        runs.latest.write_text(json.dumps(self.item), encoding="utf-8")
        self.start = time.monotonic_ns()

        def accepted(event):
            event.update(node="relay-a", stream="trip",
                         changes=[dict(field="on", before=False, after=True)])
            return {"values":[True]}
        runs.manual_action("dataset", "relay-a", accepted)
        runs.manual_action("dataset", "relay-a", lambda event: {"error":"stale update"})
        self.end = time.monotonic_ns()
        self.item["status"] = "completed"
        self.replay = self.folder / "replay.goose"
        self.replay.write_text('warmup(2000)\nrx_tail(1000)\ncooldown(2000)\nat(0, "relay-a", "trip", [on=true])\n',
                               encoding="utf-8")
        self.pair = "relay-a/load-b/trip@2"
        raw = dict(id=self.pair, epoch=2, publisher="relay-a", subscriber="load-b", stream="trip",
                   tap_delivery=dict(quality_ok=True, eligible=3, observed=2, receiver_after_deadline=1,
                                     receiver_unseen=0, delay=dict(p50_us=1200,p95_us=30000,p99_us=30000,max_us=30000),
                                     delivered_by_ms={"3":1,"10":2,"20":2,"100":3}),
                   application=dict(status="available", confirmed=2, unconfirmed=1, ambiguous=0))
        (self.folder/"delivery.json").write_text(json.dumps(dict(run=self.item["id"],pairs=[raw])), encoding="utf-8")
        qos = dict(port_status={"relay-egress":{"queues":[dict(id=0,drops=0)]}})
        for side in ("before","after"):
            (self.folder/f"qos-{side}.json").write_text(json.dumps(qos), encoding="utf-8")

    def produce(self):
        return write_manual_run(self.folder,self.item,measure_start_mono_ns=self.start,measure_end_mono_ns=self.end,
                                settle_s=2,rx_tail_s=1,cooldown_s=2)

    def test_generic_journal_and_evidence_round_trip(self):
        document = self.produce()
        self.assertEqual(self.produce(),document)
        a = document["metadata"]["actions"]
        self.assertEqual((a["count"],a["applied_count"]),(2,1))
        self.assertLessEqual(self.start,int(a["first_action_ns"]))
        self.assertLessEqual(int(a["last_action_ns"]),self.end)
        journal = self.folder/a["journal"]["path"]
        self.assertEqual([json.loads(l)["status"] for l in journal.read_text().splitlines()], ["applied","rejected"])
        self.assertEqual(document["goose_transport"]["pairs"][self.pair]["delivered_by_ms"], {"3":1,"10":2,"20":2,"100":3})
        self.assertEqual(document["telemetry"]["pairs"][self.pair]["confirmed"],2)
        self.assertEqual(document["queues"]["ports"]["relay-egress"]["after_drops"],{"0":0})
        self.assertEqual(document["outcomes"]["overall"],"pass")
        self.assertNotIn("background_pcp0",{r["id"] for r in document["outcomes"]["rules"]})
        self.assertEqual(validate_run(document,self.folder),document)
        for block in ("background","fdb","final_ac5_readback"):
            self.assertIsNone(document.pop(block))
        a.pop("applied_count")
        self.assertEqual(validate_run(document,self.folder),document)
        journal.write_text("",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"changed evidence"):
            validate_run(document,self.folder)

    def test_nonmatrix_limits_and_fail_closed_shape(self):
        doc = self.produce()
        meta = doc["metadata"]
        meta.update(device_elf_sha256="7"*64, elf_sha256="8"*64, port_percent=44.5, rate_l2_mbps=137.125)
        for frame in (60,1518):
            meta["frame_bytes"] = frame
            validate_run(doc,self.folder)
        for field, invalid in (("schema_version","1.2.0"), ("elf_sha256","X"*64),
                               ("device_elf_sha256","7"*64+"\n"), ("frame_bytes",1519),
                               ("frame_bytes",59), ("rate_l2_mbps",-0.1), ("port_percent",100.1)):
            with self.subTest(field=field,value=invalid):
                bad = copy.deepcopy(doc)
                bad["metadata"][field] = invalid
                with self.assertRaises(ValueError):
                    validate_run(bad,self.folder)
        for limit in ("3","10","20","100"):
            bad = copy.deepcopy(doc)
            del bad["goose_transport"]["pairs"][self.pair]["delivered_by_ms"][limit]
            with self.assertRaises(ValueError):
                validate_run(bad,self.folder)
        bad = copy.deepcopy(doc)
        bad["goose_transport"]["pairs"][self.pair]["delivered_by_ms"]["3"] = 3
        with self.assertRaisesRegex(ValueError,"nonmonotone"):
            validate_run(bad,self.folder)

    def test_inconsistent_journal_and_replay_rejected(self):
        doc = self.produce()
        doc["metadata"]["actions"]["count"] += 1
        with self.assertRaisesRegex(ValueError,"disagrees with journal"):
            validate_run(doc,self.folder)
        doc["metadata"]["actions"]["count"] -= 1
        doc["metadata"]["replay_scenario"] = None
        with self.assertRaisesRegex(ValueError,"missing replay"):
            validate_run(doc,self.folder)
        self.replay.write_text('warmup(900)\nat(0, "relay-a", "trip", [true])\n',encoding="utf-8")
        doc["metadata"]["replay_scenario"] = evidence(self.replay,self.folder)
        with self.assertRaisesRegex(ValueError,"phase durations"):
            validate_run(doc,self.folder)
        journal = self.folder/"manual-actions.jsonl"
        journal.write_text('{"status":"applied","reported_monotonic_ns":10}',encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"Incomplete final"):
            summarize_actions(journal,evidence(journal,self.folder))

    def test_partial_run_without_replay_keeps_failure_outcome(self):
        self.replay.unlink()
        self.item["status"]="failed"
        doc=self.produce()
        self.assertEqual(doc["outcomes"]["overall"],"fail")
        self.assertIsNone(doc["metadata"]["replay_scenario"])
        self.assertEqual(validate_run(doc,self.folder),doc)

    def test_generic_event_and_fault_with_arbitrary_pair_and_queue_roles(self):
        manual = self.produce()
        fields = {k:v for k,v in manual.items() if k != "outcomes"}
        metadata = fields["metadata"]
        del metadata["actions"], metadata["replay_scenario"]
        for scenario in ("stationary_background", "command_event", "link_fault"):
            metadata["scenario"] = scenario
            generated = render_run(**fields)
            self.assertEqual(validate_run(generated,self.folder)["outcomes"]["overall"],"pass")
        metadata["status"]="failed"
        self.assertEqual(render_run(**fields)["outcomes"]["overall"],"fail")
