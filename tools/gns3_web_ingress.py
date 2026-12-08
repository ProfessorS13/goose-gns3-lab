"""Same-origin GOOSE Lab endpoints for the bundled GNS3 2.2.61 web application."""

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from yarl import URL

from gns3server.config import Config
from gns3server.web.route import Route


_PATH = re.compile(r"/goose-lab/(?:panel|redundancy)/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]*\Z")
_MAX_COMMAND_BYTES = 1024 * 1024
_RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Content-Encoding", "Content-Disposition",
                     "Content-Range", "Accept-Ranges", "Cache-Control", "ETag", "Last-Modified",
                     "Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options")


def register_goose_lab(app):
    settings = json.loads(Path(__file__).with_name("goose_lab_ingress.json").read_text(encoding="utf-8"))
    origin = settings["origin"]
    public = urlsplit(origin)
    port = settings["port"]
    if (public.scheme not in {"http", "https"} or not public.hostname or public.username is not None
            or public.password is not None or origin != f"{public.scheme}://{public.netloc}"
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("Invalid GOOSE Lab ingress settings")
    upstream = f"http://127.0.0.1:{port}"

    async def proxy(request):
        hosts = request.headers.getall("Host", [])
        origins = request.headers.getall("Origin", [])
        if hosts != [public.netloc] or origins not in ([], [origin]) or (request.method == "POST" and not origins):
            raise web.HTTPForbidden(text="Источник запроса запрещён.")
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            raise web.HTTPForbidden(text="Источник запроса запрещён.")
        path = request.rel_url.raw_path
        if ((path != "/api/live-contract" and not _PATH.fullmatch(path)) or path.endswith("console/ws")
                or any(part in {".", ".."} for part in path.split("/"))):
            raise web.HTTPBadRequest(text="Недопустимый путь.")

        auth = Route.authenticate(request, path, Config.instance().get_section_config("Server"))
        if auth is not None:
            return auth

        # Only the fixed panel service receives the request. Never pass browser credentials.
        headers = {"Accept-Encoding": "identity"}
        if origins:
            headers["Origin"] = origin
        if request.method == "GET" and "Range" in request.headers:
            headers["Range"] = request.headers["Range"]
        body = None
        if request.method == "POST":
            if request.content_type != "application/json" or "Content-Encoding" in request.headers:
                raise web.HTTPUnsupportedMediaType(text="Требуется application/json.")
            if (request.content_length or 0) > _MAX_COMMAND_BYTES:
                raise web.HTTPRequestEntityTooLarge(max_size=_MAX_COMMAND_BYTES, actual_size=request.content_length)
            body = bytearray()
            async for chunk in request.content.iter_chunked(65536):
                if len(body) + len(chunk) > _MAX_COMMAND_BYTES:
                    raise web.HTTPRequestEntityTooLarge(max_size=_MAX_COMMAND_BYTES, actual_size=len(body) + len(chunk))
                body.extend(chunk)
            headers["Content-Type"] = "application/json"
            if (path.startswith("/goose-lab/redundancy/")
                    and request.headers.getall("X-GOOSE-Action", []) == ["1"]):
                headers["X-GOOSE-Action"] = "1"

        target = path.removeprefix("/goose-lab") if path.startswith("/goose-lab/panel/") else path
        if request.rel_url.raw_query_string:
            target += "?" + request.rel_url.raw_query_string
        downstream = None
        try:
            async with session.request(request.method, URL(upstream + target, encoded=True), headers=headers,
                                       data=body, allow_redirects=False) as response:
                forwarded = {name: response.headers[name] for name in _RESPONSE_HEADERS if name in response.headers}
                downstream = web.StreamResponse(status=response.status, headers=forwarded)
                await downstream.prepare(request)
                async for chunk in response.content.iter_chunked(64 * 1024):
                    await downstream.write(chunk)
                await downstream.write_eof()
                return downstream
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            if downstream is not None and downstream.prepared:
                # A truncated archive must reach the client as an interrupted transfer.
                if request.transport is not None:
                    request.transport.close()
                raise
            if isinstance(error, asyncio.TimeoutError):
                raise web.HTTPGatewayTimeout(text="Истекло время ожидания панели GOOSE Lab.") from error
            raise web.HTTPBadGateway(text="Служба панели GOOSE Lab недоступна.") from error

    session = None

    async def client_session(_app):
        nonlocal session
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=180)
        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar(),
                                         auto_decompress=False, trust_env=False) as session:
            yield

    app.cleanup_ctx.append(client_session)
    app.router.add_get("/api/live-contract", proxy, allow_head=False)
    for group in ("panel", "redundancy"):
        route = f"/goose-lab/{group}/{{tail:.*}}"
        app.router.add_get(route, proxy, allow_head=False)
        app.router.add_post(route, proxy)
