import datetime as dt
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

FIELDS=("event","experiment","device","run","stream","mono_ms","epoch","stNum","sqNum","detail_truncated")
TOKEN=re.compile(r"[A-Za-z0-9_.-]+\Z")
def sha(data):return hashlib.sha256(data).hexdigest()
def identity(value):return sha(json.dumps(value,ensure_ascii=True,separators=(",",":"),sort_keys=True).encode())
def uint(text,bits):
    if not re.fullmatch(r"[0-9]+",text):raise ValueError("invalid unsigned integer")
    value=int(text)
    if value>=2**bits:raise ValueError("integer out of range")
    return value

def parse_record(text):
    if "\x1b" in text:raise ValueError("ANSI/ESC found in source log")
    if any(ord(c)<32 or ord(c)==127 for c in text):raise ValueError("unescaped control character")
    prefix,sep,detail=text.partition(" detail=")
    if not sep:raise ValueError("detail field missing")
    row={}
    for item in prefix.split(" "):
        key,equal,value=item.partition("=")
        if not equal or not value or key in row:raise ValueError("malformed/duplicate prefix field")
        row[key]=value
    if set(row)!=set(FIELDS):raise ValueError("unsupported record field set")
    for key in ("event","experiment","device","run","stream"):
        if not TOKEN.fullmatch(row[key]) or row[key] in (".",".."):raise ValueError("invalid token: "+key)
    row["mono_ms"]=uint(row["mono_ms"],64)
    row["epoch"]=None if row["epoch"]=="NA" else uint(row["epoch"],63)
    for key in ("stNum","sqNum"):row[key]=None if row[key]=="NA" else uint(row[key],32)
    if (row["stNum"] is None)!=(row["sqNum"] is None):raise ValueError("inconsistent sequence fields")
    if row["detail_truncated"] not in ("0","1"):raise ValueError("invalid truncation flag")
    row["detail_truncated"]=row["detail_truncated"]=="1"
    row["stream"]=None if row["stream"]=="NA" else row["stream"]
    row["detail"]=detail
    return row

def safe_file(root,name):
    if not isinstance(name,str) or not name or "\\" in name or ":" in name:raise ValueError("unsafe relative path")
    p=PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts:raise ValueError("unsafe relative path")
    target=root
    for part in p.parts:
        target=target/part
        if target.is_symlink():raise ValueError("symlink in source path")
    if not target.resolve().is_relative_to(root.resolve()):raise ValueError("source outside collection")
    return target

def inspect_collection(directory):
    root=Path(directory).resolve()
    manifest=json.loads((root/"collection.json").read_text(encoding="utf-8"))
    host=manifest["host"]
    if not isinstance(host,str) or not host:raise ValueError("host missing")
    snapshot=dt.datetime.strptime(manifest["snapshot_utc"],"%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).isoformat().replace("+00:00","Z")
    report={"schema":"goose-import-preview/1","collection":str(root),"collection_snapshot_utc":snapshot,
        "note":"Snapshot time is collector batch time, NOT event time or exact file receipt time. experiment_run_id, timestamp_utc and clock_domain_id are unavailable in source format.",
        "events":[],"issues":[],"source_files":[],"runs":[],"event_counts":{}}
    for error in manifest.get("errors",[]):report["issues"].append({"kind":"collection_error","message":str(error)})
    seen={};runs=set()
    for container in manifest["containers"]:
        cid=container["id"];name=container.get("name",cid)
        if not re.fullmatch(r"[0-9a-fA-F]{12,64}",cid):raise ValueError("invalid container ID")
        safe_name=re.sub(r"[^A-Za-z0-9_.-]","_",name)+"-"+cid[:12]
        container_root=safe_file(root,safe_name)
        for file in container["files"]:
            relative=file["path"]
            try:
                path=safe_file(container_root,relative)
                if path.suffix!=".log" or not path.is_file():raise ValueError("not a log file")
                data=path.read_bytes()
                if len(data)!=file["bytes"] or sha(data)!=file["sha256"]:raise ValueError("file size/hash mismatch")
                source_id=identity({"host":host,"container_id":cid,"path":relative})
                report["source_files"].append({"source_id":source_id,"container_id":cid,"path":relative,"sha256":sha(data),"bytes":len(data)})
                for number,raw in enumerate(data.splitlines(keepends=True),1):
                    if not raw.endswith(b"\n"):
                        report["issues"].append({"kind":"partial_record","source_id":source_id,"line":number});continue
                    try:
                        record=parse_record(raw[:-1].decode("utf-8"))
                        event_id=identity({"source_id":source_id,"line":number})
                        line_sha=sha(raw)
                        if event_id in seen:
                            if seen[event_id]!=line_sha:raise ValueError("conflicting record identity")
                            continue
                        seen[event_id]=line_sha
                        record.update({"source_id":source_id,"source_line_no":number,"record_id":event_id,"raw_record_sha256":line_sha,
                            "host":host,"container_id":cid,"source_path":relative,"timestamp_utc":None,"experiment_run_id":None,"clock_domain_id":None})
                        report["events"].append(record)
                        runs.add((record["experiment"],record["device"],record["run"],cid))
                        counts=report["event_counts"];counts[record["event"]]=counts.get(record["event"],0)+1
                    except (UnicodeError,ValueError) as e:
                        report["issues"].append({"kind":"invalid_record","source_id":source_id,"line":number,"message":str(e)})
            except (OSError,ValueError,KeyError,TypeError) as e:
                report["issues"].append({"kind":"invalid_file","container_id":cid,"path":relative,"message":str(e)})
    report["runs"]=[dict(zip(("experiment","device","run","container_id"),values)) for values in sorted(runs)]
    if not report["source_files"]:report["issues"].append({"kind":"no_source_files"})
    if not report["events"]:report["issues"].append({"kind":"no_valid_events"})
    report["status"]="READY_FOR_REVIEW" if not report["issues"] else "INCOMPLETE"
    report["event_count"]=len(report["events"])
    return report
