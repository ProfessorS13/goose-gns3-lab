"""Sample guest process CPU between traffic phases and resolve Docker cgroups to open GNS3 nodes."""
import argparse
import json
import os
from pathlib import Path
import re
import time

from lab_metrics import vm_sample
from nps_cascade_qos import request


def processes():
    result = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            row = path.read_text()
            name, _, fields = row[row.index("(") + 1:].rpartition(")")
            f = fields.split()  # starts at field 3 (state)
            cgroup = path.with_name("cgroup").read_text()
        except (FileNotFoundError, ProcessLookupError, PermissionError, UnicodeDecodeError):
            continue
        cid = re.search(r"(?<![0-9a-f])([0-9a-f]{64})(?![0-9a-f])", cgroup)
        result[(int(path.parent.name), int(f[19]))] = (name, int(f[11]) + int(f[12]), cid[1] if cid else None)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--gns", default="http://127.0.0.1")
    parser.add_argument("--origin", default="http://127.0.0.1:3181")
    args = parser.parse_args()
    containers = {}
    for project in request(args.gns + "/v2/projects", args.origin):
        if project["status"] == "opened":
            path = "/v2/projects/" + project["project_id"] + "/nodes"
            for node in request(args.gns + path, args.origin):
                cid = node.get("properties", {}).get("container_id")
                if cid:
                    containers[cid] = {"project": project["name"], "project_id": project["project_id"],
                                       "node": node["name"]}
    a = vm_sample()
    first = processes()
    time.sleep(2)
    last = processes()
    b = vm_sample()
    elapsed = (b["mono_ns"] - a["mono_ns"]) / 1e9
    scale = 100 / os.sysconf("SC_CLK_TCK") / elapsed
    top = []
    for key in last.keys() & first.keys():
        name, tick, cid = last[key]
        delta = tick - first[key][1]
        if delta:
            top.append({"pid": key[0], "comm": name, "pct_one_vcpu": round(delta * scale, 2),
                        "gns3_node": containers.get(cid)})
    ticks = b["cpu_ticks"] - a["cpu_ticks"]
    report = {"utc_end_ns": time.time_ns(), "vcpus": os.cpu_count(), "seconds": elapsed,
              "vm_busy_pct": 100 * (b["busy_ticks"] - a["busy_ticks"]) / ticks,
              "vm_steal_pct": 100 * (b["steal_ticks"] - a["steal_ticks"]) / ticks,
              "processes": sorted(top, key=lambda x: -x["pct_one_vcpu"])[:20]}
    with args.out.open("x") as f:
        json.dump(report, f, indent=2)


if __name__ == "__main__":
    main()
