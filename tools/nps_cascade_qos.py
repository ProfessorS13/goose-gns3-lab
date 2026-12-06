"""Apply or verify a shared NPS egress profile on the audited star or veth cascade."""

import argparse
import json
from pathlib import Path
import subprocess
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID

from ovs_profiles import (CASCADE as PROJECT, LEGACY_PCP as PCP, NPS_RATES, NPS_SWITCHES, STAR,
                          legacy_nps_egress_profile as port_profile, nps_egress_profile)

PEERS = {"OVS": {"uso-01", "uso-02"}, "OVS-far": {"kc-01", "uso-03"}}
STAR_PEERS = {"OVS": {"kc-01", "uso-01", "uso-02", "uso-03"}}
WORKING = {project: {name: (bridge, set(taps)) for name, (bridge, taps) in switches.items()}
           for project, switches in NPS_SWITCHES.items()}


def request(url, origin, body=None):
    request = Request(url, headers={"Content-Type": "application/json", "Origin": origin},
                      data=None if body is None else json.dumps(body).encode())
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=90) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except HTTPError as error:
        raise ValueError(f"{request.get_method()} {url}: {error.code} "
                         + error.read(2048).decode(errors="replace")) from error


def linked_ports(switch, expected):
    selected = {}
    for row in switch["port_inventory"]:
        matches = [peer["name"] for peer in row["peers"] if peer["name"] in expected]
        if not matches:
            continue
        if len(row["peers"]) != 1 or matches[0] in selected.values() or row["name"] not in switch["initial"]["ports"]:
            raise ValueError(f"{switch['title']}: ambiguous peer on {row['name']}")
        selected[row["name"]] = matches[0]
    if set(selected.values()) != expected:
        raise ValueError(f"{switch['title']}: cascade links differ; found {selected}")
    return selected


def verify_port(status, rate_mbps):
    if not status or not status.get("verified"):
        raise ValueError(f"unverified egress: {(status or {}).get('drift', ['no managed ETS profile'])}")
    desired = port_profile(None, rate_mbps)
    expected = {"rate_bps": rate_mbps * 1_000_000, "ceil_bps": rate_mbps * 1_000_000,
                "strict_bands": desired["strict_bands"], "ets_quanta_bytes": desired["ets_quanta_bytes"],
                "ovs_priority_tags": "always", "classifier_queues": {k: desired[k] for k in (
                    "pcp_to_queue", "default_queue", "untagged_goose_queue", "tagged_goose_queue")}}
    for key, value in expected.items():
        if status["effective"].get(key, {}).get("value") != value:
            raise ValueError(f"{key}: expected {value}, observed {status['effective'].get(key)}")
    queues = status["queues"]
    if [(q["id"], q["kind"], q["limit_bytes"]) for q in queues] != [
            (i, "bfifo", leaf["limit"]) for i, leaf in enumerate(desired["queue_limits"])]:
        raise ValueError("Historical FIFO configuration differs")


def normalized_readback(name, status, ovs_port, desired):
    s = status.get("effective", {})
    rate = desired["limit_kbps"] * 1000
    expected = {"rate_bps": rate, "ceil_bps": rate, "htb_burst_bytes": desired["htb"]["burst_bytes"],
                "htb_cburst_bytes": desired["htb"]["cburst_bytes"], "ets_quanta_bytes": desired["ets_quanta_bytes"],
                "strict_bands": desired["strict_bands"],
                "classifier_queues": {k: desired[k] for k in ("pcp_to_queue", "default_queue",
                                                              "untagged_goose_queue", "tagged_goose_queue")}}
    if not status.get("verified") or any(s.get(k, {}).get("value") != v for k, v in expected.items()):
        raise ValueError(f"{name}: Linux scheduler/classifier readback differs: {status.get('drift')}; {s}")
    kernel = status["kernel"]
    prefs = sorted({f["pref"] for f in kernel["filters"]})
    leaves = sorted((q["id"], q["kind"], q["limit_bytes"]) for q in status["queues"])
    kinds = sorted(q["kind"] for q in kernel["qdiscs"])
    offloads = {k: v.get("enabled") for k, v in kernel["offload"].items()}
    if (prefs != [*range(10, 18), 30] or kinds != sorted(["htb", "ets"] + ["bfifo"] * 4)
            or leaves != [(i, "bfifo", leaf["limit"]) for i, leaf in enumerate(desired["queue_limits"])]
            or any(offloads.get(k) is not False for k in ("rx", "tx", "gro", "tso", "gso"))
            or ovs_port["qos"] != [] or ovs_port["other_config"].get("priority-tags") != "always"):
        raise ValueError(f"{name}: qdisc/filter/offload or OVSDB profile differs")
    link, = json.loads(subprocess.check_output(["ip", "-j", "-d", "link", "show", "dev", name], text=True, timeout=6))
    expected_kind = "veth" if name in {"tap-nps-near", "tap-nps-far"} else "tun"
    if link["linkinfo"]["info_kind"] != expected_kind or (expected_kind == "tun" and
            int((Path("/sys/class/net") / name / "tun_flags").read_text(), 0) & 3 != 2):
        raise ValueError(f"{name}: expected an operational {expected_kind} interface")
    return {"verified": True, "interface_kind": "veth" if expected_kind == "veth" else "tap",
            "ovs_qos": ovs_port["qos"], "priority_tags": ovs_port["other_config"]["priority-tags"],
            "htb": kernel["classes"], "qdiscs": kinds, "classifier_preferences": prefs,
            "pcp_to_queue": desired["pcp_to_queue"], "default_queue": desired["default_queue"],
            "quanta": desired["ets_quanta_bytes"], "leaves": leaves, "offload": kernel["offload"]}


def profile_topology(project, nodes, panel, rate_mbps, apply=False, *, legacy=False, require_background=False):
    import background_node as bg
    project = str(project)
    if project not in WORKING or (legacy and project != PROJECT) or (not legacy and rate_mbps not in NPS_RATES):
        raise ValueError("Select an NPS star or cascade profile, or the historical cascade.")
    make_profile = port_profile if legacy else nps_egress_profile
    peers = {name: set(ports) for name, ports in (STAR_PEERS if project == STAR else PEERS).items()}
    if project == PROJECT:
        visual_hub = any(node["name"] == "Hub-transit" and node["node_type"] == "ethernet_hub" for node in nodes)
        for name, other in (("OVS", "OVS-far"), ("OVS-far", "OVS")):
            peers[name].add("Hub-transit" if visual_hub else other)
    working = {name: (bridge, set(ports)) for name, (bridge, ports) in WORKING[project].items()}
    candidates = [node for node in nodes if node["name"] == bg.NAME or node["node_id"] == bg.node_id(project)]
    if require_background or (not legacy and (apply or candidates)):
        if len(candidates) != 1:
            raise ValueError("Expected one dedicated background source in the selected project")
        bg.verify_node(project, candidates[0])
        switch, bridge, tap = bg.PORTS[project]
        peers[switch].add(bg.NAME)
        working[switch][1].add(tap)
    switches = {node["name"]: node["node_id"] for node in nodes
                if node["node_type"] == "cloud" and node["name"] in peers}
    if switches.keys() != peers.keys():
        raise ValueError(f"Expected OVS nodes {sorted(peers)}")
    plan = {}
    for name, identifier in switches.items():
        path = "/node/" + identifier
        switch = panel(path)
        selected = linked_ports(switch, peers[name])
        if not legacy and (switch["bridge"], set(selected)) != working[name]:
            raise ValueError(f"{name}: unexpected bridge or linked ports: {selected}")
        initial = panel(path + "/qos")
        if not set(selected).issubset(initial["ports"]):
            raise ValueError(f"{name}: linked ports are not eligible for QoS")
        if apply and legacy:
            for tap in selected:
                body = {"config": dict(make_profile(tap, rate_mbps), offload_profile=None),
                        "port": tap, "revision": initial["revision"]}
                panel(path + "/qos", {**body, "preview": True})
        plan[name] = (path, selected)

    if apply and not legacy:
        project_body = {"profile_id": f"nps-{rate_mbps}"}
        preview = panel("/project-qos", {**project_body, "preview": True})
        if not preview.get("token"):
            raise ValueError("Project preview did not issue an apply token")
        result = panel("/project-qos", {**project_body, "preview": False, "token": preview["token"]})
        if not result.get("applied") or not result.get("preflight", {}).get("passed"):
            raise ValueError(f"Project apply did not verify every required port: {result}")

    report = {}
    for name, (path, selected) in plan.items():
        switch = panel(path)
        if linked_ports(switch, peers[name]) != selected:
            raise ValueError(f"{name}: links changed during preflight")
        if apply and legacy:
            for tap in selected:
                qos = panel(path + "/qos")
                body = {"config": dict(make_profile(tap, rate_mbps), offload_profile=None),
                        "port": tap, "revision": qos["revision"]}
                preview = panel(path + "/qos", {**body, "preview": True})
                if preview["diff"]:
                    panel(path + "/qos", {**body, "state_revision": preview["state_revision"]})
            # Releasing measurement mode restores its original priority-tags.
            switch = panel(path)
            initial = switch["initial"]
            ports = {tap: ({**settings, "priority_tags": "always"} if tap in selected else settings)
                     for tap, settings in initial["ports"].items()}
            if initial["ports"] != ports:
                panel(path + "/ovs", {"config": {**initial, "ports": ports}, "revision": switch["ovs_revision"]})
        current = panel(path + "/qos")
        report[name] = {"bridge": switch["bridge"], "ports": selected, "qos": current}
        if not legacy:
            from lab_ovs import rows
            ovs_ports = {p["name"]: p for p in rows("Port", ("name", "qos", "other_config"), sorted(selected))}
            report[name]["normalized"] = {}
        for tap in selected:
            try:
                status = current.get("port_status", {}).get(tap)
                if legacy:
                    verify_port(status, rate_mbps)
                else:
                    report[name]["normalized"][tap] = normalized_readback(
                        tap, status or {}, ovs_ports[tap], make_profile(tap, rate_mbps))
            except ValueError as error:
                raise ValueError(f"{name}/{tap} ({selected[tap]}): {error}") from error
    return report


def profile_cascade(nodes, panel, rate_mbps, apply):
    """Historical API for reproducing the pre-normalization cascade profile."""
    return profile_topology(PROJECT, nodes, panel, rate_mbps, apply, legacy=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=UUID, default=UUID(PROJECT))
    parser.add_argument("--gns", default="http://127.0.0.1")
    parser.add_argument("--panel", default="http://127.0.0.1:8089")
    parser.add_argument("--origin", default="http://127.0.0.1:3181")
    parser.add_argument("--rate-mbps", type=int, choices=(10, 100), default=100)
    parser.add_argument("--apply", action="store_true", help="Apply the profile before verification")
    parser.add_argument("--legacy", action="store_true", help="Use the historical cascade-only profile")
    args = parser.parse_args()
    nodes = request(f"{args.gns}/v2/projects/{args.project}/nodes", args.origin)

    def panel(path, body=None):
        return request(f"{args.panel}/panel/{args.project}{path}", args.origin, body)

    print(json.dumps({"project": str(args.project), "rate_mbps": args.rate_mbps,
                      "switches": profile_topology(args.project, nodes, panel, args.rate_mbps, args.apply,
                                                   legacy=args.legacy)}, indent=2))


if __name__ == "__main__":
    main()
