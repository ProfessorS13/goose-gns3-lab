import argparse
import datetime
import hashlib
import json
import shutil
import zipfile
from pathlib import Path, PurePosixPath
KIT=Path(__file__).resolve().parent

def replace_once(text,old,new,label):
    if text.count(old)!=1:raise ValueError("unexpected source fragment: "+label)
    return text.replace(old,new,1)

def load_project(root):
    manifest_path=root/"RELEASE_MANIFEST.json"
    manifest_bytes=manifest_path.read_bytes();manifest=json.loads(manifest_bytes.decode("utf-8"))
    if manifest.get("release")!="0.3.1" or (root/"VERSION").read_text().strip()!="0.3.1":raise ValueError("expected release 0.3.1")
    files={}
    for row in manifest["files"]:
        name=row["path"];p=PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts or "\\" in name or ":" in name or name in files:raise ValueError("unsafe/duplicate manifest path")
        file=root/name
        if file.is_symlink():raise ValueError("source symlink: "+name)
        data=file.read_bytes()
        if hashlib.sha256(data).hexdigest()!=row["sha256"]:raise ValueError("source changed: "+name)
        files[name]=data
    return files,manifest_bytes

def transform(files):
    out=dict(files)
    def read(name):return out[name].decode("utf-8")
    def write(name,text):out[name]=text.encode("utf-8")
    m=read("src/device/main_runtime.c")
    m=replace_once(m,'const char *path=NULL;','const char *path=NULL;const char *log_dir=NULL;',"log_dir variable")
    m=replace_once(m,'if(!strcmp(argv[i],"--config")', 'if(!strcmp(argv[i],"--log-dir")&&i+1<argc&&!log_dir)log_dir=argv[++i];\n        else if(!strcmp(argv[i],"--config")',"CLI")
    m=replace_once(m,'if(!device_log_init(config.experiment_id,config.device_id,run))',
        'if(log_dir&&!device_log_set_directory(log_dir)){fprintf(stderr,"LOG_ERROR: %s\\n",device_log_error());device_config_free(&config);return 1;}\n    if(!device_log_init(config.experiment_id,config.device_id,run))',"log directory setup")
    m=replace_once(m,'fprintf(stderr,"LOG_ERROR: invalid context\\n");','fprintf(stderr,"LOG_ERROR: %s\\n",device_log_error());',"init error")
    m=replace_once(m,'setvbuf(stdout,NULL,_IOLBF,0);','setvbuf(stdout,NULL,_IOLBF,0);\n    device_logf("LOG_OPENED",NULL,log_time(),-1,false,0,0,"path=%s",device_log_path());',"LOG_OPENED")
    m=replace_once(m,'while(running) {','while(running) {\n        if(!device_log_ok()){snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";break;}',"loop health")
    m=replace_once(m,'struct timespec pause={0,1000000};','if(!device_log_ok()){snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";break;}\n        struct timespec pause={0,1000000};',"post-tick health")
    m=replace_once(m,'device_logf("DEVICE_STOPPED",NULL,log_time()',
        'if(!device_log_ok()){result=1;reason="logging_error";}\n    device_logf("DEVICE_STOPPED",NULL,log_time()',"stop health")
    m=replace_once(m,'device_config_free(&config);return result;','if(!device_log_close()){fprintf(stderr,"LOG_CLOSE_ERROR: %s\\n",device_log_error());result=1;}\n    device_config_free(&config);return result;',"close")
    m=m.replace('[--duration-seconds N]','[--duration-seconds N] [--log-dir /absolute/path]')
    write("src/device/main_runtime.c",m)
    t=read("tests/test_logging.py")
    if 'import os\n' not in t:t='import os\n'+t
    old='    def call(self,arg):return subprocess.run([str(self.exe),arg],capture_output=True,text=True,check=True).stdout'
    new='    def call(self,arg):\n        log_root=Path(tempfile.mkdtemp(dir=self.tmp.name))/"logs"\n        return subprocess.run([str(self.exe),arg],env=dict(os.environ,GOOSE_LOG_DIR=str(log_root)),capture_output=True,text=True,check=True).stdout'
    write("tests/test_logging.py",replace_once(t,old,new,"legacy logger test isolated directories"))
    for file in (KIT/"payload").rglob("*"):
        if file.is_file() and "__pycache__" not in file.parts:out[file.relative_to(KIT/"payload").as_posix()]=file.read_bytes()
    for name in ["Dockerfile","Makefile","scripts/check-image.sh","README.md"]:write(name,read(name).replace("0.3.1","0.3.2"))
    docker=read("Dockerfile")
    docker=replace_once(docker,'WORKDIR /opt/goose-device','ENV GOOSE_LOG_DIR=/opt/goose-device/artifacts/logs\nWORKDIR /opt/goose-device',"Docker default logging directory")
    write("Dockerfile",docker)
    write("VERSION","0.3.2\n")
    write("README.md","# 0.3.2: журнал в консоль и файл\n\nСначала прочитать docs/05_file_logging.md. Название локального каталога может оставаться goose-device_0.3.1; версия исходников и образа теперь 0.3.2.\n\n"+read("README.md"))
    name="docs/VERIFICATION.json"
    if name in out:out["docs/history/VERIFICATION-0.3.1.json"]=out.pop(name)
    write(name,json.dumps({"release":"0.3.2","file_logger_tests":"10 PASS in preparation","collector_extraction_tests":"4 PASS in preparation","installer":"fixture checks only","full_docker_build":"NOT RUN","SSH_collection":"NOT RUN","network":"NOT RUN","configuration_changes":"none"},indent=2)+"\n")
    manifest={"release":"0.3.2","files":[{"path":name,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()} for name,data in sorted(out.items())]}
    out["RELEASE_MANIFEST.json"]=(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    return out

def install(project,apply):
    root=project.resolve();old,manifest_bytes=load_project(root);new=transform(old)
    print("VALIDATED_SOURCE: 0.3.1 files=",len(old))
    print("TARGET_RELEASE: 0.3.2; same project directory; configurations unchanged")
    if not apply:print("CHECK_ONLY: no files changed. Use --apply after reviewing the kit.");return
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup=root/"artifacts/backups"/("before-file-logging-0.3.1-"+stamp+".zip")
    archive=root.parent/"goose-device-unified-0.3.2.zip"
    if backup.exists() or archive.exists():raise ValueError("backup or release archive already exists")
    backup.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(backup,"x",zipfile.ZIP_DEFLATED) as z:
        for name,data in sorted(old.items()):z.writestr(name,data)
        z.writestr("RELEASE_MANIFEST.json",manifest_bytes)
    written=[];partial=archive.with_suffix(".zip.partial")
    if partial.exists():raise ValueError("partial release archive exists; source unchanged")
    try:
        for name,data in new.items():
            file=root/name;file.parent.mkdir(parents=True,exist_ok=True);written.append(name);file.write_bytes(data)
        with zipfile.ZipFile(partial,"x",zipfile.ZIP_DEFLATED) as z:
            for name,data in sorted(new.items()):z.writestr("goose-device/"+name,data)
        partial.rename(archive)
    except Exception:
        for name in written:
            file=root/name
            if name in old:file.write_bytes(old[name])
            elif name=="RELEASE_MANIFEST.json":file.write_bytes(manifest_bytes)
            elif file.exists():file.unlink()
        if partial.exists():partial.unlink()
        raise
    print("UPDATED_PROJECT:",root)
    print("BACKUP:",backup)
    print("FULL_RELEASE_ARCHIVE:",archive)
    print("Run integrity, tests, Docker build and network checks before acceptance.")

if __name__=="__main__":
    p=argparse.ArgumentParser(description="Add file logging to project 0.3.1; verify-only unless --apply")
    p.add_argument("--project",required=True);p.add_argument("--apply",action="store_true");a=p.parse_args()
    try:install(Path(a.project),a.apply)
    except (OSError,ValueError,KeyError) as e:p.exit(1,"INSTALL_ERROR: "+str(e)+"\n")
