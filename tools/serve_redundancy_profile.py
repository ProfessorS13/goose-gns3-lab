"""Start the loopback worker assigned to one GNS3 Web redundancy profile."""

import argparse
import json
import os
from pathlib import Path
import sys
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
PROFILES = Path("/opt/gns3-lab-panel/configs/redundancy-web.json")
PROJECTS = Path("/opt/gns3/projects")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=["prp", "hsr"])
    args = parser.parse_args()
    kind = args.profile
    try:
        profiles = json.loads(PROFILES.read_text(encoding="utf-8"))
        identifier = str(UUID(profiles[kind]))
        if identifier != profiles[kind]:
            raise ValueError(f"Invalid project UUID for {kind}")
        receipt = PROJECTS / identifier / f"goose-{kind}-deployment.json"
        if receipt.resolve(strict=True) != receipt or not receipt.is_file():
            raise ValueError(f"Unexpected deployment receipt for {kind}")
        options = [str(ROOT / "tools/goose_prp_panel.py")] if kind == "prp" else [
            str(ROOT / "tools/hsr/goose-hsr-panel.py"), "--repo", str(ROOT)]
        os.execv(sys.executable, [sys.executable, "-E", "-s", "-B", *options, "--deployment", str(receipt)])
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"GOOSE Lab {kind.upper()}: {error}\n")


if __name__ == "__main__":
    main()
