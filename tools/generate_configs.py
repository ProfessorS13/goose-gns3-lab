import argparse
import shutil
from pathlib import Path
from config_core import load_json, expected_files
p=argparse.ArgumentParser();p.add_argument("source");p.add_argument("--output",required=True);a=p.parse_args()
created=False
try:
    files=expected_files(load_json(a.source));out=Path(a.output)
    out.parent.mkdir(parents=True,exist_ok=True);out.mkdir();created=True
    for name,data in files.items():(out/name).write_bytes(data)
    print("GENERATED:",out,"devices=",len(files)-1)
except (OSError,ValueError) as e:
    if created:shutil.rmtree(out)
    p.exit(1,"GENERATION_ERROR: "+str(e)+"\n")
