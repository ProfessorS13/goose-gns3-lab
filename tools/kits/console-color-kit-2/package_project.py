import argparse
import hashlib
import json
from pathlib import Path
import zipfile
p=argparse.ArgumentParser();p.add_argument("--project",required=True);a=p.parse_args()
root=Path(a.project).resolve();raw=(root/"RELEASE_MANIFEST.json").read_bytes();manifest=json.loads(raw.decode("utf-8"))
if manifest.get("local_patch",{}).get("id")!="0.3.2-color.2":raise SystemExit("PACKAGE_ERROR: color.2 patch required")
payload={}
for row in manifest["files"]:
    name=row["path"];path=(root/name).resolve()
    if not path.is_relative_to(root) or name in payload or name=="RELEASE_MANIFEST.json":raise SystemExit("PACKAGE_ERROR: unsafe/duplicate path")
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=row["sha256"]:raise SystemExit("PACKAGE_ERROR: changed file: "+name)
    payload[name]=data
payload["RELEASE_MANIFEST.json"]=raw
if (root/".dockerignore").is_file():payload[".dockerignore"]=(root/".dockerignore").read_bytes()
target=root/"artifacts/packages/goose-device-0.3.2-color.2.zip";target.parent.mkdir(parents=True,exist_ok=True)
with zipfile.ZipFile(target,"x",zipfile.ZIP_DEFLATED) as z:
    for name,data in sorted(payload.items()):z.writestr(name,data)
with zipfile.ZipFile(target) as z:
    bad=z.testzip()
    if bad:raise SystemExit("PACKAGE_ERROR: damaged member: "+bad)
print("PACKAGE_OK: "+str(target));print("FILES: "+str(len(payload)));print("SHA256: "+hashlib.sha256(target.read_bytes()).hexdigest())
