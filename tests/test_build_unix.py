"""Exercise the native packaging layout without installing or invoking a proxy."""
import json
from pathlib import Path
import plistlib
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import build_unix
from app_info import APP_VERSION, RELEASE_NAME
from catalog import CatalogSource, SOURCE_FILENAME, VPNError


class UnixBuildTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.object(build_unix, "ROOT", self.root))
        self.enterContext(patch.object(build_unix, "ARCH", "arm64"))
        self.enterContext(patch.object(build_unix.sys, "platform", "linux"))
        self.run = self.enterContext(patch.object(build_unix.subprocess, "run", side_effect=self.fake_run))
        self.source = CatalogSource("https://example.com/catalog.vxp", "private-source-key")
        self.source.save(self.root / SOURCE_FILENAME)
        for filename in ("logo.ico", "vpnx-guide.md", "clash/mihomo", "clash/resources/Country.mmdb",
                         "clash/resources/geosite.dat", ".pass", "settings.json", "catalog.vxp"):
            path = self.root / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("test input", encoding="utf-8")
        (self.root / "clash" / "mihomo").chmod(0o755)
        self.output = self.root / "artifacts"

    def fake_run(self, args, **kwargs):
        if "PyInstaller" not in args:
            return
        dist = Path(args[args.index("--distpath") + 1])
        dist.mkdir()
        (dist / "VPN-X").write_bytes(b"standalone")
        if build_unix.sys.platform == "darwin":
            contents = dist / "VPN-X.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "Info.plist").write_bytes(plistlib.dumps({}))
            (contents / "MacOS" / "VPN-X").write_bytes(b"bundle")

    def check_update(self, platform):
        update = self.output / f"{RELEASE_NAME}-{platform}-arm64-Update.zip"
        with ZipFile(update) as bundle:
            self.assertCountEqual(bundle.namelist(), ["VPN-X/VPN-X", "VPN-X/target.json"])
            self.assertEqual(bundle.read("VPN-X/VPN-X"), b"standalone")
            self.assertEqual(json.loads(bundle.read("VPN-X/target.json")),
                             {"version": APP_VERSION, "platform": platform, "arch": "arm64"})

    def test_masked_linux_build_collects_only_explicit_files(self):
        build_unix.build(self.output)
        command = self.run.call_args_list[0].args[0]
        data = {command[i + 1] for i, arg in enumerate(command) if arg == "--add-data"}
        self.assertEqual(data, {f"{self.root / name}:{Path(name).parent}" for name in
                               ("logo.ico", "vpnx-guide.md", "clash/resources/geosite.dat",
                                "clash/resources/Country.mmdb")})
        self.assertIn(f"{self.root / 'clash/mihomo'}:clash", command)
        self.assertEqual([call.args[0][-1] for call in self.run.call_args_list[1:]],
                         ["--check-startup", "--check-clash"])
        self.assertFalse((self.output / SOURCE_FILENAME).exists())
        with open_tar(self.output / f"{RELEASE_NAME}-linux-arm64.tar.gz") as bundle:
            self.assertEqual([f.name for f in bundle.getmembers() if f.isfile()], ["VPN-X/VPN-X"])
        self.check_update("linux")

    def test_mac_source_beside_application_and_never_embedded_in_update(self):
        with patch.object(build_unix.sys, "platform", "darwin"):
            public_key = self.root / "public.bin"
            public_key.write_bytes(bytes(32))
            build_unix.build(self.output, self.root / SOURCE_FILENAME, public_key)
            command = self.run.call_args_list[0].args[0]
            self.assertTrue(any(value.endswith("update-public-key.bin:.") for value in command))
            self.assertFalse(any(SOURCE_FILENAME in value for value in command))
            self.assertEqual(CatalogSource.load(self.output / SOURCE_FILENAME), self.source)
            with ZipFile(self.output / f"{RELEASE_NAME}-darwin-arm64.zip") as bundle:
                self.assertEqual(bundle.read("VPN-X/VPN-X.app/Contents/MacOS/VPN-X"), b"bundle")
                self.assertIn("VPN-X/catalog-source.json", bundle.namelist())
                info = plistlib.loads(bundle.read("VPN-X/VPN-X.app/Contents/Info.plist"))
                self.assertEqual(info["CFBundleShortVersionString"], APP_VERSION)
            self.check_update("darwin")

    def test_invalid_key_or_stale_private_source_blocks_masked_build(self):
        with self.assertRaises(VPNError):
            build_unix.build(self.output, public_key=self.root / "logo.ico")
        self.source.save(self.output / SOURCE_FILENAME)
        with self.assertRaises(VPNError):
            build_unix.build(self.output)
        self.run.assert_not_called()
