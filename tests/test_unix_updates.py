"""Exercise signed, isolated Unix updates without executing the supplied binaries."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import plistlib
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
from vpnx.core.catalog import CatalogSource, SOURCE_FILENAME, VPNError
from vpnx.platform_paths import MAC_CACHE_KEY_FILENAME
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

    @staticmethod
    def mac_info(version):
        return plistlib.dumps(dict(CFBundleExecutable="VPN-X", CFBundleIdentifier="com.bayzhou.vpnx",
                                   CFBundleVersion=version, CFBundleShortVersionString=version))

    def package(self):
        with ZipFile(self.archive, "w") as bundle:
            if self.target["platform"] == "darwin":
                contents = "VPN-X/VPN-X.app/Contents/"
                files = {"MacOS/VPN-X": b"next", "Info.plist": self.mac_info(self.target["version"]),
                         "Resources/update-public-key.bin": self.public}
                for name, data in files.items():
                    entry = ZipInfo(contents + name)
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFREG | (0o755 if name == "MacOS/VPN-X" else 0o644)) << 16
                    bundle.writestr(entry, data)
            else:
                bundle.writestr(unix_updates.EXECUTABLE, b"next")
            bundle.writestr(unix_updates.TARGET, json.dumps(self.target))
        self.manifest.write_bytes(signed_manifest(self.key, self.archive, self.address, "99.1"))

    def download_package(self):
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

    def test_download_and_validate_for_actual_platform(self):
        self.download_package()
        tampered = dict(json.loads(self.manifest.read_bytes()), arch="arm64")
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

    def prepare_mac(self):
        if os.name != "posix":
            self.skipTest("macOS bundle staging requires Unix ownership and mode bits")
        from vpnx.services import mac_updates

        self.target.update(platform="darwin", arch="universal2")
        self.contents = self.root / "Applications/VPN-X.app/Contents"
        self.old = self.contents / "MacOS/VPN-X"
        self.old.parent.mkdir(parents=True)
        self.old.write_bytes(b"previous")
        self.old.chmod(0o755)
        (self.contents / "Info.plist").write_bytes(self.mac_info(APP_VERSION))
        resources = self.contents / "Resources"
        resources.mkdir()
        (resources / "update-public-key.bin").write_bytes(self.public)
        (resources / "previous.dat").write_bytes(b"obsolete")
        CatalogSource("https://example.invalid/data.vxp", "test-catalog-key").save(resources / SOURCE_FILENAME)
        (resources / MAC_CACHE_KEY_FILENAME).write_bytes(os.urandom(32))
        (self.root / "settings.json").write_bytes(b'{"mode":"rule"}')
        self.preserved = {path: path.read_bytes() for path in (
            resources / SOURCE_FILENAME, resources / MAC_CACHE_KEY_FILENAME, self.root / "settings.json")}

        def exchange(app, candidate):
            self.assertEqual(app, self.contents.parent)
            backup = app.rename(self.root / "saved.app")
            candidate.rename(app)
            backup.rename(candidate)

        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.object(sys, "executable", str(self.old)))
        self.enterContext(patch.object(mac_updates, "exchange", side_effect=exchange))
        self.codesign = self.enterContext(patch.object(mac_updates, "codesign"))
        self.download_package()

    def assert_mac_installed(self, version, binary):
        self.assertEqual(self.old.read_bytes(), binary)
        info = plistlib.loads((self.contents / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleVersion"], version)
        self.assertEqual((self.contents / "Resources/previous.dat").exists(), version == APP_VERSION)
        for path, data in self.preserved.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(Path(self.launch.call_args.args[0][0]), self.old)
        self.notify.assert_not_called()

    def test_mac_full_bundle_update_preserves_personal_resources_and_settings(self):
        self.prepare_mac()
        self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 0)
        self.assert_mac_installed("99.1", b"next")
        for name in (SOURCE_FILENAME, MAC_CACHE_KEY_FILENAME):
            self.assertEqual(stat.S_IMODE((self.contents / "Resources" / name).stat().st_mode), 0o600)
        self.assertTrue(any(call.kwargs.get("sign") for call in self.codesign.call_args_list))
        self.assertEqual([c.args[0][1] for c in self.selfcheck.call_args_list],
                         ["--check-update", "--check-startup", "--check-clash"])
        self.assertFalse(list(self.cache.iterdir()))

    def test_mac_early_exit_rolls_back_entire_bundle_and_keeps_download(self):
        self.prepare_mac()
        failed = Mock()
        failed.poll.return_value = 1
        self.launch.side_effect = [failed, Mock()]
        self.assertEqual(updates.apply_pending(self.root, 1234, self.notify), 1)
        self.assertEqual([c.args[0][1] for c in self.launch.call_args_list],
                         ["--update-health", "--update-failed"])
        self.assert_mac_installed(APP_VERSION, b"previous")
        self.assertTrue(self.archive.is_file())
        self.assertTrue(self.manifest.is_file())
