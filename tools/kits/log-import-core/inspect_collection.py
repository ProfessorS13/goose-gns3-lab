import argparse
import datetime as dt
import json
from pathlib import Path
import sys
from log_records import inspect_collection

p=argparse.ArgumentParser(description="Read-only validation and normalization of an existing collect_logs.py snapshot; no DB access")
p.add_argument("--collection",required=True)
p.add_argument("--output-dir",required=True)
a=p.parse_args()
try:
    report=inspect_collection(a.collection)
    output=Path(a.output_dir);output.mkdir(parents=True,exist_ok=True)
    stamp=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    target=output/("import-preview-"+stamp+".json")
    with target.open("x",encoding="utf-8") as stream:json.dump(report,stream,ensure_ascii=False,indent=2);stream.write("\n")
    print("PREVIEW_FILE:",target)
    print("STATUS:",report["status"])
    print("SOURCE_FILES:",len(report["source_files"]))
    print("DEVICE_RUNS:",len(report["runs"]))
    print("EVENTS:",report["event_count"])
    print("ISSUES:",len(report["issues"]))
    for event,count in sorted(report["event_counts"].items()):print("COUNT:",event,count)
    sys.exit(0 if report["status"]=="READY_FOR_REVIEW" else 2)
except (OSError,ValueError,KeyError,TypeError) as e:
    p.exit(1,"PREVIEW_ERROR: "+str(e)+"\n")
