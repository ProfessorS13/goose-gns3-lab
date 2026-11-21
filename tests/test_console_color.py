import errno
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
ANSI=re.compile(r"\x1b\[[0-9;]*m")
DRIVER=r"""
#include "device_log.h"
#include <stdio.h>
#include <string.h>
int main(int argc,char **argv) {
    if(!device_log_init("exp","uso-01","run")) {
        fprintf(stderr,"%s\n",device_log_error());return 3;
    }
    const char *event=argc>1?argv[1]:"STATE_ACCEPTED";
    if(argc>2&&!strcmp(argv[2],"long")) {
        char detail[6000];memset(detail,'X',sizeof(detail)-1);detail[sizeof(detail)-1]=0;
        device_log_event(event,"uso01.measurements",123,2,true,1,7,detail);
    } else device_log_event(event,"uso01.measurements",123,2,true,1,7,"value=1\nnext");
    return device_log_close()?0:1;
}
"""

class ConsoleColorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc=shutil.which("cc") or shutil.which("gcc")
        if not cc:raise unittest.SkipTest("C compiler unavailable; run color tests in Linux/Docker")
        cls.build=tempfile.TemporaryDirectory()
        driver=Path(cls.build.name)/"driver.c";driver.write_text(DRIVER,encoding="utf-8")
        cls.exe=Path(cls.build.name)/"color-test"
        p=subprocess.run([cc,"-std=c11","-Wall","-Wextra","-Werror","-I"+str(ROOT/"src/device"),str(ROOT/"src/device/device_log.c"),str(driver),"-o",str(cls.exe)],capture_output=True,text=True)
        if p.returncode:cls.build.cleanup();raise RuntimeError(p.stderr)
    @classmethod
    def tearDownClass(cls):cls.build.cleanup()
    def call(self,mode=None,event="STATE_ACCEPTED",tty=False,term="xterm",no_color=None,long=False):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"logs"
            env=dict(os.environ,GOOSE_LOG_DIR=str(root),TERM=term)
            env.pop("GOOSE_LOG_COLOR",None);env.pop("NO_COLOR",None)
            if mode is not None:env["GOOSE_LOG_COLOR"]=mode
            if no_color is not None:env["NO_COLOR"]=no_color
            command=[str(self.exe),event]
            if long:command.append("long")
            if tty:
                try:import pty
                except ImportError:self.skipTest("POSIX PTY unavailable")
                master,slave=pty.openpty()
                try:p=subprocess.Popen(command,env=env,stdout=slave,stderr=subprocess.PIPE)
                except BaseException:os.close(master);os.close(slave);raise
                os.close(slave);chunks=[]
                try:
                    while True:
                        try:data=os.read(master,4096)
                        except OSError as e:
                            if e.errno==errno.EIO:break
                            raise
                        if not data:break
                        chunks.append(data)
                finally:os.close(master)
                _,err=p.communicate(timeout=10)
                stdout=b"".join(chunks).decode().replace("\r\n","\n")
                code=p.returncode;stderr=err.decode()
            else:
                p=subprocess.run(command,env=env,capture_output=True,text=True,timeout=10)
                stdout=p.stdout;stderr=p.stderr;code=p.returncode
            path=root/"exp/uso-01/run.log"
            return code,stdout,path.read_text(encoding="utf-8") if path.exists() else None,stderr
    def plain(self,result):
        code,stdout,log,stderr=result
        self.assertEqual(code,0,stderr);self.assertNotIn("\x1b",stdout);self.assertEqual(stdout,log)
    def colored(self,result,code):
        rc,stdout,log,stderr=result
        self.assertEqual(rc,0,stderr);self.assertNotIn("\x1b",log)
        self.assertEqual(stdout,"\x1b["+code+"m"+log[:-1]+"\x1b[0m\n")
        self.assertEqual(ANSI.sub("",stdout),log)
        self.assertEqual(ANSI.findall(stdout),["\x1b["+code+"m","\x1b[0m"])
    def test_auto_pipe_plain(self):self.plain(self.call("auto"))
    def test_default_pipe_plain(self):self.plain(self.call())
    def test_never_plain(self):self.plain(self.call("never"))
    def test_accepted_whole_line_green(self):self.colored(self.call("always"),"32")
    def test_publish_whole_line_blue(self):self.colored(self.call("always",event="PUBLISH_ATTEMPT"),"94")
    def test_receive_whole_line_cyan(self):self.colored(self.call("always",event="MESSAGE_RECEIVED"),"96")
    def test_expired_whole_line_yellow(self):self.colored(self.call("always",event="EXPIRED"),"33")
    def test_rejected_whole_line_yellow(self):self.colored(self.call("always",event="MESSAGE_REJECTED"),"33")
    def test_error_whole_line_red(self):self.colored(self.call("always",event="ERROR"),"31")
    def test_lifecycle_whole_line_cyan(self):
        for event in ("LOG_OPENED","CONFIG_ACCEPTED","DEVICE_STARTING","DEVICE_STARTED","DEVICE_STOPPED"):
            with self.subTest(event=event):self.colored(self.call("always",event=event),"36")
    def test_summaries_whole_line_magenta(self):
        for event in ("PUBLICATION_SUMMARY","SUBSCRIPTION_SUMMARY"):
            with self.subTest(event=event):self.colored(self.call("always",event=event),"35")
    def test_unmapped_event_whole_line_gray(self):self.colored(self.call("always",event="OTHER_EVENT"),"37")
    def test_invalid_mode_rejected_before_file_creation(self):
        code,stdout,log,stderr=self.call("invalid")
        self.assertEqual(code,3);self.assertIsNone(log);self.assertEqual(stdout,"");self.assertIn("GOOSE_LOG_COLOR",stderr)
    def test_auto_tty_color(self):self.colored(self.call("auto",tty=True),"32")
    def test_auto_tty_no_color(self):self.plain(self.call("auto",tty=True,no_color="1"))
    def test_auto_tty_dumb_plain(self):self.plain(self.call("auto",tty=True,term="dumb"))
    def test_never_tty_plain(self):self.plain(self.call("never",tty=True))
    def test_explicit_always_overrides_no_color(self):self.colored(self.call("always",no_color="1"),"32")
    def test_long_detail_file_unchanged(self):
        result=self.call("always",long=True);self.colored(result,"32");self.assertIn("detail_truncated=1",result[2])

if __name__=="__main__":unittest.main()
