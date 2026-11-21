import argparse
from config_core import load_json, validate
p=argparse.ArgumentParser();p.add_argument("path");a=p.parse_args()
try:
    errors=validate(load_json(a.path))
    if errors: p.exit(1,"CONFIG_ERROR:\n"+"\n".join(errors)+"\n")
    print("CONFIG_OK:",a.path)
except (OSError,ValueError) as e:p.exit(1,"CONFIG_ERROR: "+str(e)+"\n")
