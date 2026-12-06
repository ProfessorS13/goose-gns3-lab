from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from lab_panel import Panel


class CloudInventoryTests(unittest.TestCase):
    def test_detach_then_remove_then_refresh_discovered_interfaces_before_releasing_name(self):
        panel = Mock(spec=Panel)
        node_id, name = "target", "tap-spare"
        original = {"type":"tap","interface":"tap-working","name":"kept","port_number":9}
        extra = {"type":"tap","interface":name,"name":name,"port_number":10}
        cloud = {"node_id":node_id,"name":"West bridge","properties":{"ports_mapping":[original,extra]}}
        reservation = {name:{"node_id":node_id}}
        panel.switch_bridge.return_value = "br-west"
        panel.ovs_edit.side_effect = lambda _: nullcontext()
        panel.extra_ports.return_value = reservation
        panel.request.side_effect = lambda path: [cloud] if path=="nodes" else []
        order = []

        def controller(url, method, data):
            self.assertEqual((url,method),("nodes/"+node_id,"PUT"))
            props = data["properties"]
            if "ports_mapping" in props:
                self.assertEqual(props, {"ports_mapping":[original]})
                cloud["properties"].update(props)
                order.append("detach")
            else:
                self.assertEqual(props, {"name":"West bridge"})
                order.append("refresh")
                # First readback still lists the removed port. Caller retries.
                visible = [{"name":name}] if order.count("refresh")==1 else [{"name":"tap-working"}]
                return {"properties":{"interfaces":visible}}
        panel.controller.side_effect = controller
        def save(_,bridge,port,entry):
            self.assertEqual((bridge,port),("br-west",name))
            order.append("release" if entry is None else "reserve")
        snapshot = SimpleNamespace(ports={}, mirrors=[])
        with patch("lab_panel.read_bridge", return_value=snapshot), patch("lab_panel.write_port_entry",side_effect=save), \
                patch("lab_panel.remove_tap",side_effect=lambda *_:order.append("remove")):
            with self.assertRaisesRegex(ValueError,"GNS3"):
                Panel.remove_ovs_port(panel,node_id,{"name":name})
            self.assertEqual(order,["detach","reserve","remove","refresh"])
            Panel.remove_ovs_port(panel,node_id,{"name":name})
        self.assertEqual(order,["detach","reserve","remove","refresh","reserve","remove","refresh","release"])
        self.assertEqual(cloud["properties"]["ports_mapping"],[original])
        panel.ovs_port_result.assert_called_once_with(name,node_id)
