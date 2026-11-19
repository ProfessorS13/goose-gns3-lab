import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
class FileLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc=shutil.which("cc") or shutil.which("gcc")
        if not cc:raise unittest.SkipTest("C compiler unavailable; file logging tests run in Docker")
        cls.tmp=tempfile.TemporaryDirectory();cls.exe=Path(cls.tmp.name)/"file-log-test"
        p=subprocess.run([cc,"-std=c11","-Wall","-Wextra","-Werror","-I"+str(ROOT/"src/device"),str(ROOT/"src/device/device_log.c"),str(ROOT/"tests/file_log_driver.c"),"-o",str(cls.exe)],capture_output=True,text=True)
        if p.returncode:cls.tmp.cleanup();raise RuntimeError(p.stderr)
    @classmethod
    def tearDownClass(cls):cls.tmp.cleanup()
    def setUp(self):self.case=tempfile.TemporaryDirectory();self.root=Path(self.case.name)/"logs"
    def tearDown(self):self.case.cleanup()
    def call(self,mode="normal",root=None):
        return subprocess.run([str(self.exe),mode],env=dict(os.environ,GOOSE_LOG_DIR=str(root or self.root)),capture_output=True,text=True)
    def test_console_equals_file(self):
        p=self.call();self.assertEqual(p.returncode,0,p.stderr);self.assertEqual(p.stdout,(self.root/"exp/uso-01/run.log").read_text())
    def test_directories_created(self):
        p=self.call();self.assertEqual(p.returncode,0,p.stderr);self.assertTrue((self.root/"exp/uso-01/run.log").is_file())
    def test_flush_before_explicit_close(self):
        p=self.call("flush");self.assertEqual(p.returncode,0);self.assertIn("STATE_ACCEPTED",(self.root/"exp/uso-01/run.log").read_text())
    def test_exclusive_no_overwrite(self):
        self.assertEqual(self.call().returncode,0);before=(self.root/"exp/uso-01/run.log").read_bytes();self.assertEqual(self.call().returncode,3);self.assertEqual(before,(self.root/"exp/uso-01/run.log").read_bytes())
    def test_path_reported(self):
        p=self.call("context");self.assertEqual(p.returncode,0);self.assertIn(str(self.root/"exp/uso-01/run.log"),p.stderr)
    def test_relative_rejected(self):self.assertEqual(self.call("relative").returncode,0)
    def test_component_file_rejected(self):
        self.root.write_text("not a directory");self.assertEqual(self.call().returncode,3)
    def test_symlink_directory_rejected(self):
        actual=Path(self.case.name)/"actual";actual.mkdir();self.root.symlink_to(actual,target_is_directory=True);self.assertEqual(self.call().returncode,3)
    def test_traversal_context_rejected(self):self.assertEqual(self.call("traversal").returncode,0)
    def test_escaped_file(self):
        p=self.call("escape");self.assertEqual(p.returncode,0);self.assertEqual(len(p.stdout.splitlines()),2);self.assertIn(r"A\nB\r\t",p.stdout);self.assertEqual(p.stdout,(self.root/"exp/uso-01/run.log").read_text())
if __name__=="__main__":unittest.main()
