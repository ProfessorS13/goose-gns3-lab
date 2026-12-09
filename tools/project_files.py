"""Transfer portable GNS3 project files through the controller's closed-project importer."""
import base64
import binascii
from contextlib import contextmanager
import hashlib
from http.client import HTTPException
import io
import json
from pathlib import PurePosixPath
import shutil
import stat
import tempfile
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4
import zipfile


CHUNK_BYTES = 384 * 1024  # Encoded chunks fit the existing 1 MiB JSON ingress.
MAX_UPLOAD = 256 * 1024**2
MAX_EXPANDED = 2 * 1024**3
MAX_TOPOLOGY = 16 * 1024**2


class ImportUnconfirmed(OSError):
    """The controller may have already created the project with this UUID."""


def closed_receipt(row, ident):
    if not isinstance(row, dict) or row.get("project_id") != ident or row.get("status") != "closed" or not row.get("name"):
        raise ImportUnconfirmed(f"Контроллер не подтвердил закрытое состояние проекта {ident}.")
    return {k: row[k] for k in ("project_id", "name", "status")}


def confirm_import(gns3, ident):
    try:
        with urlopen(Request(f"{gns3}/v2/projects/{ident}", method="GET"), timeout=15) as response:
            return closed_receipt(json.load(response), ident)
    except (OSError, HTTPException, ValueError) as exc:
        raise ImportUnconfirmed(f"Результат импорта {ident} пока не подтверждён контроллером.") from exc


def topology_bytes(source):
    raw = source.read(MAX_TOPOLOGY + 1)
    if len(raw) > MAX_TOPOLOGY:
        raise ValueError("Файл топологии превышает 16 МиБ.")
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError("Ожидается объект топологии GNS3.")
    name = doc.get("name")
    if (not isinstance(name, str) or not name.strip() or name in (".", "..") or
            any(char in '/\\:' or ord(char) < 32 for char in name)):
        raise ValueError("Недопустимое имя проекта GNS3.")
    UUID(str(doc.get("project_id")))
    topology = doc.get("topology")
    if not isinstance(topology, dict) or not all(isinstance(topology.get(k), list) for k in ("nodes", "links")):
        raise ValueError("В документе GNS3 отсутствуют списки узлов или линий.")
    return raw


def check_archive(source):
    try:
        with zipfile.ZipFile(source) as bundle:
            entries = bundle.infolist()
            if len(entries) > 65536 or sum(e.file_size for e in entries) > MAX_EXPANDED:
                raise ValueError("Превышен размер распакованного проекта.")
            names = set()
            for item in entries:
                name = item.filename.rstrip("/")
                path = PurePosixPath(name)
                kind = stat.S_IFMT(item.external_attr >> 16)
                if (not name or name in names or "\\" in name or ":" in name or path.is_absolute()
                        or any(p in ("", ".", "..") for p in name.split("/"))
                        or any(ord(c) < 32 for c in name) or item.flag_bits & 1
                        or kind not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise ValueError("Архив содержит недопустимый путь или тип файла.")
                names.add(name)
            with bundle.open("project.gns3") as project:
                topology_bytes(project)
            if bundle.testzip() is not None:
                raise ValueError("Нарушена контрольная сумма архива.")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError("Требуется архив GNS3 с файлом project.gns3.") from exc
    finally:
        source.seek(0)


def publish_import(gns3, source, kind, ident):
    # GNS3 2.2 imports a new UUID via load_project(load=False), with both auto flags off.
    with tempfile.TemporaryFile() as wrapped:
        source.seek(0)
        if kind == "json":
            with zipfile.ZipFile(wrapped, "w", zipfile.ZIP_DEFLATED) as bundle:
                bundle.writestr("project.gns3", topology_bytes(source))
            source = wrapped
        else:
            check_archive(source)
        size = source.seek(0, 2)
        source.seek(0)
        request = Request(f"{gns3}/v2/projects/{ident}/import", method="POST", data=source,
                          headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)})
        try:
            with urlopen(request, timeout=180) as response:
                return closed_receipt(json.load(response), ident)
        except HTTPError as exc:
            if 400 <= exc.code < 500:
                raise
        except (OSError, HTTPException, ValueError):
            pass
        return confirm_import(gns3, ident)


class ProjectUploads:
    """Keep ordered chunks outside the project tree. A repeated last chunk returns its receipt."""

    def __init__(self):
        self.items = {}
        self.lock = Lock()

    def receive(self, gns3, body):
        if set(body) != {"upload_id", "format", "offset", "total", "data"}:
            raise ValueError("Некорректные поля части импорта.")
        token = str(UUID(str(body["upload_id"])))
        offset, total, kind = body["offset"], body["total"], body["format"]
        if (type(total) is not int or type(offset) is not int or not 0 <= offset < total <= MAX_UPLOAD
                or kind not in ("json", "archive") or not isinstance(body["data"], str)):
            raise ValueError("Недопустимый размер файла, формат или смещение импорта (до 256 МиБ).")
        try:
            payload = base64.b64decode(body["data"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Неверная кодировка части файла.") from exc
        if not 0 < len(payload) <= min(CHUNK_BYTES, total - offset):
            raise ValueError("Недопустимая длина части файла.")

        with self.lock:
            now = time.monotonic()
            for key, row in list(self.items.items()):
                if now - row["time"] > 1800:
                    if row["file"] is not None:
                        row["file"].close()
                    del self.items[key]
            if token not in self.items:
                if offset or sum(row["file"] is not None for row in self.items.values()) >= 4:
                    raise ValueError("Загрузка не начата или заняты все четыре слота импорта.")
                self.items[token] = dict(file=tempfile.TemporaryFile(), offset=0, total=total, format=kind,
                                         project_id=str(uuid4()), time=now)
            row = self.items[token]
            if (total, kind) != (row["total"], row["format"]):
                raise ValueError("Параметры загрузки изменились.")
            if "last_digest" in row:
                if (offset, hashlib.sha256(payload).digest()) != (row["last_offset"], row["last_digest"]):
                    raise ValueError("Эта загрузка уже завершена.")
                if "result" not in row:
                    row["result"] = {"offset":total, "complete":True, "project":confirm_import(gns3, row["project_id"])}
                return row["result"]
            source = row["file"]
            if offset < row["offset"]:
                source.seek(offset)
                if offset + len(payload) > row["offset"] or source.read(len(payload)) != payload:
                    raise ValueError("Повторная часть отличается от принятой.")
            else:
                if offset != row["offset"]:
                    raise ValueError("Нарушен порядок частей файла.")
                source.seek(offset)
                source.write(payload)
                row["offset"] += len(payload)
            row["time"] = now
            result = {"offset": row["offset"], "complete": row["offset"] == total}
            if result["complete"]:
                try:
                    result["project"] = publish_import(gns3, source, kind, row["project_id"])
                except ImportUnconfirmed:
                    row.update(file=None, last_offset=offset, last_digest=hashlib.sha256(payload).digest())
                    raise
                except BaseException:
                    del self.items[token]
                    raise
                finally:
                    source.close()
                row.update(file=None, result=result, last_offset=offset, last_digest=hashlib.sha256(payload).digest())
            return result


@contextmanager
def export_project(gns3, project, kind):
    ident = str(UUID(project))
    if kind not in ("json", "archive"):
        raise ValueError("Неизвестный формат экспорта.")
    with tempfile.TemporaryFile() as packed:
        url = f"{gns3}/v2/projects/{ident}/export?include_images=no&include_snapshots=no&keep_compute_ids=yes"
        with urlopen(Request(url, method="GET"), timeout=180) as response:
            shutil.copyfileobj(response, packed, length=1024**2)
        size = packed.tell()
        packed.seek(0)
        if kind == "archive":
            yield packed, size, "application/gns3project", ident+".gns3project"
        else:
            try:
                with zipfile.ZipFile(packed) as bundle, bundle.open("project.gns3") as topology:
                    raw = topology_bytes(topology)
            except (zipfile.BadZipFile, KeyError) as exc:
                raise ValueError("Контроллер вернул некорректный архив.") from exc
            with io.BytesIO(raw) as stream:
                yield stream, len(raw), "application/json", ident+".gns3"
