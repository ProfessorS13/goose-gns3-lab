"""Read-only inventory of projects served by the configured GNS3 controller."""
import json
from uuid import UUID

from live_link import drawing_request


def redundancy_projects(root):
    path = root / "configs" / "redundancy-web.json"
    if not path.exists():
        return {}
    workers = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(workers, dict) or set(workers) - {"prp", "hsr"}:
        raise ValueError(f"Unknown redundancy worker in {path}")
    result = {kind: str(UUID(project)) for kind, project in workers.items()}
    if len(set(result.values())) != len(result):
        raise ValueError(f"Duplicate redundancy project in {path}")
    return result


def project_catalog(gns3, panels, workers, can_activate):
    modes = {project: kind for kind, project in workers.items()}
    projects = []
    for row in drawing_request(f"{gns3}/v2/projects", "GET"):
        project = str(UUID(row["project_id"]))
        mode = modes.get(project, "ovs" if project in panels else "generic")
        projects.append({
            "project_id": project, "name": row["name"], "status": row["status"],
            "mode": mode, "can_activate": can_activate and mode == "generic",
        })
    return {"projects": sorted(projects, key=lambda row: (row["name"].casefold(), row["project_id"]))}


def fields(row, keys):
    return {key: row[key] for key in keys if key in row}


def project_topology(gns3, identifier):
    project = str(UUID(identifier))
    prefix = f"{gns3}/v2/projects/{project}"
    # Some GNS3 nodes carry container environment or console credentials in properties.
    # Only network inventory fields belong in the read-only inspector.
    nodes = []
    for row in drawing_request(prefix + "/nodes", "GET"):
        node = fields(row, ("node_id", "name", "node_type", "status", "compute_id", "x", "y"))
        node["ports"] = [fields(port, ("adapter_number", "port_number", "name", "short_name", "link_type"))
                         for port in row.get("ports", [])]
        props = row.get("properties") or {}
        node["properties"] = fields(props, ("image", "adapters", "adapter_type", "port_segment_size"))
        if "ports_mapping" in props:
            node["properties"]["ports_mapping"] = [
                fields(port, ("name", "type", "interface", "port_number", "vlan"))
                for port in props["ports_mapping"]
            ]
        nodes.append(node)
    links = []
    for row in drawing_request(prefix + "/links", "GET"):
        link = fields(row, ("link_id", "link_type", "suspend", "capturing"))
        link["nodes"] = [fields(end, ("node_id", "adapter_number", "port_number"))
                         for end in row["nodes"]]
        links.append(link)
    return {"project_id": project, "nodes": nodes, "links": links}
