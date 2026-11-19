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

def unpack_logs(tar_path,destination,expected_path=None):
    records=[]
    with tarfile.open(tar_path,"r:*") as archive:
        for member in archive:
            path=PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name or ":" in member.name:
                raise ValueError("unsafe tar member: "+member.name)
            if member.isdir():continue
            if not member.isfile():raise ValueError("non-regular tar member: "+member.name)
            if path.suffix!=".log":continue
            if expected_path is not None and path.as_posix()!=expected_path:continue
            target=destination.joinpath(*path.parts)
            if target.exists():raise ValueError("duplicate output log: "+member.name)
            target.parent.mkdir(parents=True,exist_ok=True)
            source=archive.extractfile(member)
            if source is None:raise ValueError("cannot read tar member")
            with source,target.open("xb") as out:shutil.copyfileobj(source,out)
            records.append({"path":target.relative_to(destination).as_posix(),"bytes":target.stat().st_size,"sha256":hashlib.sha256(target.read_bytes()).hexdigest()})
    return records

def collect(host,image,output,include_stopped=False, *, log_root=LOG_ROOT, project=None, experiment=None, runs=None):
    strict=runs is not None
    if strict:
        for value in (project,experiment,*runs.keys(),*runs.values()):
            if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*",value):
                raise ValueError("invalid project, experiment, device or run identifier")
    if not log_root.startswith("/") or ".." in PurePosixPath(log_root).parts:
        raise ValueError("log root must be an absolute container path without parent traversal")
    if not re.fullmatch(r"[A-Za-z0-9_@.:-]+",host) or host.startswith("-"):
        raise ValueError("invalid SSH target")
    if not re.fullmatch(r"[A-Za-z0-9_./:@-]+",image):raise ValueError("invalid image name")
    if not shutil.which("ssh"):raise ValueError("ssh executable not found")
    command="docker ps "+("-a " if include_stopped else "")+"--filter "+shlex.quote("ancestor="+image)+" --format "+shlex.quote("{{json .}}")
    result=subprocess.run(["ssh","-T",host,command],stdout=subprocess.PIPE,text=True,check=True)
    containers=[json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if not containers and not strict:raise ValueError("no matching containers; run updated GNS3 nodes first or select --image")
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    session=Path(output)/("session-"+stamp);session.mkdir(parents=True,exist_ok=False)
    manifest={"host":host,"image_filter":image,"snapshot_utc":stamp,"note":"Copies files only, no packet capture. For final results stop applications first but keep containers. Live files may end with partial records.","containers":[],"errors":[]}
    jobs=[]
    if strict:
        manifest.update(log_root=log_root, project_id=project, experiment=experiment,
                        expected_runs=runs, devices={})
        for device,run in runs.items():
            expected=f"{experiment}/{device}/{run}.log"
            status={"expected_path":expected,"container_id":None}
            manifest["devices"][device]=status
            matches=[c for c in containers if c.get("Names")==f"GNS3.{device}.{project}"]
            if len(matches)!=1:
                status["status"]="container_missing" if not matches else "container_ambiguous"
                status["candidate_ids"]=[c.get("ID") for c in matches]
                manifest["errors"].append(f"{device}: {status['status']}")
            else:
                jobs.append((matches[0],device,expected,status))
    else:
        jobs=[(c,c.get("Names","unknown"),None,{}) for c in containers]
    for container,device,expected,status in jobs:
        cid=container.get("ID","");name=container.get("Names",cid)
        status["container_id"]=cid
        try:
            if not re.fullmatch(r"[0-9a-fA-F]{12,64}",cid):
                raise ValueError("invalid container ID in discovery")
            safe=re.sub(r"[^A-Za-z0-9_.-]","_",name)+"-"+cid[:12]
            destination=session/safe;destination.mkdir()
            entry={"id":cid,"name":name,"files":[]};manifest["containers"].append(entry)
            with tempfile.TemporaryDirectory() as td:
                tar_path=Path(td)/"logs.tar"
                command="docker cp "+shlex.quote(cid+":"+log_root.rstrip("/")+"/.")+" -"
                with tar_path.open("wb") as stream:
                    result=subprocess.run(["ssh","-T",host,command],stdout=stream)
                if result.returncode:
                    raise ValueError(f"docker cp failed (exit {result.returncode})")
                entry["files"]=unpack_logs(tar_path,destination,expected)
            if strict and not any(row["bytes"]>0 for row in entry["files"]):
                status["status"]="log_empty" if entry["files"] else "target_log_missing"
                manifest["errors"].append(f"{device}: {status['status']}")
            else:
                status["status"]="collected"
        except (OSError,ValueError,tarfile.TarError) as exc:
            status.update(status="copy_error",error=str(exc))
            manifest["errors"].append(f"{device}: {exc}")
    if not any(x["files"] for x in manifest["containers"]):
        manifest["errors"].append("no log files collected")
    manifest["completeness"]=("incomplete" if manifest["errors"] else
                              "complete" if strict else "not_checked")
    (session/"collection.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    if manifest["errors"]:
        raise ValueError("collection incomplete: "+"; ".join(manifest["errors"])+"; see "+str(session))
    return session

if __name__=="__main__":
    p=argparse.ArgumentParser(description="Copy container event logs via existing SSH/Docker access; does not stop devices or collect PCAP")
    p.add_argument("--host",required=True);p.add_argument("--image",default="goose-device:0.3.2");p.add_argument("--output",default=str(ROOT/"artifacts/collected"));p.add_argument("--include-stopped",action="store_true")
    p.add_argument("--log-root",default=LOG_ROOT)
    p.add_argument("--project-id")
    p.add_argument("--experiment")
    p.add_argument("--expect-run",action="append",metavar="DEVICE=RUN")
    a=p.parse_args()
    if any((a.project_id,a.experiment,a.expect_run)) and not all((a.project_id,a.experiment,a.expect_run)):
        p.error("--project-id, --experiment and --expect-run must be used together")
    runs=None
    if a.expect_run:
        runs={}
        for pair in a.expect_run:
            device,sep,run=pair.partition("=")
            if not sep or not device or not run or device in runs:
                p.error("expected unique DEVICE=RUN entries")
            runs[device]=run
    try:print("LOGS_COLLECTED:",collect(a.host,a.image,a.output,a.include_stopped,
                                       log_root=a.log_root,project=a.project_id,
                                       experiment=a.experiment,runs=runs))
    except (OSError,ValueError,subprocess.CalledProcessError) as e:p.exit(1,"COLLECTION_ERROR: "+str(e)+"\n")
