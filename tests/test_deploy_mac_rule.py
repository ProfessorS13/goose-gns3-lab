import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
if os.name == "posix":
    import deploy_lab


@unittest.skipUnless(os.name == "posix", "The deployment target requires Linux filesystem ownership and modes")
class DeployTapMacRule(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name) / "network" / deploy_lab.TAP_MAC_RULE.name
        self.enterContext(patch.object(deploy_lab, "TAP_MAC_RULE", self.target))
        self.commands = self.enterContext(patch.object(deploy_lab, "run"))
        self.owner = self.enterContext(patch.object(deploy_lab.os, "chown"))

    def test_repeat_install_preserves_file_and_only_reloads_rules(self):
        deploy_lab.install_tap_mac_rule()
        self.assertEqual(hashlib.sha256(self.target.read_bytes()).hexdigest(),
                         "61a1b3a6e77f0fa9e819f366bc85f525f67f8905e0f16c9eada3dd703094db97")
        before = self.target.stat()
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o644)
        deploy_lab.install_tap_mac_rule()
        after = self.target.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        self.assertEqual(self.commands.call_args_list, [call("udevadm", "control", "--reload")] * 2)
        if (os.geteuid(), os.getegid()) != (0, 0):
            self.owner.assert_called_with(self.target, 0, 0)
        else:
            self.assertEqual((after.st_uid, after.st_gid), (0, 0))

    def test_retry_after_failed_reload_preserves_bytes_and_repairs_permissions(self):
        self.commands.side_effect = [subprocess.CalledProcessError(1, ["udevadm"]), None]
        with self.assertRaises(subprocess.CalledProcessError):
            deploy_lab.install_tap_mac_rule()
        self.target.chmod(0o600)
        before = self.target.read_bytes()
        deploy_lab.install_tap_mac_rule()
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o644)
        self.assertEqual(self.commands.call_count, 2)

    def test_foreign_target_is_not_modified_through_symlink(self):
        self.target.parent.mkdir()
        other = self.target.with_name("99-default.link")
        other.write_bytes(b"[Link]\nMACAddressPolicy=persistent\n")
        self.target.symlink_to(other)
        with self.assertRaises(ValueError):
            deploy_lab.install_tap_mac_rule()
        self.assertEqual(other.read_bytes(), b"[Link]\nMACAddressPolicy=persistent\n")
        self.commands.assert_not_called()
