import argparse
import datetime
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
ROOT=Path(__file__).resolve().parents[1]
LOG_ROOT="/opt/goose-device/artifacts/logs"

def unpack_logs(tar_path,destination):
    records=[]
    with tarfile.open(tar_path,"r:*") as archive:
        for member in archive:
            path=PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name or ":" in member.name:
                raise ValueError("unsafe tar member: "+member.name)
            if member.isdir():continue
            if not member.isfile():raise ValueError("non-regular tar member: "+member.name)
            if path.suffix!=".log":continue
            target=destination.joinpath(*path.parts)
            if target.exists():raise ValueError("duplicate output log: "+member.name)
            target.parent.mkdir(parents=True,exist_ok=True)
            source=archive.extractfile(member)
            if source is None:raise ValueError("cannot read tar member")
            with source,target.open("xb") as out:shutil.copyfileobj(source,out)
            records.append({"path":target.relative_to(destination).as_posix(),"bytes":target.stat().st_size,"sha256":hashlib.sha256(target.read_bytes()).hexdigest()})
    return records

def collect(host,image,output,include_stopped=False):
    if not re.fullmatch(r"[A-Za-z0-9_@.:-]+",host) or host.startswith("-"):
        raise ValueError("invalid SSH target")
    if not re.fullmatch(r"[A-Za-z0-9_./:@-]+",image):raise ValueError("invalid image name")
    if not shutil.which("ssh"):raise ValueError("ssh executable not found")
    command="docker ps "+("-a " if include_stopped else "")+"--filter "+shlex.quote("ancestor="+image)+" --format "+shlex.quote("{{json .}}")
    result=subprocess.run(["ssh","-T",host,command],stdout=subprocess.PIPE,text=True,check=True)
    containers=[json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if not containers:raise ValueError("no matching containers; run updated GNS3 nodes first or select --image")
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    session=Path(output)/("session-"+stamp);session.mkdir(parents=True,exist_ok=False)
    manifest={"host":host,"image_filter":image,"snapshot_utc":stamp,"note":"Copies files only, no packet capture. For final results stop applications first but keep containers. Live files may end with partial records.","containers":[],"errors":[]}
    for container in containers:
        cid=container.get("ID","");name=container.get("Names",cid)
        if not re.fullmatch(r"[0-9a-fA-F]{12,64}",cid):raise ValueError("invalid container ID in discovery")
        safe=re.sub(r"[^A-Za-z0-9_.-]","_",name)+"-"+cid[:12]
        destination=session/safe;destination.mkdir()
        entry={"id":cid,"name":name,"files":[]};manifest["containers"].append(entry)
        with tempfile.TemporaryDirectory() as td:
            tar_path=Path(td)/"logs.tar"
            with tar_path.open("wb") as stream:
                result=subprocess.run(["ssh","-T",host,"docker cp "+cid+":"+LOG_ROOT+"/. -"],stdout=stream)
            if result.returncode:
                manifest["errors"].append("docker cp failed for "+cid);continue
            try:entry["files"]=unpack_logs(tar_path,destination)
            except (OSError,ValueError,tarfile.TarError) as e:manifest["errors"].append(cid+": "+str(e))
    (session/"collection.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    if not any(x["files"] for x in manifest["containers"]):manifest["errors"].append("no log files collected")
    if manifest["errors"]:
        (session/"collection.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        raise ValueError("collection incomplete: "+"; ".join(manifest["errors"])+"; see "+str(session))
    return session

if __name__=="__main__":
    p=argparse.ArgumentParser(description="Copy container event logs via existing SSH/Docker access; does not stop devices or collect PCAP")
    p.add_argument("--host",required=True);p.add_argument("--image",default="goose-device:0.3.2");p.add_argument("--output",default=str(ROOT/"artifacts/collected"));p.add_argument("--include-stopped",action="store_true");a=p.parse_args()
    try:print("LOGS_COLLECTED:",collect(a.host,a.image,a.output,a.include_stopped))
    except (OSError,ValueError,subprocess.CalledProcessError) as e:p.exit(1,"COLLECTION_ERROR: "+str(e)+"\n")
