from contextlib import ExitStack, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from lab_panel import Panel, write_port_entry


class PortRegistryTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.path = Path(area.name) / "ovs-ports.json"
        self.node = "5e9197f5-8d77-40c5-ac9c-532d8459bfc7"
        self.bridge = "br-s5e9197f58d"
        self.port = {"node_id": self.node}

    def test_live_registry_round_trip_survives_partial_add_and_remove(self):
        fields = {name:self.port for name in ("tap-bg-cascade", "tap-s5e9197f500", "tap-s5e9197f501")}
        raw = (json.dumps({"bridge":self.bridge, "ports":fields}, indent=2) + "\n").encode()
        self.assertEqual(sha256(raw).hexdigest(), "3a8b00a8e9b9630f30f87d2d439c8d771f1adecb259184e7cf711fe082dd6632")
        self.path.write_bytes(raw)
        panel = Panel.__new__(Panel)
        panel.args = SimpleNamespace(ovs_node=self.node, bridge=self.bridge, project="test")
        panel.port_registry = self.path
        props = {"interfaces":[], "ports_mapping":[{"type":"tap","interface":name,"name":name,"port_number":i}
                                 for i, name in enumerate(fields)]}
        node = {"node_id":self.node,"name":"Cloud under test","properties":props}
        panel.request = lambda suffix: [] if suffix=="links" else [node]
        def controller(url, method, data=None):
            if data:
                props.update(data["properties"])
            return node
        panel.controller = controller
        panel.ovs_edit = lambda _: nullcontext()
        panel.ovs_port_result = Mock()
        name = "tap-regtrial"
        with ExitStack() as stack:
            stack.enter_context(patch("lab_panel.read_bridge",return_value=SimpleNamespace(ports={},mirrors=[])))
            ensure = stack.enter_context(patch("lab_panel.ensure_tap",side_effect=[OSError("test"),None]))
            remove = stack.enter_context(patch("lab_panel.remove_tap",side_effect=[OSError("test"),None]))
            with self.assertRaises(OSError):
                panel.add_ovs_port(self.node,{"name":name})
            self.assertEqual(panel.extra_ports()[name],self.port)
            panel.add_ovs_port(self.node,{"name":name})
            with self.assertRaises(OSError):
                panel.remove_ovs_port(self.node,{"name":name})
            self.assertTrue(panel.extra_ports()[name]["deleting"])
            self.assertNotIn(name,[r["interface"] for r in props["ports_mapping"]])
            panel.remove_ovs_port(self.node,{"name":name})
            self.assertEqual((ensure.call_count,remove.call_count),(2,2))
        self.assertEqual(self.path.read_bytes(),raw)

    def change(self, name, entry, reserve=False):
        write_port_entry(self.path,self.bridge,name,entry,reserve=reserve)

    def test_noncanonical_bytes_and_unrelated_edits_survive_interleaved_ports(self):
        raw = ('  { "meta" : "v1",\r\n"ports" : {  "old": { "node_id" : "reserved",'
               '"deleting":false } }, "bridge" : "' + self.bridge + '" }\r\n').encode()
        self.path.write_bytes(raw)
        self.change("tap-first",self.port,True)
        self.change("tap-second",self.port,True)
        # A separate legitimate write under the bridge lock must survive cleanup.
        self.path.write_bytes(self.path.read_bytes().replace(b'"v1"',b'"v2"'))
        self.change("tap-first",dict(self.port,deleting=True))
        self.change("tap-first",None)
        self.assertIn("tap-second",json.loads(self.path.read_bytes())["ports"])
        self.change("tap-second",None)
        self.assertEqual(self.path.read_bytes(),raw.replace(b'"v1"',b'"v2"'))
        with self.assertRaisesRegex(ValueError,"зарезервировано"):
            self.change("old",self.port,True)

    def test_absent_and_existing_empty_registries_retain_distinct_states(self):
        self.change("tap-first", self.port, True)
        self.change("tap-second", self.port, True)
        self.change("tap-first",None)
        self.assertTrue(self.path.exists())
        self.change("tap-second",None)
        self.assertFalse(self.path.exists())
        raw = ('{"ports":{  \n},"bridge":"' + self.bridge + '"}\r\n').encode()
        self.path.write_bytes(raw)
        self.change("tap-test",self.port,True)
        self.change("tap-test",None)
        self.assertEqual(self.path.read_bytes(),raw)
