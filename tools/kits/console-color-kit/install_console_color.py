import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import zipfile

TAG="0.3.2-color.1"

def digest(data): return hashlib.sha256(data).hexdigest()
def relative(root,name):
    path=(root/name).resolve()
    if not path.is_relative_to(root): raise ValueError("unsafe manifest path: "+name)
    return path

def verify(root,manifest):
    rows=manifest["files"]
    seen=set()
    for row in rows:
        name=row["path"]
        if name in seen: raise ValueError("duplicate manifest path: "+name)
        seen.add(name)
        path=relative(root,name)
        if path==root/"RELEASE_MANIFEST.json": raise ValueError("manifest must not hash itself")
        if not path.is_file() or digest(path.read_bytes())!=row["sha256"]:
            raise ValueError("missing/changed file: "+name)
    return seen

def once(text,old,new):
    if text.count(old)!=1: raise ValueError("source anchor mismatch: "+old[:100])
    return text.replace(old,new,1)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--project",required=True)
    p.add_argument("--apply",action="store_true")
    a=p.parse_args()
    root=Path(a.project).resolve(); kit=Path(__file__).resolve().parent
    manifest_path=root/"RELEASE_MANIFEST.json"
    original_manifest=manifest_path.read_bytes()
    manifest=json.loads(original_manifest.decode("utf-8"))
    names=verify(root,manifest)
    log_name="src/device/device_log.c"; docker_name="Dockerfile"; test_name="tests/test_console_color.py"
    for required in (log_name,docker_name):
        if required not in names: raise ValueError("file not covered by baseline manifest: "+required)
    if (root/test_name).exists(): raise ValueError("color test already exists; refusing overwrite")
    source=(root/log_name).read_text(encoding="utf-8")
    if "GOOSE_LOG_COLOR" in source: raise ValueError("color support already present")
    source=once(source,"static FILE *file=NULL;\n","static FILE *file=NULL;\n"+(kit/"console_color_helpers.c.txt").read_text(encoding="utf-8"))
    anchor='    if(!directory[0]) {\n'
    source=once(source,anchor,'    if(!configure_console_color())return false;\n'+anchor)
    source=once(source,'    if(fwrite(line,1,(size_t)n,stdout)!=(size_t)n){errno=EIO;io_failure("write stdout");}',
        '    if(!write_console(line,(size_t)n,name)){errno=EIO;io_failure("write stdout");}')
    docker=(root/docker_name).read_text(encoding="utf-8")
    old='org.opencontainers.image.version="0.3.2"'
    docker=once(docker,old,'org.opencontainers.image.version="'+TAG+'"')
    url="https://github.com/mz-automation/libiec61850.git"
    malformed="["+url+"]("+url+")"
    fixed_markdown=False
    if malformed in docker:
        docker=once(docker,malformed,url); fixed_markdown=True
    if "git remote add origin "+url not in docker: raise ValueError("unexpected libiec61850 origin command")
    replacements={log_name:source.encode("utf-8"),docker_name:docker.encode("utf-8"),test_name:(kit/"test_console_color.py").read_bytes()}
    for name,data in replacements.items():
        row=next((r for r in manifest["files"] if r["path"]==name),None)
        if row is None: manifest["files"].append({"path":name,"sha256":digest(data)})
        else: row["sha256"]=digest(data)
    manifest["local_patch"]={"id":TAG,"base_manifest_sha256":digest(original_manifest),
        "changed_files":list(replacements),"git_url_markdown_corrected":fixed_markdown}
    replacements["RELEASE_MANIFEST.json"]=(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    print("BASELINE_INTEGRITY_OK files="+str(len(names)))
    print("LOCAL_PATCH: "+TAG)
    print("CHANGES: "+", ".join(replacements))
    print("GIT_URL_MARKDOWN_CORRECTED: "+str(fixed_markdown))
    if not a.apply:
        print("CHECK_ONLY: no project files changed"); return
    stamp=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup=root/"artifacts/backups"/("before-"+TAG+"-"+stamp+".zip")
    backup.parent.mkdir(parents=True,exist_ok=True)
    before={name:(root/name).read_bytes() if (root/name).exists() else None for name in replacements}
    with zipfile.ZipFile(backup,"x",zipfile.ZIP_DEFLATED) as z:
        for name,data in before.items():
            if data is not None: z.writestr(name,data)
        z.writestr("PATCH_BACKUP_INFO.json",json.dumps({"patch":TAG,"created_files":[n for n,d in before.items() if d is None]},indent=2))
    for name,data in before.items():
        path=root/name
        current=path.read_bytes() if path.exists() else None
        if current!=data: raise ValueError("file changed during preparation: "+name)
    try:
        for name,data in replacements.items(): (root/name).write_bytes(data)
        verify(root,manifest)
    except BaseException:
        for name,data in before.items():
            path=root/name
            if data is None:
                if path.exists(): path.unlink()
            else: path.write_bytes(data)
        raise
    print("BACKUP: "+str(backup))
    print("PATCH_APPLIED: "+TAG)
    print("RELEASE_INTEGRITY_OK files="+str(len(manifest["files"])))
    print("NOTE: local development patch; base manifest metadata retained, see local_patch")

if __name__=="__main__":
    try: main()
    except (OSError,ValueError,KeyError,TypeError) as e:
        print("PATCH_ERROR: "+str(e),file=sys.stderr); sys.exit(1)
