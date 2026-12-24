"""Exercise signed, isolated Unix updates without executing the supplied binaries."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.sign_update import signed_manifest
from vpnx.app_info import APP_VERSION
from vpnx.core.catalog import VPNError
from vpnx.services import unix_updates, updates


class UnixUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cache = self.root / "updates"
        self.cache.mkdir()
        self.old = self.root / "VPN-X"
        self.old.write_bytes(b"previous")
        self.old.chmod(0o755)
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw()
        self.archive = self.cache / "update.zip"
        self.manifest = self.cache / "manifest.json"
        self.address = "https://example.invalid/update.zip"
        self.target = dict(platform="linux", arch="x86_64", version="99.1")
        if updates.WINDOWS:
            self.enterContext(patch.object(updates, "install_lock", return_value=nullcontext()))
        self.enterContext(patch.object(updates, "WINDOWS", False))
        self.enterContext(patch.object(updates, "ARCH", "x86_64"))
        self.enterContext(patch.object(unix_updates, "ARCH", "x86_64"))
        self.enterContext(patch.object(updates, "USER_DATA", self.root))
        self.enterContext(patch.object(sys, "executable", str(self.old)))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(sys, "frozen", True, create=True))
        self.enterContext(patch.object(updates, "trust_key", return_value=self.public))
        self.enterContext(patch.object(unix_updates, "_wait_for_exit"))
        self.selfcheck = self.enterContext(patch.object(subprocess, "run"))
        self.launch = self.enterContext(patch.object(subprocess, "Popen"))
        self.launch.side_effect = self.start
        self.notify = Mock()

    def start(self, args, **options):
        self.assertEqual(options["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        if args[1] == "--update-health":
            self.assertEqual(Path(args[0]).read_bytes(), b"next")
            (self.cache / f"health-{args[2]}").write_bytes(b"ready")
        else:
            self.assertEqual(args[1], "--update-failed")
            self.assertEqual(Path(args[0]).read_bytes(), b"previous")
        child = Mock()
        child.poll.return_value = None
        return child

    def package(self):
        with ZipFile(self.archive, "w") as bundle:
            bundle.writestr(unix_updates.EXECUTABLE, b"next")
            bundle.writestr(unix_updates.TARGET, json.dumps(self.target))
        self.manifest.write_bytes(signed_manifest(self.key, self.archive, self.address, "99.1"))

    def test_download_and_validate_for_actual_platform(self):
        self.package()
        source = self.archive.read_bytes()
        signed = self.manifest.read_bytes()
        self.archive.unlink()
        self.manifest.unlink()
        manifest_url = "https://example.invalid/manifest.json"

        def download(address, out, maximum, progress, cancelled):
            out.write(signed if address == manifest_url else source)

        with patch.object(updates, "_download", side_effect=download) as request:
            for _ in range(2):
                self.assertEqual(updates.check(self.root, manifest_url, Mock()).version, "99.1")
            self.assertEqual(request.call_count, 3)
        tampered = dict(json.loads(signed), arch="arm64")
        with self.assertRaises(VPNError):
            updates.verify_manifest(json.dumps(tampered), self.public)
        self.target["arch"] = "arm64"
        self.package()
        with self.assertRaisesRegex(VPNError, "架构"):
            updates.verify_manifest(self.manifest.read_bytes(), self.public)
        with self.assertRaises(VPNError):
            updates.archive_files(self.archive)

    def test_one_signed_universal_release_serves_both_mac_architectures(self):
        self.target.update(platform="darwin", arch="universal2")
        self.package()
        raw = self.manifest.read_bytes()
        with patch.object(sys, "platform", "darwin"):
            for arch in ("arm64", "x86_64"):
                with self.subTest(arch=arch), patch.object(updates, "ARCH", arch):
                    item = updates.verify_manifest(raw, self.public)
                    self.assertEqual(item.arch, "universal2")
                    updates.archive_files(self.archive, item)
                    self.assertEqual(updates.check_update_identity(
                        [APP_VERSION, "darwin", arch, self.public.hex()]), 0)
        with self.assertRaisesRegex(VPNError, "架构"):
            updates.verify_manifest(raw, self.public)
        with self.assertRaisesRegex(VPNError, "架构"):
            updates.archive_files(self.archive)

    def test_universal_target_must_be_macos_and_match_the_signed_architecture(self):
        self.target.update(arch="universal2")
        with self.assertRaisesRegex(VPNError, "平台说明"):
            self.package()
        with patch.object(sys, "platform", "darwin"):
            self.target.update(platform="darwin")
            self.package()
            item = updates.verify_manifest(self.manifest.read_bytes(), self.public)
            self.target.update(arch="x86_64")
            self.package()
            with self.assertRaisesRegex(VPNError, "不一致"):
                updates.archive_files(self.archive, item)

    def test_reject_windows_layout_unsafe_entries_and_mismatched_builds(self):
        with ZipFile(self.archive, "w") as bundle:
            bundle.writestr("VPN-X/VPN-X.exe", b"windows")
        with self.assertRaises(VPNError):
            updates.archive_files(self.archive)
        self.package()
        with self.assertRaises(VPNError):
            signed_manifest(self.key, self.archive, self.address, "99.2")
        with ZipFile(self.archive, "a") as bundle:
            bundle.writestr("VPN-X/../escape", b"bad path")
        with self.assertRaises(VPNError):
            updates.archive_files(self.archive)
        with ZipFile(self.archive, "w") as bundle:
            link = ZipInfo(unix_updates.EXECUTABLE)
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(link, "/tmp/target")
            bundle.writestr(unix_updates.TARGET, json.dumps(self.target))
        with self.assertRaises(VPNError):
            updates.archive_files(self.archive)

    def test_linux_update_commits_only_after_health_check(self):
        self.package()
        self.assertEqual(updates.installed_root(), self.root)
        self.assertEqual(updates.current_version(self.root), APP_VERSION)
        self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 0)
        self.notify.assert_not_called()
        self.assertEqual(self.old.read_bytes(), b"next")
        self.assertFalse(list(self.cache.iterdir()))
        self.assertFalse(list(self.root.glob(".VPN-X-previous-*")))
        self.assertEqual([c.args[0][1] for c in self.selfcheck.call_args_list],
                         ["--check-update", "--check-startup", "--check-clash"])
        check = self.selfcheck.call_args_list[0]
        self.assertEqual(check.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertEqual(updates.check_update_identity(check.args[0][2:]), 1)
        with patch.object(updates, "APP_VERSION", "99.1"):
            self.assertEqual(updates.check_update_identity(check.args[0][2:]), 0)

    def test_linux_failure_restores_previous_runtime_and_keeps_download(self):
        self.package()
        failed = Mock()
        failed.poll.return_value = 1
        self.launch.side_effect = [failed, Mock()]
        self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 1)
        self.assertEqual(self.old.read_bytes(), b"previous")
        self.assertEqual(self.launch.call_args.args[0][1], "--update-failed")
        self.assertTrue(self.archive.is_file())
        self.notify.assert_not_called()

    def test_failed_checks_or_read_only_install_leave_application_intact(self):
        self.package()
        with patch.object(os, "access", return_value=False):
            self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 1)
        self.selfcheck.assert_not_called()
        self.assertIn("只读", self.launch.call_args.args[0][2])
        self.selfcheck.side_effect = subprocess.CalledProcessError(1, "check")
        self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 1)
        self.assertEqual(self.old.read_bytes(), b"previous")
        self.archive.write_bytes(b"damaged")
        self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 1)
        self.assertEqual(self.selfcheck.call_count, 1)
        self.assertEqual(self.old.read_bytes(), b"previous")

    def test_mac_forwards_only_to_a_verified_newer_runtime(self):
        self.target["platform"] = "darwin"
        with patch.object(sys, "platform", "darwin"), patch.object(os, "execve") as forward:
            self.package()
            self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 0)
            self.assertEqual(self.old.read_bytes(), b"previous")
            target = self.root / "runtime" / "VPN-X-99.1"
            self.assertEqual(target.read_bytes(), b"next")
            self.assertFalse(list(self.cache.iterdir()))
            updates.forward_installed([])
            self.assertEqual(forward.call_args.args[0], target)
            self.assertEqual(forward.call_args.args[2]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            forward.reset_mock()
            updates.forward_installed(["--check-startup"])
            with patch.object(updates, "APP_VERSION", "99.1"), patch.object(unix_updates, "APP_VERSION", "99.1"):
                updates.forward_installed([])
            target.write_bytes(b"changed")
            updates.forward_installed([])
            forward.assert_not_called()
