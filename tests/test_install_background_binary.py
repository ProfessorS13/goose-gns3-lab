import hashlib
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
if sys.platform.startswith("linux"):
    from install_background_binary import install


@unittest.skipUnless(sys.platform.startswith("linux"), "the VM installer uses Linux filesystem locks")
class BackgroundInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dest = self.root / "installed"
        self.target = self.dest / "runtime" / "goose-bg-source"
        self.artifact = self.root / "built-elf"
        self.elf = b"fixture: expected release bytes"
        self.expected = hashlib.sha256(self.elf).hexdigest()
        self.artifact.write_bytes(self.elf)
        (self.root / "tools").mkdir()
        (self.root / "tools/goose_bg_build.json").write_text(json.dumps({"elf_sha256":self.expected}))

    def test_external_artifact_installs_and_second_install_preserves_inode(self):
        result = install(self.root, self.dest, self.artifact)
        self.assertTrue(result["changed"])
        self.assertEqual(result["installed_sha256"], self.expected)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o555)
        self.assertEqual(self.target.read_bytes(), self.elf)
        inode = self.target.stat().st_ino
        retry = install(self.root, self.dest, self.artifact)
        self.assertFalse(retry["changed"])
        self.assertEqual(self.target.stat().st_ino, inode)

    def test_rejects_bad_artifact_before_touching_destination(self):
        self.artifact.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "SHA"):
            install(self.root, self.dest, self.artifact)
        self.assertFalse(self.dest.exists())

    def test_failed_installed_readback_restores_previous_binary_and_mode(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"old")
        self.target.chmod(0o550)
        old_inode = self.target.stat().st_ino
        real_read = Path.read_bytes
        def faulty_read(path):
            data = real_read(path)
            if path == self.target and data == self.elf:
                return b"fault in installed readback"
            return data
        with patch.object(Path, "read_bytes", faulty_read), self.assertRaisesRegex(ValueError, "Installed"):
            install(self.root, self.dest, self.artifact)
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o550)
        self.assertEqual(self.target.stat().st_ino, old_inode)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
