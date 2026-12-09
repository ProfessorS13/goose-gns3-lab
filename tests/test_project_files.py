"""Offline project file transfer and server-side project management admission."""
import base64
from contextlib import contextmanager, nullcontext
from email.message import Message
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import lab_panel
import project_files
import stand_console


class ProjectFilesTests(unittest.TestCase):
    def setUp(self):
        self.target = str(uuid4())
        self.topology = json.dumps(dict(name="Север", project_id=self.target,
                                        topology={"nodes": [], "links": []})).encode()
        with io.BytesIO() as raw:
            with zipfile.ZipFile(raw, "w") as archive:
                archive.writestr("project.gns3", self.topology)
                archive.writestr("project-files/demo.txt", "payload")
            self.archive = raw.getvalue()

    def chunk(self, payload, kind, token, offset, total):
        return dict(upload_id=token, format=kind, offset=offset, total=total,
                    data=base64.b64encode(payload).decode("ascii"))

    def test_import_only_posts_the_portable_archive_and_keeps_project_closed(self):
        for kind, body in (("json", self.topology), ("archive", self.archive)):
            uploads = project_files.ProjectUploads()
            token = str(uuid4())
            seen = []
            def controller(req, timeout):
                ident = req.full_url.split("/")[-2]
                seen.append((req.method, req.full_url))
                self.assertNotEqual(ident, self.target)
                self.assertEqual(req.full_url, "http://gns3/v2/projects/" + ident + "/import")
                with zipfile.ZipFile(io.BytesIO(req.data.read())) as archive:
                    self.assertEqual(archive.read("project.gns3"), self.topology)
                    if kind == "archive":
                        self.assertEqual(archive.read("project-files/demo.txt"), b"payload")
                return io.BytesIO(json.dumps(dict(project_id=ident, name="Север", status="closed")).encode())
            with self.subTest(kind=kind), patch.object(project_files, "urlopen", side_effect=controller):
                first = self.chunk(body[:13], kind, token, 0, len(body))
                last = self.chunk(body[13:], kind, token, 13, len(body))
                self.assertEqual(uploads.receive("http://gns3", first), {"offset":13, "complete":False})
                self.assertEqual(uploads.receive("http://gns3", first)["offset"], 13)
                end = uploads.receive("http://gns3", last)
                self.assertEqual(uploads.receive("http://gns3", last), end)
                self.assertEqual((end["complete"], end["offset"], end["project"]["status"]), (True, len(body), "closed"))
                self.assertEqual(len(seen), 1)

    def test_export_only_reads_project_file_in_both_formats(self):
        for kind, expected in (("archive", self.archive), ("json", self.topology)):
            with self.subTest(kind=kind), patch.object(project_files, "urlopen", return_value=io.BytesIO(self.archive)) as read:
                with project_files.export_project("http://gns3", self.target, kind) as (stream, size, _, name):
                    self.assertEqual((stream.read(), size), (expected, len(expected)))
                    self.assertTrue(name.startswith(self.target))
                req = read.call_args.args[0]
                self.assertEqual(req.method, "GET")
                self.assertEqual(req.full_url.split("?")[0], "http://gns3/v2/projects/"+self.target+"/export")
                read.assert_called_once()

    def test_lost_import_reply_reconciles_the_original_uuid_without_a_second_post(self):
        manager = project_files.ProjectUploads()
        token = str(uuid4())
        last = self.chunk(self.topology, "json", token, 0, len(self.topology))
        observed = []
        def delayed(req, timeout):
            observed.append((req.method, req.full_url))
            if len(observed) < 3:
                raise TimeoutError("Controller response delayed")
            return io.BytesIO(json.dumps(dict(project_id=req.full_url.rsplit("/", 1)[1],
                                              name="Север", status="closed")).encode())
        with patch.object(project_files, "urlopen", side_effect=delayed):
            with self.assertRaises(project_files.ImportUnconfirmed):
                manager.receive("http://gns3", last)
            self.assertTrue(manager.receive("http://gns3", last)["complete"])
        self.assertEqual([v for v, _ in observed], ["POST","GET","GET"])
        self.assertEqual(observed[0][1].removesuffix("/import"), observed[1][1])
        self.assertEqual(observed[1][1], observed[2][1])

    def test_rejects_truncated_file_without_calling_controller(self):
        uploads = project_files.ProjectUploads()
        with patch.object(project_files, "urlopen") as write:
            for kind in ("archive", "json"):
                body = self.chunk(b"damaged", kind, str(uuid4()), 0, 7)
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    uploads.receive("http://gns3", body)
            write.assert_not_called()


class ProjectManagerAdmission(unittest.TestCase):
    def test_delete_is_refused_by_global_lease_and_by_active_run(self):
        origin = "http://localhost"
        project = str(uuid4())
        anchor = SimpleNamespace(args=SimpleNamespace(project=project), scenario_runs=Mock())
        h = lab_panel.handler(SimpleNamespace(root=ROOT, gns3="http://gns3", origin=origin), [anchor])
        for lease_busy in (False, True):
            req = h.__new__(h)
            req.headers = Message()
            req.headers["Origin"] = origin
            req.command = "POST"
            req.path = "/panel/projects/"+project+"/delete"
            req.reply = Mock()
            if lease_busy:
                guard = patch.object(stand_console, "shared_lease", side_effect=stand_console.ConsoleLocked("EX"))
            else:
                guard = patch.object(stand_console, "shared_lease", return_value=nullcontext())
            with self.subTest(lease=lease_busy), guard, patch.object(h.live_jobs, "lock_state",
                    return_value={"blocked":True,"reason":"active recording"}), patch.object(lab_panel,"project_action") as action:
                req.do_POST()
                self.assertEqual(req.reply.call_args.args[0],409)
                action.assert_not_called()
