"""Serve PRP and HSR controls inside the GNS3 Web origin."""

from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import json
import re
import shutil
from urllib.parse import urlsplit


PREFIX = "/goose-lab/redundancy/"
PORTS = {"prp": 8091, "hsr": 8092}
ASSETS = {"": ("index.html", "text/html; charset=utf-8"),
          "app.js": ("app.js", "text/javascript; charset=utf-8"),
          "app.css": ("app.css", "text/css; charset=utf-8")}
POLICY = "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'; form-action 'self'"


@contextmanager
def worker(kind, method, path, *, body=None):
    port = PORTS[kind]
    headers = {"Host": f"127.0.0.1:{port}"}
    if method == "POST":
        headers.update({"Origin": f"http://127.0.0.1:{port}", "X-GOOSE-Action": "1",
                        "Content-Type": "application/json"})
    connection = HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, path, body=body, headers=headers)
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def verified_state(kind, project):
    with worker(kind, "GET", f"/api/{kind}/state") as response:
        if response.status != 200:
            raise ValueError("Служба испытаний не подтвердила состояние.")
        state = json.load(response)
    profile = state.get("project")
    url = profile.get("url") if isinstance(profile, dict) else profile
    if not isinstance(url, str) or not re.fullmatch(
            "/static/web-ui/server/[^/]+/project/" + re.escape(project), urlsplit(url).path):
        raise ValueError("Служба испытаний привязана к другой схеме GNS3.")
    return state


def send_file(handler, status, media, size, source, disposition=None):
    handler.send_response(status)
    handler.send_header("Content-Type", media)
    handler.send_header("Content-Length", str(size))
    handler.send_header("Content-Security-Policy", POLICY)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Cache-Control", "no-store")
    if disposition:
        handler.send_header("Content-Disposition", disposition)
    handler.end_headers()
    try:
        shutil.copyfileobj(source, handler.wfile, length=64 * 1024)
    except (OSError, HTTPException):
        # Headers have already been sent. A short download must stay incomplete.
        handler.close_connection = True


def serve_redundancy(handler, root, origin, projects):
    """Return whether this path belongs to the embedded UI. projects maps mode to UUID."""
    path = urlsplit(handler.path).path
    if not path.startswith(PREFIX):
        return False
    kind, separator, remainder = path[len(PREFIX):].partition("/")
    project, slash, route = remainder.partition("/")
    if not separator or not slash or kind not in PORTS or projects.get(kind) != project:
        handler.reply(404, {"error": "Для этой схемы не настроена выбранная служба испытаний."})
        return True

    method = handler.command
    request_origin = handler.headers.get("Origin")
    if ((request_origin is not None and request_origin != origin)
            or handler.headers.get("Sec-Fetch-Site") == "cross-site"
            or (method == "POST" and (request_origin != origin or handler.headers.get("X-GOOSE-Action") != "1"))):
        handler.reply(403, {"error": "Источник запроса запрещён."})
        return True

    if method == "GET" and route in ASSETS:
        name, media = ASSETS[route]
        folder = "prp-panel" if route == "app.css" else kind + "-panel"
        file = root / "assets" / folder / name
        try:
            with file.open("rb") as source:
                send_file(handler, 200, media, file.stat().st_size, source)
        except OSError:
            handler.reply(503, {"error": "Файлы интерфейса испытаний недоступны."})
        return True

    api = f"api/{kind}/"
    read_state = method == "GET" and route == api + "state"
    download = method == "GET" and (
        (kind == "prp" and route == api + "scenario")
        or re.fullmatch(api + r"runs/[0-9a-f]{32}/archive", route))
    action = method == "POST" and (route == api + "runs" or re.fullmatch(api + r"runs/[0-9a-f]{32}/stop", route))
    if not (read_state or download or action):
        handler.reply(404, {"error": "Маршрут испытаний не найден."})
        return True

    body = None
    if action:
        size = handler.headers.get("Content-Length", "")
        if (handler.headers.get_content_type() != "application/json" or not re.fullmatch(r"[1-9][0-9]{0,2}", size)
                or int(size) > 512 or handler.headers.get("Transfer-Encoding")):
            handler.reply(400, {"error": "Некорректные параметры запроса."})
            return True
        body = handler.rfile.read(int(size))

    try:
        state = verified_state(kind, project)
        if read_state:
            handler.reply(200, state)
            return True
        with worker(kind, method, "/" + route, body=body) as response:
            size = response.getheader("Content-Length")
            if not size or not re.fullmatch(r"[0-9]+", size):
                raise ValueError("Служба испытаний вернула неполный ответ.")
            if response.status >= 400 and response.headers.get_content_type() != "application/json":
                handler.reply(response.status, {"error": f"Служба испытаний вернула HTTP {response.status}."})
            else:
                send_file(handler, response.status, response.getheader("Content-Type"), int(size), response,
                          response.getheader("Content-Disposition"))
    except (OSError, HTTPException, ValueError, AttributeError) as error:
        handler.reply(503, {"error": f"Служба {kind.upper()} недоступна. {error}"})
    return True
