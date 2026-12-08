"""Use the panel's project matrix as the QoS admission check for NPS runs."""
import json
from urllib.request import Request, urlopen

from background_node import PORTS


PANEL = "http://127.0.0.1:8089"
ORIGIN = "http://127.0.0.1:3181"


def read_matrix(project, panel=PANEL, origin=ORIGIN):
    project = str(project)
    if project not in PORTS:
        return None
    address = f"{panel.rstrip('/')}/panel/{project}/project-qos"
    with urlopen(Request(address, headers={"Origin": origin}), timeout=45) as response:
        matrix = json.load(response)
    if (not isinstance(matrix, dict) or matrix.get("project_id") != project
            or "revision" not in matrix or not isinstance(matrix.get("preflight"), dict)):
        raise ValueError("Панель вернула неполную матрицу QoS или данные другого проекта.")
    gate = matrix["preflight"]
    if (type(gate.get("passed")) is not bool or not isinstance(gate.get("violations"), list)
            or not all(isinstance(item, str) for item in gate["violations"])
            or gate["passed"] != (not gate["violations"])):
        raise ValueError("Панель вернула противоречивый результат проверки QoS.")
    if gate["passed"]:
        from ovs_profiles import nps_project_ports
        expected = {(bridge, port) for bridge, ports in nps_project_ports(project).items() for port in ports}
        ports = matrix.get("ports")
        if (not matrix["revision"] or not isinstance(ports, list) or len(ports) != len(expected)
                or not all(isinstance(row, dict) for row in ports)
                or {(row.get("bridge"), row.get("port")) for row in ports} != expected):
            raise ValueError("Предстартовая матрица QoS не охватывает все рабочие выходы проекта.")
    return matrix


def require_matrix(project, panel=PANEL, origin=ORIGIN, *, evidence=None):
    try:
        matrix = read_matrix(project, panel, origin)
    except (OSError, ValueError) as error:
        if evidence is not None:
            evidence.write_text(json.dumps({"project_id": str(project), "error": str(error)},
                                           ensure_ascii=False, indent=2), encoding="utf-8")
        raise ValueError(f"Предстартовая проверка QoS недоступна: {error}") from error
    if matrix is None:
        return
    if evidence is not None:
        evidence.write_text(json.dumps(matrix, ensure_ascii=False, indent=2), encoding="utf-8")
    if not matrix["preflight"]["passed"]:
        raise ValueError("Предстартовая проверка QoS: " + " | ".join(matrix["preflight"]["violations"]))
