"""Recompute the bounded step-2 control from an evidence directory; write JSON only to stdout."""
import argparse
import hashlib
import json
from pathlib import Path

import nps_background_calibration as calibration
from nps_cascade_qos import WORKING
from ovs_profiles import nps_egress_profile


def decode_snapshot_keys(phase):
    for bound in ("batch_before", "before", "after", "batch_after"):
        for row in phase.get(bound, {}).values():
            for name in ("queues", "queue_backlog"):
                row[name] = {int(k): v for k, v in row[name].items()}


def verify(folder):
    raw = (folder / "calibration.json").read_bytes()
    report = json.loads(raw)
    if report.get("q1_sender") != "parallel-existing-source/v1" or report["rate_mbps"] != 100:
        raise ValueError("This capture was not made by the bounded full-batch control")
    project = report["project"]
    switches = report["qos_before"]
    for name, (bridge, ports) in WORKING[project].items():
        if switches[name]["bridge"] != bridge or set(switches[name]["ports"]) != ports:
            raise ValueError(f"{name}: experiment topology changed")
    ingress, egress = calibration.control_directions(project, switches)
    src = ingress[0]
    all_ports = set.union(*(ports for _, ports in WORKING[project].values()))
    if report["direction"] != {"ingress": ingress, "egress": egress}:
        raise ValueError("Captured directions do not match the experiment path")
    result = {"project": project, "input_sha256": {"calibration.json": hashlib.sha256(raw).hexdigest()},
              "verifier_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in (Path(__file__), Path(calibration.__file__))},
              "classification": [], "q1_load": []}
    previous = None
    for label in ("classification", "q1_load"):
        for phase in report[label]:
            workers = 1 if label == "classification" else {30000: 4, 60000: 8}[phase["target_kbps"]]
            if workers != phase["workers"] or (workers > 1 and phase["pcp"] != 3):
                raise ValueError("Unexpected Q1 control settings")
            decode_snapshot_keys(phase)
            path = folder / phase["capture"]
            if path.resolve().parent != folder.resolve():
                raise ValueError("PCAP must be in the evidence directory")
            if previous != path:
                result["input_sha256"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
                packets = calibration.packet_headers(path)
                previous = path
            interfaces = [*(ingress if workers == 1 else [src]), *egress]
            check = calibration.check_step2_phase(phase, packets, phase["capture_statistics"], interfaces, egress,
                                                  all_ports, report["source"], report["target"],
                                                  nps_egress_profile(src), workers)
            result[label].append(dict(target_kbps=phase["target_kbps"], pcp=phase["pcp"],
                                      capture=path.name, workers=workers, **check))
    ab = result["classification"]
    q1 = result["q1_load"]
    result["passed"] = ([(p["target_kbps"], p["pcp"]) for p in ab] == [(0, 4), (1000, 4), (1000, 0)]
                        and all(p["passed"] for p in ab)
                        and {p["target_kbps"] for p in q1 if p["passed"]} == {30000, 60000})
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    args = cli.parse_args()
    summary = verify(args.folder)
    print(json.dumps(summary, indent=2))
    raise SystemExit(0 if summary["passed"] else 1)
