"""Controller project inventory and operator-requested project transitions."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
from urllib.request import Request, urlopen
from uuid import UUID

from live_link import drawing_request
from project_isolation import _containers


class CatalogConflict(ValueError):
    """The controller no longer permits the requested transition."""


def _iso_time(nanoseconds):
    return datetime.fromtimestamp(nanoseconds / 10**9, timezone.utc).isoformat()


def _last_run(state, project):
    folder = Path(state) / project
    latest = 0
    for pattern in ("scenario-runs/*/status.json", "live-runs/*/job.json"):
        for path in folder.glob(pattern):
            entry = json.loads(path.read_bytes())
            at = entry.get("started_ns")
            if entry.get("project") == project and type(at) is int:
                latest = max(at, latest)
    history = folder / "history/runs.sqlite3"
    if history.is_file():
        with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            at, = db.execute("SELECT MAX(started_ns) FROM runs").fetchone()
            if type(at) is int:
                latest = max(at, latest)
    return _iso_time(latest) if latest > 0 else None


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


def project_catalog(gns3, panels, workers, can_activate, state=None):
    modes = {project: kind for kind, project in workers.items()}
    projects = []
    try:
        counts = Counter(row["name"].rsplit(".", 1)[-1] for row in _containers()
                         if row["name"].startswith("GNS3."))
    except (OSError, ValueError, subprocess.SubprocessError):
        counts = None
    for row in drawing_request(f"{gns3}/v2/projects", "GET"):
        project = str(UUID(row["project_id"]))
        mode = modes.get(project, "ovs" if project in panels else "generic")
        unavailable = {}
        running_nodes = None
        if row["status"] == "closed":
            running_nodes = 0
        elif row["status"] == "opened":
            try:
                nodes = drawing_request(f"{gns3}/v2/projects/{project}/nodes", "GET")
                running_nodes = sum(n["status"] == "started" for n in nodes)
            except (OSError, ValueError, KeyError):
                unavailable["running_nodes"] = "Контроллер не выдал состояние узлов."
        else:
            unavailable["running_nodes"] = "Состояние проекта меняется."
        if counts is None:
            unavailable["running_containers"] = "Docker не выдал список работающих контейнеров."
        modified = None
        filename = row.get("filename") or ""
        if row.get("path") and filename == Path(filename).name and filename.endswith(".gns3"):
            try:
                modified = _iso_time((Path(row["path"]) / filename).stat().st_mtime_ns)
            except (OSError, ValueError, OverflowError):
                pass
        if modified is None:
            unavailable["modified_at"] = "Нет времени изменения файла проекта на контроллере."
        try:
            last_run = _last_run(state, project) if state else None
            if last_run is None:
                unavailable["last_run_at"] = "В истории панели нет времени запуска испытания."
        except (OSError, ValueError, TypeError, sqlite3.Error, OverflowError):
            last_run = None
            unavailable["last_run_at"] = "Не удалось прочитать время запуска из истории панели."
        projects.append({
            "project_id": project, "name": row["name"], "status": row["status"],
            "mode": mode, "can_activate": can_activate and mode == "generic", "scenario_runtime": project in panels,
            "running_nodes": running_nodes, "running_containers": counts[project] if counts is not None else None,
            "modified_at": modified, "last_run_at": last_run, "unavailable": unavailable,
        })
    return {"projects": sorted(projects, key=lambda row: (row["name"].casefold(), row["project_id"]))}


def project_action(gns3, project_id, action, body):
    """Apply one confirmed action under the caller's admission lock and read back its result."""
    project = str(UUID(project_id))
    if action not in ("open", "close", "delete") or not isinstance(body, dict):
        raise ValueError("Недопустимое действие или тело запроса.")
    if set(body) != ({"name"} if action == "delete" else set()):
        raise ValueError("Проверьте поля подтверждения действия.")
    base = gns3.rstrip("/") + "/v2/projects"
    rows = drawing_request(base, "GET")
    current = next((p for p in rows if p["project_id"] == project), None)
    if not current:
        raise LookupError("Проект не найден.")
    if action == "delete" and body["name"] != current["name"]:
        raise ValueError("Имя подтверждения должно точно совпадать с именем проекта.")
    if current["status"] not in ("closed","opened"):
        raise CatalogConflict("Состояние проекта меняется. Обновите список.")
    if action == "open":
        foreign = [p["name"] for p in rows if p["project_id"] != project and p["status"] != "closed"]
        if foreign:
            raise CatalogConflict("Сначала закройте другой проект: " + ", ".join(foreign))

    desired = {"open":"opened","close":"closed","delete":"deleted"}[action]
    if current["status"] != desired:
        url = f"{base}/{project}"
        request = (Request(url, method="DELETE") if action == "delete" else
                   Request(url + "/" + action, data=b"{}", method="POST", headers={"Content-Type":"application/json"}))
        with urlopen(request, timeout=100) as response:
            if response.status not in (200, 201, 204):
                raise CatalogConflict("Контроллер не подтвердил действие.")
        final = drawing_request(base, "GET")
        row = next((r for r in final if r["project_id"] == project), None)
        if ("deleted" if row is None else row["status"]) != desired:
            raise CatalogConflict("Контрольное чтение не подтвердило результат. Обновите список.")
        if action == "open" and any(r["project_id"] != project and r["status"] != "closed" for r in final):
            raise CatalogConflict("При открытии изменилось состояние другого проекта. Обновите список.")
    return {"project_id":project, "name":current["name"], "status":desired}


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
