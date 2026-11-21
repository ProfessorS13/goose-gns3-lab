import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"tools"))
from collect_logs import unpack_logs
class CollectorTests(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.out=self.root/"out";self.out.mkdir();self.tar=self.root/"logs.tar"
    def tearDown(self):self.tmp.cleanup()
    def write_member(self,name,symlink=False):
        with tarfile.open(self.tar,"w") as archive:
            m=tarfile.TarInfo(name)
            if symlink:m.type=tarfile.SYMTYPE;m.linkname="/etc/passwd";archive.addfile(m)
            else:m.size=3;archive.addfile(m,io.BytesIO(b"abc"))
    def test_regular(self):
        self.write_member("logs/exp/device/run.log");rows=unpack_logs(self.tar,self.out);self.assertEqual(len(rows),1);self.assertEqual(rows[0]["bytes"],3)
    def test_parent_rejected(self):
        self.write_member("../escape.log")
        with self.assertRaises(ValueError):unpack_logs(self.tar,self.out)
    def test_link_rejected(self):
        self.write_member("link.log",True)
        with self.assertRaises(ValueError):unpack_logs(self.tar,self.out)
    def test_no_overwrite(self):
        self.write_member("run.log");unpack_logs(self.tar,self.out)
        with self.assertRaises(ValueError):unpack_logs(self.tar,self.out)
if __name__=="__main__":unittest.main()
