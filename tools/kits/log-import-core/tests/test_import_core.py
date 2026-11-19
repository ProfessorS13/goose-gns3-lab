import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from log_records import parse_record,inspect_collection

LINE="event=MESSAGE_RECEIVED experiment=exp-007 device=kc-01 run=dev-1 stream=uso01.measurements mono_ms=123 epoch=2 stNum=1 sqNum=7 detail_truncated=0 detail=value=1 text with spaces"
class RecordTests(unittest.TestCase):
    def test_valid(self):
        row=parse_record(LINE);self.assertEqual(row["sqNum"],7);self.assertEqual(row["detail"],"value=1 text with spaces")
    def test_na(self):
        row=parse_record(LINE.replace("epoch=2 stNum=1 sqNum=7","epoch=NA stNum=NA sqNum=NA"));self.assertIsNone(row["epoch"]);self.assertIsNone(row["stNum"])
    def test_ansi_rejected(self):
        with self.assertRaises(ValueError):parse_record("\x1b[32m"+LINE)
    def test_duplicate_field(self):
        with self.assertRaises(ValueError):parse_record(LINE.replace("event=MESSAGE_RECEIVED","event=A event=B"))
    def test_sequence_range(self):
        with self.assertRaises(ValueError):parse_record(LINE.replace("sqNum=7","sqNum=4294967296"))
    def test_sequence_pair(self):
        with self.assertRaises(ValueError):parse_record(LINE.replace("sqNum=7","sqNum=NA"))
    def test_missing_detail(self):
        with self.assertRaises(ValueError):parse_record(LINE.partition(" detail=")[0])
    def test_escaped_detail_preserved(self):self.assertEqual(parse_record(LINE+r"\nnext")["detail"],"value=1 text with spaces"+r"\nnext")
    def test_unknown_event_allowed(self):self.assertEqual(parse_record(LINE.replace("MESSAGE_RECEIVED","NEW_EVENT"))["event"],"NEW_EVENT")
    def test_invalid_flag(self):
        with self.assertRaises(ValueError):parse_record(LINE.replace("detail_truncated=0","detail_truncated=2"))

class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.cid="abcdef123456";self.relative="exp-007/kc-01/dev-1.log"
    def tearDown(self):self.tmp.cleanup()
    def fixture(self,data=None):
        data=(LINE+"\n").encode() if data is None else data
        path=self.root/("kc-01-"+self.cid)/self.relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
        manifest={"host":"gns3@192.168.56.104","snapshot_utc":"20261116T120000Z","errors":[],"containers":[{"id":self.cid,"name":"kc-01","files":[{"path":self.relative,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}]}]}
        (self.root/"collection.json").write_text(json.dumps(manifest),encoding="utf-8")
        return manifest,path
    def test_ready(self):
        self.fixture();r=inspect_collection(self.root);self.assertEqual(r["status"],"READY_FOR_REVIEW");self.assertEqual(r["event_count"],1)
    def test_no_invented_time(self):
        self.fixture();r=inspect_collection(self.root);self.assertIsNone(r["events"][0]["timestamp_utc"]);self.assertIsNone(r["events"][0]["experiment_run_id"])
    def test_repeat_stable_identity(self):
        self.fixture();a=inspect_collection(self.root);b=inspect_collection(self.root);self.assertEqual(a["events"][0]["record_id"],b["events"][0]["record_id"])
    def test_hash_mismatch(self):
        _,p=self.fixture();p.write_text("changed");r=inspect_collection(self.root);self.assertEqual(r["status"],"INCOMPLETE")
    def test_partial_not_imported(self):
        self.fixture((LINE+"\npartial").encode());r=inspect_collection(self.root);self.assertEqual(r["event_count"],1);self.assertEqual(r["status"],"INCOMPLETE")
    def test_malformed_record(self):
        self.fixture(b"bad line\n");r=inspect_collection(self.root);self.assertEqual(r["event_count"],0);self.assertEqual(r["status"],"INCOMPLETE")
    def test_duplicate_manifest_source_deduped(self):
        manifest,_=self.fixture();manifest["containers"][0]["files"]*=2;(self.root/"collection.json").write_text(json.dumps(manifest));self.assertEqual(inspect_collection(self.root)["event_count"],1)
    def test_collector_error_propagated(self):
        manifest,_=self.fixture();manifest["errors"]=["missing container"];(self.root/"collection.json").write_text(json.dumps(manifest));self.assertEqual(inspect_collection(self.root)["status"],"INCOMPLETE")
    def test_path_traversal_rejected(self):
        manifest,_=self.fixture();manifest["containers"][0]["files"][0]["path"]="../escape.log";(self.root/"collection.json").write_text(json.dumps(manifest));self.assertEqual(inspect_collection(self.root)["status"],"INCOMPLETE")
    def test_device_runs_not_merged(self):
        self.fixture((LINE+"\n"+LINE.replace("run=dev-1","run=dev-2")+"\n").encode());self.assertEqual(len(inspect_collection(self.root)["runs"]),2)

if __name__=="__main__":unittest.main()
