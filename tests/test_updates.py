import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import requests

from vpnx.app_info import APP_VERSION, EXE_NAME
from vpnx.core.automation import Engine
from vpnx.core.catalog import CatalogSource, VPNError, load_catalog_source
from vpnx.services import updates

if sys.platform == "win32":
    import pywintypes
    import win32con
    import win32file
    import winreg

windows_only = unittest.skipUnless(sys.platform == "win32", "Windows installation and update format")


class Updates(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.key = Ed25519PrivateKey.generate()

    def package(self, path, extra=None):
        with ZipFile(path, "w") as bundle:
            for name in (EXE_NAME, "clash/verge-mihomo.exe", "7zip/7z.exe", "7zip/7z.dll"):
                bundle.writestr(f"VPN-X/{name}", b"test content")
            if extra:
                bundle.writestr(extra, b"test content")
        data = path.read_bytes()
        record = dict(version="99.1", url="https://example.test/update.zip",
                      size=len(data), sha256=hashlib.sha256(data).hexdigest())
        record["signature"] = base64.b64encode(self.key.sign(updates.signing_bytes(record))).decode()
        return record

    def test_legacy_sources_load_and_update_url_is_https(self):
        path = self.root / "catalog-source.json"
        path.write_text('{"url":"","key":""}')
        self.assertEqual(CatalogSource.load(path).update_url, "")
        with self.assertRaises(VPNError):
            CatalogSource(update_url="http://example.test/update.json")
        CatalogSource(update_url="https://example.test/update.json").save(path)
        self.assertEqual(CatalogSource.load(path).update_url, "https://example.test/update.json")

    def test_installer_defaults_fill_missing_fields_without_overwriting_user_source(self):
        profile = self.root / "user" / "catalog-source.json"
        package = self.root / "install" / "catalog-source.json"
        defaults = CatalogSource("https://installer.example/catalog.vxp", "installer-key",
                                 "https://installer.example/update.json")
        defaults.save(package)
        self.assertEqual(load_catalog_source(profile, package), defaults)
        local_subscription = CatalogSource("https://user.example/catalog.vxp", "user-key-0000")
        local_subscription.save(profile)
        expected = CatalogSource(local_subscription.url, local_subscription.key, defaults.update_url)
        self.assertEqual(load_catalog_source(profile, package), expected)
        self.assertEqual(CatalogSource.load(profile), expected)
        update_override = "https://user.example/update.json"
        CatalogSource(update_url=update_override).save(profile)
        self.assertEqual(load_catalog_source(profile, package), CatalogSource(defaults.url, defaults.key, update_override))
        custom = CatalogSource(local_subscription.url, local_subscription.key, update_override)
        custom.save(profile)
        self.assertEqual(load_catalog_source(profile, package), custom)

    def test_only_two_retries(self):
        engine = Engine(lambda *_: None, data_dir=self.root)
        operation = Mock(side_effect=VPNError("network"))
        with self.assertRaises(VPNError):
            engine.retry(operation, "test")
        self.assertEqual([c.args for c in operation.call_args_list], [(0,), (1,), (2,)])

    @windows_only
    def test_manifest_rejects_tampering_and_zip_rejects_dangerous_entries(self):
        path = self.root / "test.zip"
        record = self.package(path)
        key = self.key.public_key().public_bytes_raw()
        parsed = updates.verify_manifest(json.dumps(record), key)
        self.assertTrue(updates.package_matches(path, parsed))
        with self.assertRaises(VPNError):
            updates.verify_manifest(json.dumps(dict(record, version="99.2")), key)
        for extra in ("VPN-X/../escape", "VPN-X/_internal/qt.dll:ads", "VPN-X/NUL.txt",
                      "VPN-X/_internal/evil.exe.", "VPN-X/vpn-x.exe", "VPN-X/settings.json"):
            with self.subTest(extra=extra), self.assertRaises(VPNError):
                self.package(path, extra)
                updates.archive_files(path)

    @windows_only
    def test_download_verified_once_and_reused(self):
        test_zip = self.root / "incoming.zip"
        manifest = self.package(test_zip)
        manifest_url = "https://example.test/manifest.json"
        requested = []
        def download(address, out, maximum, progress, cancelled):
            requested.append(address)
            out.write(json.dumps(manifest).encode() if address == manifest_url else test_zip.read_bytes())
        with patch.object(updates, "_download", download), patch.object(updates, "trust_key", self.key.public_key().public_bytes_raw):
            for _ in range(2):
                self.assertEqual(updates.check(self.root, manifest_url, lambda *_: None).version, "99.1")
        self.assertEqual(requested, [manifest_url, manifest["url"], manifest_url])

    def test_download_failure_reports_stage_without_url(self):
        address = "https://example.test/manifest.json?token=secret"
        with (patch.object(updates, "trust_key", self.key.public_key().public_bytes_raw),
              patch.object(updates, "_download", side_effect=requests.exceptions.Timeout(address))):
            with self.assertRaisesRegex(VPNError, "^下载更新清单失败：连接或下载超时$"):
                updates.check(self.root, address, lambda *_: None)

    @windows_only
    def test_windows_app_version_preserves_the_localized_name(self):
        (self.root / "current-version.txt").write_text("99.1\n", encoding="ascii")
        for before, after in (("VPN-X 版本 1.4", "VPN-X 版本 99.1"),
                              ("VPN-X version 1.4", "VPN-X version 99.1"),
                              ("VPN-X V1.4", "VPN-X V99.1"),
                              ("VPN-X", "VPN-X")):
            with self.subTest(before=before):
                values = {"InstallLocation": str(self.root) + "\\",
                          "DisplayName": before, "DisplayVersion": "1.4"}

                def set_value(key, name, reserved, value_type, value):
                    values[name] = value

                with (patch.object(winreg, "OpenKey") as open_key,
                      patch.object(winreg, "QueryValueEx", side_effect=lambda _, name: (values[name], winreg.REG_SZ)),
                      patch.object(winreg, "SetValueEx", side_effect=set_value) as write):
                    updates.sync_windows_app_version(self.root, "1.4")
                    open_key.assert_not_called()
                    updates.sync_windows_app_version(self.root, "99.1")
                    open_key.assert_called_once_with(winreg.HKEY_LOCAL_MACHINE, updates.UNINSTALL_KEY, 0,
                                                     winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY)
                    self.assertEqual((values["DisplayName"], values["DisplayVersion"]), (after, "99.1"))
                    write.reset_mock()
                    updates.sync_windows_app_version(self.root, "99.1")
                    write.assert_not_called()
                    values["InstallLocation"] = str(self.root / "another installation")
                    with self.assertRaises(VPNError):
                        updates.sync_windows_app_version(self.root, "99.1")
                    write.assert_not_called()

    @windows_only
    def test_startup_cleans_only_older_versions_after_commit_and_retries_busy_files(self):
        releases = ("1.3", "1.4", "1.5", "1.6")
        paths = {release: updates.version_exe(self.root, release) for release in releases}
        for exe in paths.values():
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"runtime")
        keep = self.root / "versions" / "notes.txt"
        keep.write_text("notes")
        config = self.root / "catalog-source.json"
        config.write_text("{}")
        marker = self.root / "current-version.txt"
        marker.write_text("1.4\n", encoding="ascii")
        logs = []
        real_remove = updates.shutil.rmtree
        failed_once = False

        def remove(folder):
            nonlocal failed_once
            self.assertEqual(updates.current_version(self.root), "1.5")
            self.assertIn(folder, (paths["1.3"].parent, paths["1.4"].parent))
            if not failed_once:
                failed_once = True
                raise PermissionError("Previous updater is still running")
            real_remove(folder)

        with (patch.object(updates, "sync_windows_app_version") as sync,
              patch.object(updates.shutil, "rmtree", side_effect=remove) as cleanup,
              patch.object(updates.time, "sleep") as retry):
            updates.maintain_installation(self.root, "1.5", logs.append)
            cleanup.assert_not_called()
            sync.assert_not_called()
            self.assertTrue(all(exe.is_file() for exe in paths.values()))

            marker.write_text("1.5\n", encoding="ascii")
            updates.maintain_installation(self.root, "1.5", logs.append)
            sync.assert_called_once_with(self.root, "1.5")
            retry.assert_called_once()

        self.assertFalse(paths["1.3"].parent.exists())
        self.assertFalse(paths["1.4"].parent.exists())
        self.assertTrue(paths["1.5"].is_file())
        self.assertTrue(paths["1.6"].is_file())
        self.assertEqual(keep.read_text(), "notes")
        self.assertEqual(config.read_text(), "{}")
        self.assertCountEqual(logs, ["已清理旧版本 V1.3", "已清理旧版本 V1.4"])

    @windows_only
    def test_switch_commits_on_healthy_start_and_keeps_old_on_failure(self):
        for healthy, registry_error in ((False, False), (True, False), (True, True)):
            with self.subTest(healthy=healthy, registry_error=registry_error), TemporaryDirectory() as tmp:
                root = Path(tmp)
                cache = root / "updates"
                cache.mkdir()
                old = updates.version_exe(root, APP_VERSION)
                old.parent.mkdir(parents=True)
                old.write_bytes(b"old runtime")
                (root / "current-version.txt").write_text(f"{APP_VERSION}\n")
                archive = cache / "update.zip"
                manifest = self.package(archive)
                (cache / "manifest.json").write_text(json.dumps(manifest))
                starts = []
                def extract(path, tool, staging):
                    with ZipFile(path) as source:
                        source.extractall(staging)
                    return staging / "VPN-X", tuple(Path(name).relative_to("VPN-X")
                                                    for name in updates.archive_files(path))
                def launch(args, **kwargs):
                    starts.append(args)
                    self.assertEqual(updates.current_version(root), APP_VERSION)
                    child = Mock()
                    child.poll.return_value = None if healthy else 1
                    if healthy and args[1] == "--update-health":
                        (cache / f"health-{args[2]}").write_bytes(b"ready")
                    return child

                def sync_version(install_root, release):
                    self.assertEqual(updates.current_version(install_root), release)
                    if registry_error:
                        raise PermissionError("Registry is read-only")

                process = Mock(spec=["Close"])
                # A retry can encounter files written before the previous launch failed.
                stale = updates.version_exe(root, "99.1").parent / "unverified.dll"
                stale.parent.mkdir()
                stale.write_bytes(b"stale runtime")
                with (patch.object(updates, "trust_key", self.key.public_key().public_bytes_raw),
                      patch.object(updates, "extract_package", extract),
                      patch.object(updates.win32api, "OpenProcess", return_value=process),
                      patch.object(updates.win32event, "WaitForSingleObject", return_value=updates.win32event.WAIT_OBJECT_0),
                      patch.object(updates, "check_runtime") as check, patch.object(subprocess, "Popen", launch),
                      patch.object(updates, "sync_windows_app_version", side_effect=sync_version) as sync):
                    notify = Mock()
                    self.assertEqual(updates.apply_pending(root, 98765, notify), 0 if healthy else 1)
                    notify.assert_not_called()
                    process.Close.assert_called_once_with()
                    self.assertEqual(check.call_args.args[0], stale.parent)
                self.assertFalse(stale.exists())
                self.assertEqual(updates.current_version(root), "99.1" if healthy else APP_VERSION)
                self.assertEqual(old.read_bytes(), b"old runtime")
                if healthy:
                    sync.assert_called_once_with(root, "99.1")
                    self.assertEqual(len(starts), 1)
                else:
                    sync.assert_not_called()
                    self.assertEqual(starts[-1], [str(old), "--update-failed",
                                                 "启动新版失败：新版在确认启动前退出（退出码 1）"])
                with (patch.object(updates, "trust_key", self.key.public_key().public_bytes_raw),
                      patch.object(updates, "sync_windows_app_version")):
                    updates.maintain_installation(root, updates.current_version(root), lambda _: None)
                self.assertEqual(old.parent.exists(), not healthy)
                self.assertEqual(archive.exists(), not healthy)
                self.assertEqual((cache / "manifest.json").exists(), not healthy)

    @windows_only
    def test_can_install_files_when_windows_blocks_staged_directory_rename(self):
        staging = self.root / "staging"
        staging.mkdir()
        source = staging / EXE_NAME
        source.write_bytes(b"runtime")
        target = self.root / "1.7"
        lock = win32file.CreateFile(str(source), win32con.GENERIC_READ, win32con.FILE_SHARE_READ,
                                    None, win32con.OPEN_EXISTING, 0, None)
        try:
            with self.assertRaises(PermissionError) as blocked:
                staging.rename(target)
            self.assertEqual(blocked.exception.winerror, 5)
            updates.write_version_files(staging, target, [Path(EXE_NAME)])
        finally:
            lock.Close()
        self.assertEqual((target / EXE_NAME).read_bytes(), b"runtime")

        lock = win32file.CreateFile(str(source), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None)
        try:
            with patch.object(updates.time, "sleep", side_effect=lambda _: lock.Close()) as wait:
                updates.write_version_files(staging, self.root / APP_VERSION, [Path(EXE_NAME)])
            wait.assert_called_once()
        finally:
            lock.Close()

    @windows_only
    def test_failed_rollback_launch_still_reports_the_original_failure(self):
        marker = self.root / "current-version.txt"
        marker.write_text(APP_VERSION, encoding="ascii")
        (self.root / "updates").mkdir()
        notify = Mock()
        with (patch.object(updates, "trust_key", self.key.public_key().public_bytes_raw),
              patch.object(updates.win32api, "OpenProcess", side_effect=pywintypes.error(87, "OpenProcess", "exited")),
              patch.object(subprocess, "Popen", side_effect=PermissionError(13, "denied", "private-path", 5))):
            self.assertEqual(updates.apply_pending(self.root, 98765, notify), 1)
        notify.assert_called_once_with("校验更新清单和更新包失败：所需文件或目录不存在\n"
                                       "重新启动原版本失败：拒绝访问（Windows 错误 5）")
        self.assertEqual(updates.current_version(self.root), APP_VERSION)
