import errno
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = r"""
#include "device_log.h"
#include <stdio.h>
int main(int argc,char **argv) {
    if(!device_log_init("exp","uso-01","run")) {
        fprintf(stderr,"%s\n",device_log_error()); return 3;
    }
    const char *event=argc>1?argv[1]:"STATE_ACCEPTED";
    device_log_event(event,"uso01.measurements",123,2,true,1,7,"value=1");
    return device_log_close()?0:1;
}
"""
ANSI = re.compile(r"\x1b\[[0-9;]*m")

class ConsoleColorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc=shutil.which("cc") or shutil.which("gcc")
        if not cc: raise unittest.SkipTest("C compiler unavailable; run color tests in Linux/Docker")
        cls.tmp=tempfile.TemporaryDirectory()
        cls.exe=Path(cls.tmp.name)/"color-test"
        driver=Path(cls.tmp.name)/"driver.c"
        driver.write_text(DRIVER,encoding="utf-8")
        p=subprocess.run([cc,"-std=c11","-Wall","-Wextra","-Werror",
            "-I"+str(ROOT/"src/device"),str(ROOT/"src/device/device_log.c"),
            str(driver),"-o",str(cls.exe)],capture_output=True,text=True)
        if p.returncode:
            cls.tmp.cleanup()
            raise RuntimeError(p.stderr)
    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()
    def setUp(self):
        self.case=tempfile.TemporaryDirectory()
        self.root=Path(self.case.name)/"logs"
    def tearDown(self): self.case.cleanup()
    def env(self,mode=None,term="xterm",no_color=None):
        env=dict(os.environ)
        env.pop("GOOSE_LOG_COLOR",None); env.pop("NO_COLOR",None)
        env["GOOSE_LOG_DIR"]=str(self.root); env["TERM"]=term
        if mode is not None: env["GOOSE_LOG_COLOR"]=mode
        if no_color is not None: env["NO_COLOR"]=no_color
        return env
    def call(self,mode=None,event="STATE_ACCEPTED",**kwargs):
        return subprocess.run([str(self.exe),event],env=self.env(mode,**kwargs),capture_output=True,text=True)
    def log(self): return (self.root/"exp/uso-01/run.log").read_text(encoding="utf-8")
    def tty_call(self,mode=None,**kwargs):
        try: import pty
        except ImportError: self.skipTest("POSIX PTY unavailable")
        master,slave=pty.openpty()
        try:
            p=subprocess.Popen([str(self.exe)],env=self.env(mode,**kwargs),stdout=slave,stderr=subprocess.PIPE)
        except BaseException:
            os.close(master); os.close(slave); raise
        os.close(slave)
        chunks=[]
        try:
            while True:
                try: data=os.read(master,4096)
                except OSError as e:
                    if e.errno==errno.EIO: break
                    raise
                if not data: break
                chunks.append(data)
        finally: os.close(master)
        _,err=p.communicate(timeout=10)
        self.assertEqual(p.returncode,0,err.decode())
        return b"".join(chunks).decode().replace("\r\n","\n")
    def test_auto_pipe_plain(self):
        p=self.call("auto"); self.assertEqual(p.returncode,0,p.stderr)
        self.assertNotIn("\x1b",p.stdout); self.assertEqual(p.stdout,self.log())
    def test_default_pipe_plain(self):
        p=self.call(); self.assertEqual(p.returncode,0,p.stderr); self.assertEqual(p.stdout,self.log())
    def test_always_colors_event_only_and_file_clean(self):
        p=self.call("always"); self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn("event=\x1b[32mSTATE_ACCEPTED\x1b[0m experiment=",p.stdout)
        self.assertNotIn("\x1b",self.log()); self.assertEqual(ANSI.sub("",p.stdout),self.log())
        self.assertEqual(ANSI.findall(p.stdout),["\x1b[32m","\x1b[0m"])
    def test_never_plain(self):
        p=self.call("never"); self.assertEqual(p.returncode,0,p.stderr); self.assertEqual(p.stdout,self.log())
    def test_expired_yellow(self):
        p=self.call("always","EXPIRED"); self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn("\x1b[33mEXPIRED\x1b[0m",p.stdout); self.assertEqual(ANSI.sub("",p.stdout),self.log())
    def test_error_red(self):
        p=self.call("always","ERROR"); self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn("\x1b[31mERROR\x1b[0m",p.stdout)
    def test_lifecycle_cyan(self):
        p=self.call("always","DEVICE_STARTED"); self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn("\x1b[36mDEVICE_STARTED\x1b[0m",p.stdout)
    def test_unmapped_event_plain(self):
        p=self.call("always","MESSAGE_RECEIVED"); self.assertEqual(p.returncode,0,p.stderr)
        self.assertNotIn("\x1b",p.stdout); self.assertEqual(p.stdout,self.log())
    def test_invalid_mode_rejected_before_file_creation(self):
        p=self.call("invalid"); self.assertEqual(p.returncode,3)
        self.assertIn("GOOSE_LOG_COLOR",p.stderr); self.assertFalse(self.root.exists())
    def test_auto_tty_color(self):
        s=self.tty_call("auto"); self.assertIn("\x1b[32m",s); self.assertEqual(ANSI.sub("",s),self.log())
    def test_auto_tty_no_color(self):
        s=self.tty_call("auto",no_color="1"); self.assertNotIn("\x1b",s); self.assertEqual(s,self.log())
    def test_auto_tty_dumb_plain(self):
        s=self.tty_call("auto",term="dumb"); self.assertNotIn("\x1b",s); self.assertEqual(s,self.log())
    def test_never_tty_plain(self):
        s=self.tty_call("never"); self.assertNotIn("\x1b",s); self.assertEqual(s,self.log())
    def test_explicit_always_overrides_no_color(self):
        p=self.call("always",no_color="1"); self.assertEqual(p.returncode,0,p.stderr); self.assertIn("\x1b[32m",p.stdout)

if __name__=="__main__": unittest.main()
