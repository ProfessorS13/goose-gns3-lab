"""Full recordings with engineering run.json must remain readable as ordinary experiment archives."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4
from zipfile import ZipFile

sys.path.insert(0,str(Path(__file__).resolve().parents[1] / "tools"))
from lab_history import ScenarioHistory
from manual_run_artifact import write_manual_run
from scenario_delivery import open_archive


class EngineeringHistory(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project, self.ident = str(uuid4()), uuid4().hex
        self.history = ScenarioHistory(state,self.project)
        self.folder = self.history.path / self.ident
        self.folder.mkdir(parents=True)
        self.status = dict(id=self.ident, project=self.project, mode="manual",status="failed",archive=True,
                           artifact_schema_version="1.1.0", started_ns=1, updated_ns=4, scenario="Проверка")
        (self.folder/"status.json").write_text(json.dumps(self.status))
        (self.folder/"manual-actions.jsonl").touch()
        self.document = write_manual_run(self.folder,self.status,measure_start_mono_ns=1,
                                         measure_end_mono_ns=2,settle_s=2,rx_tail_s=1,cooldown_s=2,replay_file=None)
        raw = (self.folder/"run.json").read_bytes()
        self.manifest = dict(self.status,format="goose-scenario-run/v1", files=[
            dict(file="run.json",bytes=len(raw),sha256=sha256(raw).hexdigest()),
            dict(file="manual-actions.jsonl",bytes=0,sha256=sha256(b"").hexdigest())])
    def save(self):
        (self.folder/"manifest.json").write_text(json.dumps(self.manifest))
        with ZipFile(self.history.path/(self.ident+".zip"),"w") as archive:
            for name in ["manifest.json", *(e["file"] for e in self.manifest["files"])]:
                archive.write(self.folder/name,name)

    def test_registered_archive_and_directory_keep_distinct_manifests(self):
        self.save()
        self.assertEqual(self.history.list_runs()[0]["artifact_schema_version"],"1.1.0")
        self.assertEqual(self.history.engineering_run(self.ident), self.document)
        for src in (self.folder,self.folder/"run.json",self.history.path/(self.ident+".zip")):
            with self.subTest(src=src), open_archive(src) as (_,result,_,_):
                self.assertEqual(result["id"],self.ident)
    def test_damaged_result_and_legacy_run_are_not_advertised_as_engineering_data(self):
        self.manifest["files"][0]["sha256"] = "0"*64
        self.save()
        with self.assertRaisesRegex(ValueError,"Контрольная сумма"):
            self.history.engineering_run(self.ident)
        self.status.pop("artifact_schema_version")
        (self.folder/"status.json").write_text(json.dumps(self.status))
        with self.assertRaises(LookupError):
            self.history.engineering_run(self.ident)

    def test_missing_journal_in_zip_is_detected_even_when_run_hash_matches(self):
        self.manifest["files"].pop()
        self.save()
        with self.assertRaisesRegex(ValueError,"подтверждённого источника"):
            self.history.engineering_run(self.ident)
