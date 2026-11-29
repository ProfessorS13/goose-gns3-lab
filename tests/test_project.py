import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"tools"))
from config_core import load_json,validate,expected_files,device_document,project_hash

class ConfigTests(unittest.TestCase):
    def setUp(self):self.p=load_json(ROOT/"configs/project.json")
    def invalid(self):self.assertTrue(validate(self.p))
    def test_base(self):self.assertEqual(validate(self.p),[])
    def test_multi(self):self.assertEqual(validate(load_json(ROOT/"configs/project-multipub.json")),[])
    def test_autonomous(self):
        for d in self.p["devices"]:self.assertEqual(validate(device_document(self.p,d)),[])
    def test_duplicate_device(self):self.p["devices"].append(copy.deepcopy(self.p["devices"][0]));self.invalid()
    def test_duplicate_stream(self):self.p["streams"].append(copy.deepcopy(self.p["streams"][0]));self.invalid()
    def test_duplicate_signal(self):self.p["streams"][0]["dataset"].append(copy.deepcopy(self.p["streams"][0]["dataset"][0]));self.invalid()
    def test_unknown_field(self):self.p["unknown"]=1;self.invalid()
    def test_wrong_publisher(self):self.p["streams"][0]["publisher"]="missing";self.invalid()
    def test_bad_subscription(self):self.p["devices"][0]["subscriptions"]=["missing"];self.invalid()
    def test_self_subscription(self):self.p["devices"][0]["subscriptions"]=["uso01.measurements"];self.invalid()
    def test_wrong_pubref(self):self.p["devices"][0]["publications"]=["uso02.status"];self.invalid()
    def test_orphan(self):self.p["devices"][0]["publications"]=[];self.invalid()
    def test_tal(self):self.p["streams"][0]["goose"]["timing"]["tal_ms"]=1000;self.invalid()
    def test_burst_tal(self):self.p["streams"][0]["goose"]["timing"]["retransmission_intervals_ms"]=[4000];self.invalid()
    def test_appid_bool(self):self.p["streams"][0]["goose"]["appid"]=True;self.invalid()
    def test_boolean_wrong(self):self.p["streams"][0]["dataset"][-1]["initial"]=0;self.invalid()
    def test_float_bool(self):self.p["streams"][0]["dataset"][0]["initial"]=False;self.invalid()
    def test_float_infinite(self):self.p["streams"][0]["dataset"][0]["initial"]=float("inf");self.invalid()
    def test_float_range(self):self.p["streams"][0]["dataset"][0]["initial"]=1e39;self.invalid()
    def test_integer_range(self):self.p["streams"][0]["dataset"][0].update(type="INT32",initial=2147483648);self.invalid()
    def test_vlan(self):
        for vid, pcp in ((0, 0), (0, 6), (37, 4), (4094, 7)):
            with self.subTest(vid=vid, pcp=pcp):
                self.p["streams"][0]["goose"]["vlan"] = dict(enabled=True, vid=vid, pcp=pcp)
                self.assertEqual(validate(self.p), [])
    def test_invalid_vlan(self):
        for enabled, vid, pcp in ((False, 37, 0), (False, 0, 4), (True, 4095, 4), (True, 0, 8)):
            with self.subTest(enabled=enabled, vid=vid, pcp=pcp):
                self.p["streams"][0]["goose"]["vlan"] = dict(enabled=enabled, vid=vid, pcp=pcp)
                self.invalid()
    def test_address_collision(self):
        a=self.p["streams"][0]["goose"];b=self.p["streams"][1]["goose"]
        b["appid"]=a["appid"];b["destination_mac"]=a["destination_mac"];self.invalid()
    def test_ref_collision(self):self.p["streams"][1]["goose"]["gocb_ref"]=self.p["streams"][0]["goose"]["gocb_ref"];self.invalid()
    def test_duration(self):self.p["experiment"]["duration_s"]=0;self.invalid()
    def test_commit(self):self.p["libiec61850_commit"]="0"*40;self.invalid()
    def test_no_mutation(self):
        before=copy.deepcopy(self.p);expected_files(self.p);self.assertEqual(before,self.p)
    def test_deterministic_hash(self):
        reversed_doc=dict(reversed(list(self.p.items())))
        self.assertEqual(project_hash(reversed_doc),project_hash(self.p))
    def test_supplied_generated(self):
        for profile,name in [("base","project.json"),("multipub","project-multipub.json")]:
            for filename,data in expected_files(load_json(ROOT/"configs"/name)).items():
                self.assertEqual(data,(ROOT/"generated"/profile/filename).read_bytes())
    def test_strict_json(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"bad.json"
            for text in ['{"a":1,"a":2}','{"a":NaN}','{"a":1e999}']:
                p.write_text(text)
                with self.assertRaises(ValueError):load_json(p)
    def test_generate_exclusive(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)/"configs"
            cmd=[sys.executable,str(ROOT/"tools/generate_configs.py"),str(ROOT/"configs/project.json"),"--output",str(folder)]
            a=subprocess.run(cmd,capture_output=True,text=True);self.assertEqual(a.returncode,0,a.stderr)
            original=(folder/"uso-01.json").read_bytes()
            b=subprocess.run(cmd,capture_output=True,text=True);self.assertNotEqual(b.returncode,0)
            self.assertEqual(original,(folder/"uso-01.json").read_bytes())
    def test_tampered_generated(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)/"configs";shutil.copytree(ROOT/"generated/base",folder)
            (folder/"uso-01.json").write_text("{}")
            p=subprocess.run([sys.executable,str(ROOT/"tools/verify_generated.py"),str(ROOT/"configs/project.json"),str(folder)],capture_output=True,text=True)
            self.assertNotEqual(p.returncode,0)

class TimerTests(unittest.TestCase):
    def test_c_timers(self):
        cc=shutil.which("cc") or shutil.which("gcc")
        if not cc:self.skipTest("C compiler unavailable")
        with tempfile.TemporaryDirectory() as td:
            exe=Path(td)/"timers"
            p=subprocess.run([cc,"-std=c11","-Wall","-Wextra","-Werror","-I"+str(ROOT/"src/device"),str(ROOT/"tests/test_timers.c"),"-o",str(exe)],capture_output=True,text=True)
            self.assertEqual(p.returncode,0,p.stderr)
            subprocess.run([str(exe)],check=True)

if __name__=="__main__":unittest.main()
