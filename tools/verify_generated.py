import argparse
from pathlib import Path
from config_core import load_json, expected_files
p=argparse.ArgumentParser();p.add_argument("source");p.add_argument("directory");a=p.parse_args()
try:
    expected=expected_files(load_json(a.source));folder=Path(a.directory)
    if set(x.name for x in folder.iterdir())!=set(expected):raise ValueError("unexpected/missing generated files")
    for name,data in expected.items():
        if (folder/name).read_bytes()!=data:raise ValueError("generated content mismatch: "+name)
    print("GENERATED_OK:",folder)
except (OSError,ValueError) as e:p.exit(1,"VERIFY_ERROR: "+str(e)+"\n")
