import contextlib
import io
import sys
from pathlib import Path, PurePosixPath
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from live_link import RateWindow, drawing_endpoint, note_svg, read_snapshot, subscription_rows
from live_link_probe import ACTIVE_RUN_CODE, discover_container


class LiveLinkTests(unittest.TestCase):
    def test_rolling_window_with_uneven_samples(self):
        window = RateWindow(5)
        self.assertIsNone(window.add((0, 2, 0, 0)))
        self.assertIsNone(window.add((3, 2, 300000, 900000)))
        self.assertEqual(window.add((6, 2, 600000, 1800000)), (0.8, 2.4))
        self.assertIsNone(window.add((7, 3, 600000, 1800000)))
        self.assertIsNone(window.add((8, 3, 0, 0)))

    def test_last_accepted_frame_and_expiry(self):
        events = [
            "event=RX_FRAME_ACCEPTED device=uso-02 experiment=exp run=dev-1 stream=kc01.commands mono_ms=1000 detail=tal_ms=3000",
            "event=MESSAGE_RECEIVED device=uso-02 experiment=exp run=dev-1 stream=kc01.commands mono_ms=2000 detail=stage=library_callback",
            "event=RX_FRAME_ACCEPTED device=uso-02 experiment=exp run=dev-2 stream=kc01.commands mono_ms=2000 detail=tal_ms=3000",
        ]
        def render_at(now):
            return subscription_rows(events, "uso-02", "exp", "dev-1", ["kc01.commands"], now)[0]

        self.assertIn("1.4 с назад", render_at(2400))
        self.assertIn("TAL истёк", render_at(4000))
        events.append("event=DEVICE_STOPPED device=uso-02 experiment=exp run=dev-1")
        self.assertIn("запуск остановлен", render_at(4100))

    def test_snapshot_reads_tap_without_ovsdb_access(self):
        args = SimpleNamespace(
            tap="tap-gu2", container=None, run=None, project_id=None, ssh_host="gns3@vm",
            identity_file=Path("ssh keys/gns3"), log_root="/logs", device="uso-02", probe_source="probe",
            ssh_port=2223, ssh_host_key_alias="gns3-known",
        )
        report = (
            '{"sample":[1000000000,16,46046,108773],"now_ms":1010,'
            '"container":"9a477043a754","run":"dev-1-10","lines":["record"]}'
        )
        with patch("live_link.subprocess.run", return_value=SimpleNamespace(stdout=report)) as run:
            snapshot, response = read_snapshot(args, "exp")
        self.assertEqual(snapshot, (1.0, 16, 46046, 108773))
        self.assertEqual(response["run"], "dev-1-10")
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-i") + 1], str(args.identity_file))
        self.assertEqual(command[command.index("-p") + 1], "2223")
        self.assertIn("HostKeyAlias=gns3-known", command)
        self.assertEqual(command[-1], "python3 - tap-gu2 /logs exp uso-02")
        self.assertEqual(run.call_args.kwargs["input"], "probe")

    def test_container_selection_is_exact_and_follows_recreation(self):
        project = "c675d829-aa64-4948-a7de-398b355e8d93"
        other = "476d601a-1e53-4bf1-a44f-a47cb4c14331"
        rows = f"123456abcdef GNS3.uso-02.{project}\n012345abcdef GNS3.uso-02.{other}"
        self.assertEqual(discover_container(rows, "uso-02", project), "123456abcdef")
        self.assertEqual(
            discover_container(rows.replace("123456abcdef", "fedcba654321"), "uso-02", project),
            "fedcba654321",
        )
        with self.assertRaisesRegex(ValueError, "containers for uso-02: 2"):
            discover_container(rows, "uso-02", None)

    def test_select_only_log_held_open_by_the_current_process(self):
        log_dir = PurePosixPath("/logs/exp/uso-02")
        old = log_dir / "dev-310-32797511.log"
        current = log_dir / "dev-310-34000000.log"
        fd = SimpleNamespace(readlink=lambda: current)
        fds = SimpleNamespace(iterdir=lambda: iter([fd]))
        pid_dir = MagicMock()
        pid_dir.__truediv__.return_value = fds
        proc = MagicMock()
        proc.__truediv__.return_value = pid_dir
        directory = SimpleNamespace(glob=lambda _pattern: [old, current])
        directory.resolve = lambda: directory
        with (
            patch("pathlib.Path", side_effect=[directory, proc]),
            patch.object(sys, "argv", ["probe", str(log_dir), "/proc"]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            exec(ACTIVE_RUN_CODE, {})
        self.assertEqual(output.getvalue().strip(), current.stem)

    def test_find_single_note_by_project_name(self):
        args = SimpleNamespace(project_name="goose-ovs-2")
        project_id = "c675d829-aa64-4948-a7de-398b355e8d93"
        drawing_id = "476d601a-1e53-4bf1-a44f-a47cb4c14331"
        project = {"name": args.project_name, "project_id": project_id}
        note = {"svg": note_svg(["GOOSE-LIVE"]), "drawing_id": drawing_id}
        shape = {"svg": "<svg><rect /></svg>"}
        api = "http://gns3.example"
        request = unittest.mock.Mock(side_effect=[[project], [shape, note]])
        self.assertEqual(
            drawing_endpoint(api, args, request),
            (f"{api}/v2/projects/{project_id}/drawings/{drawing_id}", UUID(project_id)),
        )
        request = unittest.mock.Mock(side_effect=[[project], [note, note]])
        with self.assertRaisesRegex(ValueError, "найдено 2"):
            drawing_endpoint(api, args, request)

    def test_note_preserves_lines_and_escapes_text(self):
        lines = ["GOOSE-LIVE", "A → B < 10 & rising"]
        self.assertEqual(ET.fromstring(note_svg(lines))[0].text, "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
