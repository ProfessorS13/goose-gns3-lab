"""Read kernel/OVS QoS state of the audited star/cascade or compare two raw snapshots offline."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from ovs_profiles import CASCADE, NPS_RATES, STAR, nps_egress_profile, nps_project_ports
from ovs_tc import OFFLOAD_NAMES

PORTS = {project: nps_project_ports(project, background=False) for project in (STAR, CASCADE)}
FEATURES = tuple(OFFLOAD_NAMES.values())
VOLATILE_QDISC_FIELDS = {"bytes", "packets", "drops", "overlimits", "requeues", "backlog", "qlen", "refcnt"}
STEP2_SCHEMA = "goose-qos-raw/v1"
SNAPSHOT_SCHEMA = "goose-qos-raw/v2"


def expected_ports(project, schema):
    return nps_project_ports(project, background=schema == SNAPSHOT_SCHEMA)


def command(*args):
    process = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if process.returncode:
        raise ValueError(f"{' '.join(args)}: {process.stderr.strip()} (rc={process.returncode})")
    return process.stdout


def read_ovs_row(table, columns, name):
    data = json.loads(
        command("ovs-vsctl", "--timeout=20", "--format=json", "--columns=" + columns, "list", table, name)
    )
    (row,) = data["data"]

    def decode(value):
        if not isinstance(value, list):
            return value
        kind, contents = value
        if kind == "set":
            return [decode(element) for element in contents]
        if kind == "map":
            return {str(key): decode(element) for key, element in contents}
        return contents

    return {key: decode(value) for key, value in zip(data["headings"], row)}


def snapshot(project):
    report = {
        "schema": SNAPSHOT_SCHEMA,
        "project_id": project,
        "started_ns": time.time_ns(),
        "utc": datetime.now(timezone.utc).isoformat(),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "bridges": {},
        "ports": {},
        "errors": [],
    }
    for bridge, ports in expected_ports(project, SNAPSHOT_SCHEMA).items():
        try:
            report["bridges"][bridge] = {
                "ovs": read_ovs_row("Bridge", "_uuid,name,ports,other_config,fail_mode,controller", bridge),
                "flows": command("ovs-ofctl", "-O", "OpenFlow13", "dump-flows", bridge),
            }
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report["errors"].append(str(error))
        for port in ports:
            row = report["ports"][port] = {"bridge": bridge}
            try:
                root = Path("/sys/class/net") / port
                ifindex = (root / "ifindex").read_text().strip()
                row["ifindex"] = int(ifindex)
                row["link"] = json.loads(command("ip", "-j", "-d", "link", "show", "dev", port))[0]
                row["port"] = read_ovs_row(
                    "Port", "_uuid,name,qos,tag,trunks,cvlans,vlan_mode,other_config,interfaces", port
                )
                row["interface"] = read_ovs_row("Interface", "_uuid,name,type,error,ofport,options", port)
                row["actual_bridge"] = command("ovs-vsctl", "port-to-br", port).strip()
                row["offload"] = command("ethtool", "-k", port)
                for kind in ("qdisc", "class"):
                    row[kind] = json.loads(command("tc", "-j", "-d", "-s", kind, "show", "dev", port))
                row["filters"] = {}
                # Check classifiers at every classful qdisc of this model, and at its HTB parent class.
                for parent, qdisc_handle in (("1:", "1:"), ("1:1", "1:"), ("10:", "10:")):
                    if any(q["handle"] == qdisc_handle and q["kind"] in {"htb", "ets"} for q in row["qdisc"]):
                        row["filters"][parent] = json.loads(
                            command("tc", "-j", "-d", "filter", "show", "dev", port, "parent", parent)
                        )
                if (root / "ifindex").read_text().strip() != ifindex:
                    raise ValueError("interface replaced during snapshot")
            except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
                report["errors"].append(f"{port}: {error}")
    report["finished_ns"] = time.time_ns()
    return report


def features(text):
    result = {}
    for name in FEATURES:
        match = re.search(r"^" + re.escape(name) + r":\s*(on|off)(?:\s|$)", text, re.M)
        if not match:
            raise ValueError(f"Unknown ethtool feature {name}")
        result[name] = match[1]
    return result


def flows(raw):
    records = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or re.match(r"^(?:NXST_FLOW|OFPST_FLOW|OFPMP_FLOW) reply\b", line):
            continue
        left, sep, act = line.partition(" actions=")
        if not sep:
            raise ValueError(f"Unparsed OpenFlow record: {line}")
        keys = {"table": "0", "idle_timeout": "0", "hard_timeout": "0"}
        for token in re.split(r"\s*,\s*|\s+", left.strip()):
            k, eq, v = token.partition("=")
            if not token or k in {"cookie", "duration", "n_packets", "n_bytes", "idle_age", "hard_age"}:
                continue
            keys[k] = v if eq else True
        records.append(dict(keys, actions=act.strip()))
    return sort_rows(records)


def sort_rows(rows):
    return sorted(rows, key=lambda x: json.dumps(x, sort_keys=True))


def normalize_port(row, bridge):
    """Keep forwarding settings, omitting only runtime counters and opaque classifier handles."""
    qdiscs = []
    for captured in row["qdisc"]:
        config_row = {k: v for k, v in captured.items() if k not in VOLATILE_QDISC_FIELDS}
        config_row["options"] = {
            k: v for k, v in config_row.get("options", {}).items() if k != "direct_packets_stat"
        }
        qdiscs.append(config_row)
    classes = [{k: v for k, v in captured.items() if k != "stats"} for captured in row["class"]]
    filters = {}
    for parent, entries in row["filters"].items():
        result = []
        for entry in entries:
            rule = dict(entry)
            if "options" in rule:
                # Kernel-allocated per-classifier handle does not select packets or a band.
                rule["options"] = {k: v for k, v in rule["options"].items() if k != "handle"}
            result.append(rule)
        filters[parent] = sort_rows(result)
    ovs_port = row["port"]
    return {
        "qdisc": sort_rows(qdiscs),
        "class": sort_rows(classes),
        "filters": filters,
        "offload": features(row["offload"]),
        "ovs": {k: ovs_port[k] for k in ("qos", "tag", "trunks", "cvlans", "vlan_mode", "other_config")},
        "txqlen": row["link"].get("txqlen"),
        "mtu": row["link"].get("mtu"),
        "flows": flows(bridge["flows"]),
    }


def profile_defects(raw, config, rate_mbps=100):
    """Validate the selected baseline independently of cross-port equality."""
    desired = nps_egress_profile(None, rate_mbps)
    quanta = desired["ets_quanta_bytes"]
    issues = []

    def check(condition, failure):
        if not condition:
            issues.append(failure)

    check(raw["actual_bridge"] == raw["bridge"], "unexpected OVS bridge")
    check(
        raw["interface"]["error"] == []
        and isinstance(raw["interface"]["ofport"], int)
        and raw["interface"]["ofport"] > 0,
        "OVS interface unavailable",
    )
    check(config["ovs"]["qos"] == [], "Port.qos must be empty")
    check(config["ovs"]["other_config"].get("priority-tags") == "always", "Port priority-tags must be always")
    check(
        all(config["ovs"][k] == [] for k in ("cvlans", "trunks", "tag"))
        and config["ovs"]["vlan_mode"] in ([], "trunk"),
        "unexpected VLAN restriction or mode",
    )
    check(config["offload"] == dict.fromkeys(FEATURES, "off"), "required offload flags must all be off")
    check(
        config["flows"]
        == [dict(table="0", priority="0", idle_timeout="0", hard_timeout="0", actions="NORMAL")],
        "expected a single table=0 priority=0 actions=NORMAL flow",
    )
    qdiscs = config["qdisc"]
    qdisc_by_handle = {x["handle"]: x for x in qdiscs}
    check(
        len(qdiscs) == 6 and set(qdisc_by_handle) == {"1:", "10:", "21:", "22:", "23:", "24:"},
        "unexpected qdisc tree",
    )
    root = qdisc_by_handle.get("1:", {})
    htb_options = root.get("options", {})
    check(
        root.get("kind") == "htb"
        and root.get("root") is True
        and htb_options.get("default") in (1, "0x1")
        and htb_options.get("r2q") == 10,
        "expected root 1: HTB default 1 r2q 10",
    )
    ets = qdisc_by_handle.get("10:", {})
    check(
        ets.get("kind") == "ets"
        and ets.get("parent") == "1:1"
        and ets.get("options") == dict(bands=len(desired["queue_limits"]), strict=desired["strict_bands"],
                                       quanta=quanta, priomap=[len(desired["queue_limits"]) - 1] * 16),
        "expected 10: ETS strict 1, weighted three DRR",
    )
    classes = {x["handle"]: x for x in config["class"]}
    check(
        len(config["class"]) == 5 and set(classes) == {"1:1", *(f"10:{i}" for i in range(1, 5))},
        "unexpected classes",
    )
    htb = classes.get("1:1", {})
    check(
        htb.get("class") == "htb"
        and htb.get("root") is True
        and htb.get("leaf") == "0x10"
        and htb.get("rate") == htb.get("ceil") == desired["limit_kbps"] * 125,
        f"expected HTB {rate_mbps} Mbit/s",
    )
    check(
        htb.get("burst") == desired["htb"]["burst_bytes"] and htb.get("cburst") == desired["htb"]["cburst_bytes"],
        f"HTB burst/cburst differ from {desired['htb']}",
    )
    for i, quantum in enumerate([None, *quanta], 1):
        band_class = classes.get(f"10:{i}", {})
        check(
            band_class.get("class") == "ets"
            and band_class.get("leaf") == f"0x2{i}"
            and band_class.get("quantum") == quantum,
            f"ETS class for Q{i-1}",
        )
        leaf = qdisc_by_handle.get(f"2{i}:", {})
        check(
            leaf.get("kind") == "bfifo"
            and leaf.get("parent") == f"10:{i}"
            and leaf.get("options") == {"limit": desired["queue_limits"][i-1]["limit"]},
            f"unexpected bfifo limit on Q{i-1}",
        )
    rules = config["filters"].get("10:", [])
    check(
        all(not records for parent, records in config["filters"].items() if parent != "10:"),
        "unexpected filter outside ETS",
    )
    expected = {10 + i: band for i, band in enumerate(desired["pcp_to_queue"])} | {30: desired["default_queue"]}
    prefs = [x["pref"] for x in rules if "options" in x]
    check(sorted(prefs) == sorted(expected), "expected exactly prefs 10..17,30")
    for x in rules:
        pref = x["pref"]
        options = x.get("options")
        kind, protocol = ("matchall", "all") if pref == 30 else ("flower", "802.1Q")
        check(
            x.get("chain") == 0
            and x.get("kind") == kind
            and x.get("protocol") == protocol
            and pref in expected,
            f"unexpected classifier at pref {pref}",
        )
        if options is not None and pref in expected:
            keys = dict(options.get("keys", {}))
            if keys.get("eth_type") in ("802.1Q", "0x8100", 33024):
                keys.pop("eth_type")
            check(
                keys == ({} if pref == 30 else {"vlan_prio": pref - 10})
                and not options.get("actions")
                and options.get("skip_hw") is True
                and not options.get("in_hw")
                and options.get("classid", options.get("flowid")) == f"10:{expected[pref]+1}",
                f"wrong match/action/class at pref {pref}",
            )
    return issues


def compare(paths, rate_mbps=100):
    failures = []
    records = {}
    differences = {}
    inputs = {}
    schemes = set()
    for path in paths:
        blob = path.read_bytes()
        data = json.loads(blob)
        project = data["project_id"]
        if data.get("schema") not in (STEP2_SCHEMA, SNAPSHOT_SCHEMA) or project not in PORTS or project in inputs:
            raise ValueError("Expected one raw star and one raw cascade snapshot")
        schemes.add(data["schema"])
        inputs[project] = {
            "file": str(path),
            "sha256": hashlib.sha256(blob).hexdigest(),
            "boot_id": data["boot_id"],
            "utc": data["utc"],
            "finished_ns": data["finished_ns"],
        }
        failures.extend(data.get("errors", []))
        mapping = {p: owner for owner, names in expected_ports(project, data["schema"]).items() for p in names}
        if set(data["ports"]) != set(mapping) or set(data["bridges"]) != set(PORTS[project]):
            failures.append(f"{project}: incomplete or unexpected ports/bridges")
        for port, bridge in mapping.items():
            try:
                raw = data["ports"][port]
                if raw["bridge"] != bridge:
                    raise ValueError("Unexpected bridge in snapshot")
                bridge_state = data["bridges"][bridge]
                if raw["port"]["_uuid"] not in bridge_state["ovs"]["ports"]:
                    raise ValueError("Port not in Bridge.ports")
                interface_ids = raw["port"]["interfaces"]
                if interface_ids != raw["interface"]["_uuid"] and interface_ids != [
                    raw["interface"]["_uuid"]
                ]:
                    raise ValueError("Port and Interface UUID links differ")
                config = normalize_port(raw, bridge_state)
                records[port] = config
                failures.extend(f"{port}: {error}" for error in profile_defects(raw, config, rate_mbps))
            except (KeyError, ValueError, TypeError) as error:
                failures.append(f"{port}: {error}")
    if set(inputs) != set(PORTS):
        failures.append("Expected both projects")
    if len(schemes) != 1:
        failures.append("Cannot compare different topology revisions")
    if len({i["boot_id"] for i in inputs.values()}) != 1:
        failures.append("Different VM boot IDs")
    if records:
        reference_port = next(iter(records))
        reference = records[reference_port]
        for port, row in records.items():
            changed = [k for k in reference if reference[k] != row[k]]
            if changed:
                differences[port] = {
                    key: {"reference": reference[key], "actual": row[key]} for key in changed
                }
    else:
        reference_port = None
    return {
        "schema": "goose-qos-compare/v1",
        "inputs": inputs,
        "passed": not failures and not differences,
        "reference_port_for_equality": reference_port,
        "observed_ports": len(records),
        "absolute_profile_failures": failures,
        "differences_from_reference": differences,
        "normalized_ports": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    snapshot_cli = commands.add_parser("snapshot")
    snapshot_cli.add_argument("--project", choices=list(PORTS), required=True)
    compare_cli = commands.add_parser("compare")
    compare_cli.add_argument("snapshots", type=Path, nargs=2)
    compare_cli.add_argument("--rate-mbps", type=int, choices=NPS_RATES, default=100)
    for subcommand in (snapshot_cli, compare_cli):
        subcommand.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = snapshot(args.project) if args.action == "snapshot" else compare(args.snapshots, args.rate_mbps)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if result.get("errors") or result.get("passed") is False:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
