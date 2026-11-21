import argparse
import hashlib
import json
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument("--root",default=str(Path(__file__).resolve().parents[1]));a=p.parse_args()
try:
    root=Path(a.root);manifest=json.loads((root/"RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
    for row in manifest["files"]:
        path=root/row["path"]
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=row["sha256"]:
            raise ValueError("missing/changed file: "+row["path"])
    print("RELEASE_INTEGRITY_OK files=",len(manifest["files"]))
except (OSError,ValueError,KeyError) as e:p.exit(1,"RELEASE_INTEGRITY_ERROR: "+str(e)+"\n")
