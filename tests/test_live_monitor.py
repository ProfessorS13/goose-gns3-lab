from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from uuid import UUID, uuid5

from live_monitor import Display, card_svg, format_card, node_options, owned_card_id, update_data


class LiveMonitorTests(unittest.TestCase):
    def test_base_binding_reads_the_existing_device_profile(self):
        root = Path(__file__).resolve().parents[1]
        node = {
            "project_id": "a9d5f2a0-8e87-4b2e-b6a3-e8cd5470c6f5",
            "properties": {"environment": "GOOSE_MONITOR_DEVICE=uso-02\nGOOSE_MONITOR_TAP=tap-gu2"},
        }
        options, streams = node_options(node, root)
        self.assertEqual(options.tap, "tap-gu2")
        self.assertEqual(set(streams), {"kc01.commands", "uso01.measurements"})
        node["properties"]["environment"] += "\nGOOSE_MONITOR_PROFILE=../base"
        with self.assertRaises(ValueError):
            node_options(node, root)

    def test_compact_card_hides_values_after_expiry_and_ignores_old_runs(self):
        options = SimpleNamespace(device="uso-02", experiment="exp")
        display = Display()
        stream = "kc01.commands"
        def line(event, detail, run="new"):
            return (
                f"event={event} device=uso-02 experiment=exp run={run} "
                f"stream={stream} mono_ms=1000 detail_truncated=0 detail={detail}"
            )
        update_data(display, options, {"run": "new"}, [
            line("STATE_ACCEPTED", "{false,true}"),
            line("STATE_ACCEPTED", "{true,true}", "old"),
            line("RX_FRAME_ACCEPTED", "tal_ms=3000"),
        ])
        self.assertEqual(
            format_card(options, [stream], display, 2000, (0.001, 0.002)),
            ["uso-02 · RX 1/1", "КЦ 0/1", "↑1.0 ↓2.0 кбит/с"],
        )
        self.assertIn("КЦ истекло", format_card(options, [stream], display, 4000, None))

    def test_only_generated_card_is_recognized(self):
        node = "a9d5f2a0-8e87-4b2e-b6a3-e8cd5470c6f5"
        template = "95269e49-85f1-4e1a-935a-e2075489f1b7"
        identifier = str(uuid5(UUID(template), node))
        drawing = {"drawing_id": identifier, "svg": card_svg(node, ["RX 1/1"])}
        self.assertEqual(owned_card_id(drawing, template), node)
        self.assertEqual(ET.fromstring(card_svg(node, ["RX 1/1", "КЦ 0/1"]))[0].text, "RX 1/1\nКЦ 0/1")
        self.assertIsNone(owned_card_id(dict(drawing, drawing_id=node), template))


if __name__ == "__main__":
    unittest.main()
