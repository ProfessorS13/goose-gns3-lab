import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tools"))
import lab_catalog as catalog

API="http://127.0.0.1:3080"
BASE=API+"/v2/projects"
A="e149d494-4955-4db4-b14c-fe9b770f479f"
B="8b85b141-9967-422d-be73-337f3a5ab01f"


class ProjectManager(unittest.TestCase):
    def test_inventory_reads_live_nodes_docker_and_latest_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            topology=root/"Station.gns3"
            topology.write_text("{}")
            os.utime(topology,(1700000000,1700000000))
            for kind,name,at in [("live-runs","job.json",1750000000),("scenario-runs","status.json",1690000000)]:
                status=root/A/kind/"run"/name
                status.parent.mkdir(parents=True)
                status.write_text(json.dumps({"project":A,"started_ns":at*10**9}))
            db=root/A/"history/runs.sqlite3"
            db.parent.mkdir()
            connection=sqlite3.connect(db)
            connection.execute("CREATE TABLE runs (started_ns INTEGER)")
            connection.execute("INSERT INTO runs VALUES (?)",(1740000000*10**9,))
            connection.commit()
            connection.close()
            rows=[dict(name="Station",project_id=A,status="opened",path=tmp,filename=topology.name),
                  dict(name="Loop",project_id=B,status="closed")]
            def read(url,method):
                self.assertEqual(method,"GET")
                if url==BASE:
                    return rows
                self.assertEqual(url,f"{BASE}/{A}/nodes")
                return [{"status":"started"},{"status":"started"},{"status":"stopped"}]
            with patch.object(catalog,"drawing_request",side_effect=read), patch.object(catalog,"_containers",return_value=[
                    {"name":"GNS3.dev."+A},{"name":"GNS3.dev."+B},{"name":"foreign."+A}]):
                result=catalog.project_catalog(API,{A:object()},{"hsr":B},False,state=root)
            loop,station=result["projects"]
            self.assertEqual((station["running_nodes"],station["running_containers"],station["mode"]),(2,1,"ovs"))
            self.assertEqual(station["modified_at"],"2023-11-14T22:13:20+00:00")
            self.assertEqual(station["last_run_at"],"2025-06-15T15:06:40+00:00")
            self.assertEqual((loop["running_nodes"],loop["running_containers"],loop["mode"]),(0,1,"hsr"))
            self.assertTrue(station["scenario_runtime"])
            self.assertFalse(loop["scenario_runtime"])
            self.assertIsNone(loop["modified_at"])
            self.assertIsNone(loop["last_run_at"])
            self.assertTrue(loop["unavailable"]["modified_at"])

    def test_open_never_closes_a_foreign_project(self):
        rows=[dict(name="Other",project_id=A,status="opened"),dict(name="Target",project_id=B,status="closed")]
        with patch.object(catalog,"drawing_request",return_value=rows), patch.object(catalog,"urlopen") as write:
            with self.assertRaisesRegex(catalog.CatalogConflict,"Other"):
                catalog.project_action(API,B,"open",{})
            write.assert_not_called()

    def test_actions_require_readback_and_exact_name(self):
        for action,start,end,method in [("open","closed","opened","POST"),("close","opened","closed","POST"),
                                          ("delete","closed","deleted","DELETE")]:
            with self.subTest(action=action):
                initial=dict(name="Target",project_id=A,status=start)
                final=[] if action=="delete" else [dict(initial,status=end)]
                with patch.object(catalog,"drawing_request",side_effect=[[initial],final]),patch.object(catalog,"urlopen") as write:
                    write.return_value.__enter__.return_value.status=204
                    result=catalog.project_action(API,A,action,{"name":"Target"} if action=="delete" else {})
                    req=write.call_args.args[0]
                    self.assertEqual(req.method,method)
                    self.assertEqual(req.full_url,f"{BASE}/{A}" + ("" if action=="delete" else "/"+action))
                    self.assertEqual(result["status"],end)
        row=dict(name="Target",project_id=A,status="closed")
        with patch.object(catalog,"drawing_request",return_value=[row]),patch.object(catalog,"urlopen") as write:
            for body in ({},{"name":"target"},{"name":"Target","extra":"!"}):
                with self.assertRaises(ValueError):
                    catalog.project_action(API,A,"delete",body)
            write.assert_not_called()
            write.return_value.__enter__.return_value.status=204
            with self.assertRaisesRegex(catalog.CatalogConflict,"Контрольное чтение"):
                catalog.project_action(API,A,"open",{})
