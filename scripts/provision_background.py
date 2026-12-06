#!/usr/bin/env python3
"""Provision the dedicated idle background node in one audited GNS3 project."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import background_node as bg
from nps_cascade_qos import profile_topology, request
from project_isolation import run_guard

GNS = "http://127.0.0.1"
PANEL = "http://127.0.0.1:8089/panel"
ORIGIN = "http://127.0.0.1:3181"
VM = UUID("576c72f8-fc99-422f-a55f-fa07ea5569bf")


def save(path, value):
    with path.open("x", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")


def run(*words):
    return subprocess.check_output(words, text=True, timeout=30).strip()


def provision(project, folder):
    identity = UUID(Path("/sys/class/dmi/id/product_uuid").read_text().strip())
    if VM not in (identity, UUID(bytes_le=identity.bytes)):
        raise ValueError("Select the audited GNS3 VM")
    switch_name, bridge, tap = bg.PORTS[project]
    identifier = bg.node_id(project)
    def api(path, body=None):
        return request(f"{GNS}/v2/projects/{project}"+path, ORIGIN, body)
    def panel(path, body=None):
        return request(f"{PANEL}/{project}"+path, ORIGIN, body)
    # This operation creates the source port that the measurement matrix requires.
    with run_guard(project, folder, gns3=GNS, qos_panel=None) as guard:
        active = panel("/scenario-runs")["run"]
        if active and active["status"] not in {"completed","failed","cancelled"}:
            raise ValueError("A panel scenario is active")
        rows = api("/nodes")
        links = api("/links")
        switch, = [n for n in rows if n["name"]==switch_name and n["node_type"]=="cloud"]
        kc, = [n for n in rows if n["name"]=="kc-01" and n["node_type"]=="docker"]
        switch_id = switch["node_id"]
        if not any({end["node_id"] for end in link["nodes"]}=={switch_id,kc["node_id"]} for link in links):
            raise ValueError("KC is not connected to the expected switch")
        state = panel("/node/"+switch_id)
        if state["bridge"] != bridge:
            raise ValueError("OVS cloud belongs to another bridge")
        meta = api("")
        source = Path(meta["path"]) / meta["filename"]
        document = source.read_bytes()
        if json.loads(document)["project_id"] != project:
            raise ValueError("Unexpected project file")
        (folder/"topology-before.gns3").write_bytes(document)
        hosts = run("docker","image","ls","--no-trunc","--format","{{.Repository}}:{{.Tag}} {{.ID}}")
        tags = dict(line.split() for line in hosts.splitlines())
        if bg.IMAGE_ID not in tags.values() or tags.get(bg.IMAGE,bg.IMAGE_ID)!=bg.IMAGE_ID:
            raise ValueError("Dedicated source image or its installed base has changed")
        if bg.IMAGE not in tags:
            run("docker","image","tag",bg.IMAGE_ID,bg.IMAGE)
        candidates = [n for n in rows if n["node_id"]==identifier or n["name"]==bg.NAME]
        if candidates:
            node, = candidates
            bg.verify_node(project,node)
        else:
            node = api("/nodes", {"node_id":identifier,"name":bg.NAME,"node_type":"docker","compute_id":"local",
                      "x":switch["x"]+160,"y":switch["y"]+170,"symbol":":/symbols/classic/pc.svg",
                      "console_type":"telnet","properties":{"adapters":1,"image":bg.IMAGE,"start_command":bg.IDLE,
                                                           "mac_address":bg.mac_address(project)}})
            bg.verify_node(project,node)
        # The panel registers the persistent TAP in its per-project restore manifest, then maps the Cloud port.
        panel("/node/"+switch_id+"/ovs-port",{"name":tap})
        switch = api("/nodes/"+switch_id)
        port, = [p for p in switch["properties"]["ports_mapping"] if p["interface"]==tap and p["type"]=="tap"]
        ends = {(identifier,0,0),(switch_id,0,port["port_number"])}
        related = [link for link in api("/links") if any(
            e["node_id"]==identifier or (e["node_id"],e["adapter_number"],e["port_number"])==(switch_id,0,port["port_number"])
            for e in link["nodes"])]
        if related:
            link, = related
        else:
            link = api("/links",{"nodes":[{"node_id":n,"adapter_number":a,"port_number":p}
                                                             for n,a,p in sorted(ends)]})
        if {(e["node_id"],e["adapter_number"],e["port_number"]) for e in link["nodes"]}!=ends:
            raise ValueError("The TAP or source node belongs to a different GNS3 link")
        link_id = str(UUID(link["link_id"]))
        node = api("/nodes/"+identifier)
        if node["status"]=="stopped":
            api("/nodes/"+identifier+"/start",{})
        deadline = time.monotonic()+40
        while time.monotonic()<deadline:
            node = api("/nodes/"+identifier)
            if node["status"]=="started" and node["properties"].get("container_id"):
                cid=node["properties"]["container_id"]
                break
            time.sleep(.25)
        else: raise ValueError("Source Docker node did not start")
        bg.verify_node(project,node)
        container, = json.loads(run("docker","inspect",cid))
        if (container["Id"]!=cid or container["Image"]!=bg.IMAGE_ID
                or container["Name"]!="/GNS3."+bg.NAME+"."+project or not container["State"]["Running"]):
            raise ValueError("GNS3 and Docker identities differ")
        mac=run("docker","exec",cid,"cat","/sys/class/net/eth0/address")
        jobs=run("docker","top",cid,"-eo","pid,args")
        if mac!=bg.mac_address(project) or "sleep infinity" not in jobs or " --config " in jobs:
            raise ValueError(f"{bg.NAME}: expected a dedicated idle node, found {mac}, {jobs}")
        report=profile_topology(project,api("/nodes"),panel,100,apply=True,require_background=True)
        save(folder/"qos.json",report)
        ready=guard.checkpoint("ready")
        if cid not in ready["running_containers"]:
            raise ValueError("Isolation guard did not account for the background source")
        (folder/"topology-after.gns3").write_bytes(source.read_bytes())
        result={"project":project,"node":identifier,"link":link_id,"image":bg.IMAGE_ID,"container":cid,
                "mac":mac,"bridge":bridge,"tap":tap,"gns3_switch_node":switch_id,
                "gns3_switch_port":port["port_number"],"command":jobs,"guard_passed":ready["passed"],
                "working_ports":sorted(t for data in report.values() for t in data["normalized"]),
                "topology_sha256":hashlib.sha256(source.read_bytes()).hexdigest()}
        save(folder/"provision.json",result)
        return result


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--project",choices=list(bg.PORTS),required=True)
    cli.add_argument("--out",type=Path,required=True)
    args=cli.parse_args()
    print(json.dumps(provision(args.project,args.out),indent=2))
