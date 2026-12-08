import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import background_node as bg


class BackgroundBinaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "tools").mkdir()
        (root / "runtime").mkdir()
        self.artifact = root / "runtime" / "goose-bg-source"
        self.artifact.write_bytes(b"test release image")
        self.expected = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        (root / "tools" / "goose_bg_build.json").write_text(json.dumps({"elf_sha256": self.expected}))
        module_path = patch.object(bg, "__file__", str(root / "tools" / "background_node.py"))
        module_path.start()
        self.addCleanup(module_path.stop)

    def test_receipt_identifies_checked_in_source(self):
        receipt = json.loads((ROOT / "tools" / "goose_bg_build.json").read_bytes())
        source = (ROOT / "tools" / "goose_bg_source.c").read_bytes()
        self.assertEqual(receipt["source_sha256"], hashlib.sha256(source).hexdigest())

    def test_tampered_host_elf_rejected_before_docker_and_qdisc(self):
        self.artifact.write_bytes(b"changed")
        with patch.object(bg, "running_container") as container, patch.object(bg, "source_qdisc") as qdisc, \
                patch.object(subprocess, "run") as test, patch.object(subprocess, "check_output") as run:
            with self.assertRaisesRegex(ValueError, "SHA256 differs from release receipt"):
                bg.ensure_binary(bg.CASCADE, {})
        for operation in (container, qdisc, test, run):
            operation.assert_not_called()

    def test_existing_matching_container_elf_is_reused(self):
        target = "/usr/local/bin/goose-bg-source"
        with patch.object(bg, "running_container", return_value="cid"), patch.object(bg, "source_qdisc") as qdisc, \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                patch.object(subprocess, "check_output", return_value=self.expected + "  " + target) as run:
            self.assertEqual(bg.ensure_binary(bg.CASCADE, {}), (target, self.expected))
        run.assert_called_once_with(("docker", "exec", "cid", "sha256sum", target),
                                    text=True, timeout=15, stderr=subprocess.PIPE)
        qdisc.assert_called_once_with(bg.CASCADE, {}, "ensure")

    def test_container_copy_checked_before_and_after_rename(self):
        target = "/usr/local/bin/goose-bg-source"
        for staged, installed in ((False, False), (True, False), (True, True)):
            with self.subTest(staged=staged, installed=installed):
                def docker(args, **kw):
                    if args[1] == "exec" and args[3] == "sha256sum":
                        valid = installed if args[-1] == target else staged
                        return (self.expected if valid else "0" * 64) + "  " + args[-1]
                    return ""

                with patch.object(bg, "running_container", return_value="cid"), patch.object(bg, "source_qdisc") as qdisc, \
                        patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)), \
                        patch.object(subprocess, "check_output", side_effect=docker) as commands:
                    if installed:
                        self.assertEqual(bg.ensure_binary(bg.CASCADE, {}), (target, self.expected))
                        qdisc.assert_called_once_with(bg.CASCADE, {}, "ensure")
                    else:
                        with self.assertRaisesRegex(ValueError, "SHA256 differs from release receipt"):
                            bg.ensure_binary(bg.CASCADE, {})
                        qdisc.assert_not_called()
                calls = [c.args[0] for c in commands.call_args_list]
                self.assertEqual(sum(cmd[1] == "cp" for cmd in calls), 1)
                self.assertEqual(any(cmd[1:4] == ("exec", "cid", "mv") for cmd in calls), staged)
                self.assertEqual(any(cmd[3:] == ("sha256sum", target) for cmd in calls), staged)
                self.assertEqual(calls[-1][1:5], ("exec", "cid", "rm", "-f"))
