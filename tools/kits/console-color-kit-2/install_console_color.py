import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import zipfile

TAG="0.3.2-color.2"
PREVIOUS="0.3.2-color.1"
def digest(data):return hashlib.sha256(data).hexdigest()
def safe(root,name):
    path=(root/name).resolve()
    if not path.is_relative_to(root):raise ValueError("unsafe path: "+name)
    return path
def verify(root,manifest):
    names=set()
    for row in manifest["files"]:
        name=row["path"];path=safe(root,name)
        if name in names or path==root/"RELEASE_MANIFEST.json":raise ValueError("duplicate/self manifest entry")
        names.add(name)
        if not path.is_file() or digest(path.read_bytes())!=row["sha256"]:raise ValueError("missing/changed file: "+name)
    return names

def main():
    p=argparse.ArgumentParser();p.add_argument("--project",required=True);p.add_argument("--apply",action="store_true");a=p.parse_args()
    root=Path(a.project).resolve();kit=Path(__file__).resolve().parent
    raw_manifest=(root/"RELEASE_MANIFEST.json").read_bytes()
    manifest=json.loads(raw_manifest.decode("utf-8"));names=verify(root,manifest)
    previous=manifest.get("local_patch",{})
    if previous.get("id")!=PREVIOUS:raise ValueError("requires installed "+PREVIOUS)
    log_name="src/device/device_log.c";test_name="tests/test_console_color.py";docker_name="Dockerfile"
    for name in (log_name,test_name,docker_name):
        if name not in names:raise ValueError("file absent from manifest: "+name)
    source=(root/log_name).read_text(encoding="utf-8")
    start_marker="static bool console_color=false;";end_marker="static bool fail("
    if source.count(start_marker)!=1 or source.count(end_marker)!=1:raise ValueError("logger helper boundary mismatch")
    start=source.index(start_marker);end=source.index(end_marker)
    if end<=start:raise ValueError("invalid helper boundaries")
    expected=(kit/"expected_color1_helpers.c.txt").read_text(encoding="utf-8")
    if source[start:end].strip()!=expected.strip():raise ValueError("color.1 helper source mismatch")
    if 'if(!write_console(line,(size_t)n,name))' not in source:raise ValueError("stdout hook mismatch")
    replacement=(kit/"console_color_helpers.c.txt").read_text(encoding="utf-8")
    source=source[:start]+replacement.rstrip()+"\n"+source[end:]
    docker=(root/docker_name).read_text(encoding="utf-8")
    old='org.opencontainers.image.version="'+PREVIOUS+'"'
    if docker.count(old)!=1:raise ValueError("Docker label mismatch")
    docker=docker.replace(old,'org.opencontainers.image.version="'+TAG+'"',1)
    replacements={log_name:source.encode("utf-8"),docker_name:docker.encode("utf-8"),test_name:(kit/"test_console_color.py").read_bytes()}
    for row in manifest["files"]:
        if row["path"] in replacements:row["sha256"]=digest(replacements[row["path"]])
    manifest["local_patch"]={"id":TAG,"previous_manifest_sha256":digest(raw_manifest),"previous_patch":previous,"changed_files":list(replacements),"presentation":"whole-line ANSI on stdout only"}
    replacements["RELEASE_MANIFEST.json"]=(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    print("BASELINE_INTEGRITY_OK files="+str(len(names)))
    print("LOCAL_PATCH: "+TAG)
    print("CHANGES: "+", ".join(replacements))
    if not a.apply:print("CHECK_ONLY: no project files changed");return
    before={name:(root/name).read_bytes() for name in replacements}
    stamp=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup=root/"artifacts/backups"/("before-"+TAG+"-"+stamp+".zip");backup.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(backup,"x",zipfile.ZIP_DEFLATED) as z:
        for name,data in before.items():z.writestr(name,data)
        z.writestr("PATCH_BACKUP_INFO.json",json.dumps({"patch":TAG,"created_files":[]},indent=2))
    for name,data in before.items():
        if (root/name).read_bytes()!=data:raise ValueError("file changed during preparation: "+name)
    try:
        for name,data in replacements.items():(root/name).write_bytes(data)
        verify(root,manifest)
    except BaseException:
        for name,data in before.items():(root/name).write_bytes(data)
        raise
    print("BACKUP: "+str(backup));print("PATCH_APPLIED: "+TAG)
    print("RELEASE_INTEGRITY_OK files="+str(len(manifest["files"])))
    print("NOTE: local development patch; full Linux/Docker tests still required")

if __name__=="__main__":
    try:main()
    except (OSError,ValueError,KeyError,TypeError) as e:print("PATCH_ERROR: "+str(e),file=sys.stderr);sys.exit(1)
