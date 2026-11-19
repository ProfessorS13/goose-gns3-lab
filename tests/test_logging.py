import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
class LoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc=shutil.which("cc") or shutil.which("gcc")
        if not cc:raise unittest.SkipTest("C compiler unavailable; logging tests run in Docker")
        cls.tmp=tempfile.TemporaryDirectory();cls.exe=Path(cls.tmp.name)/"log-test"
        p=subprocess.run([cc,"-std=c11","-Wall","-Wextra","-Werror","-I"+str(ROOT/"src/device"),str(ROOT/"src/device/device_log.c"),str(ROOT/"tests/log_driver.c"),"-o",str(cls.exe)],capture_output=True,text=True)
        if p.returncode:cls.tmp.cleanup();raise RuntimeError(p.stderr)
    @classmethod
    def tearDownClass(cls):cls.tmp.cleanup()
    def call(self,arg):
        log_root=Path(tempfile.mkdtemp(dir=self.tmp.name))/"logs"
        return subprocess.run([str(self.exe),arg],env=dict(os.environ,GOOSE_LOG_DIR=str(log_root)),capture_output=True,text=True,check=True).stdout
    def test_context(self):
        s=self.call("normal")
        for field in ["event=MESSAGE_RECEIVED","experiment=exp-007-unified-base","device=uso-01","run=dev-test","stream=uso01.measurements","mono_ms=123","epoch=2","stNum=1","sqNum=7"]:self.assertIn(field,s)
    def test_no_forged_sequence(self):
        s=self.call("escape");self.assertIn("stNum=NA sqNum=NA",s);self.assertIn("epoch=NA",s)
    def test_escape(self):
        s=self.call("escape");self.assertEqual(len(s.splitlines()),1);self.assertIn(r"line1\nline2\r\t",s)
    def test_truncate(self):self.assertIn("detail_truncated=1",self.call("long"))
    def test_format_truncate(self):self.assertIn("detail_format_truncated",self.call("format"))
    def test_reinit_rejected(self):self.call("double")
    def test_invalid_context(self):self.call("invalid")
    def test_run(self):self.assertEqual(self.call("run").strip(),"dev-test")
if __name__=="__main__":unittest.main()
