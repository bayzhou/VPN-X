"""Exercise the native packaging layout without installing or invoking a proxy."""
import gzip
import json
import os
from pathlib import Path
import plistlib
import stat
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts import build_unix, prepare_unix
from vpnx.app_info import APP_VERSION, RELEASE_NAME
from vpnx.core.catalog import CatalogSource, SOURCE_FILENAME, VPNError
from vpnx.platform_paths import MAC_CACHE_KEY_FILENAME


class UnixBuildTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.object(build_unix, "ROOT", self.root))
        self.enterContext(patch.object(build_unix, "ARCH", "arm64"))
        self.ssl_resource = self.root / "codex-rejected-cas.pem"
        self.enterContext(patch.object(build_unix, "SSL_RESOURCE", self.ssl_resource))
        self.enterContext(patch.object(build_unix.sys, "platform", "linux"))
        self.run = self.enterContext(patch.object(build_unix.subprocess, "run", side_effect=self.fake_run))
        self.signed_sources = []
        self.signed_keys = []
        self.source = CatalogSource("https://example.com/catalog.vxp", "private-source-key")
        self.source.save(self.root / SOURCE_FILENAME)
        self.assets = self.root / "src" / "vpnx" / "assets"
        for filename in (self.assets / "logo.ico", self.assets / "macos/AppIcon.icns", self.assets / "vpnx-guide.md",
                         "src/vpnx/__main__.py", "clash/mihomo",
                         "clash/resources/Country.mmdb", "clash/resources/geosite.dat",
                         ".pass", "settings.json", "catalog.vxp"):
            path = self.root / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("test input", encoding="utf-8")
        (self.root / "clash" / "mihomo").chmod(0o755)
        self.output = self.root / "artifacts"

    def fake_run(self, args, **kwargs):
        if "--sign" in args:
            source = Path(args[-1]) / "Contents" / "Resources" / SOURCE_FILENAME
            self.signed_sources.append(CatalogSource.load(source) if source.is_file() else None)
            key = source.with_name(MAC_CACHE_KEY_FILENAME)
            self.signed_keys.append(key.read_bytes() if key.is_file() else None)
            signature = Path(args[-1]) / "Contents" / "_CodeSignature" / "CodeResources"
            signature.parent.mkdir(exist_ok=True)
            signature.write_bytes(b"personal" if source.is_file() else b"clean")
        if "PyInstaller" not in args:
            return
        self.assertEqual(args[args.index("--paths") + 1], str(self.root / "src"))
        self.assertEqual(args[-1], str(self.root / "src/vpnx/__main__.py"))
        self.assertEqual(kwargs["cwd"], self.root)
        if "--target-arch" in args:
            core = Path(args[args.index("--add-binary") + 1].removesuffix(":clash"))
            self.assertEqual(core.parts[-2:], ("clash", "mihomo"))
            self.assertEqual(core.read_bytes(), b"universal core")
            self.assertNotEqual(core, self.root / "clash/mihomo")
        dist = Path(args[args.index("--distpath") + 1])
        dist.mkdir()
        if "--onefile" in args:
            (dist / "VPN-X").write_bytes(b"standalone")
        elif "--onedir" in args:
            (dist / "VPN-X").mkdir()
            contents = dist / "VPN-X.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "Resources").mkdir()
            for arg in args:
                if arg.endswith(f"{build_unix.PUBLIC_KEY}:."):
                    (contents / "Resources" / build_unix.PUBLIC_KEY).write_bytes(Path(arg[:-2]).read_bytes())
            (contents / "Info.plist").write_bytes(plistlib.dumps({}))
            (contents / "MacOS" / "VPN-X").write_bytes(b"bundle")
            (contents / "MacOS" / "VPN-X").chmod(0o755)
            if os.name == "posix":
                (contents / "Frameworks" / "clash").mkdir(parents=True)
                (contents / "Frameworks" / "clash" / "mihomo").write_bytes(b"core")
                (contents / "Resources" / "clash").symlink_to("../Frameworks/clash", target_is_directory=True)
                (contents / "Resources" / "mihomo").symlink_to("../Frameworks/clash/mihomo")

    def check_update(self, platform, arch="arm64", public_key=None):
        update = self.output / f"{RELEASE_NAME}-{platform}-{arch}-Update.zip"
        with ZipFile(update) as bundle:
            self.assertEqual(json.loads(bundle.read("VPN-X/target.json")),
                             {"version": APP_VERSION, "platform": platform, "arch": arch})
            if platform == "linux":
                self.assertCountEqual(bundle.namelist(), ["VPN-X/VPN-X", "VPN-X/target.json"])
                self.assertEqual(bundle.read("VPN-X/VPN-X"), b"standalone")
                return
            contents = "VPN-X/VPN-X.app/Contents"
            for name in bundle.namelist():
                self.assertTrue(name == "VPN-X/target.json" or name.startswith(contents + "/"))
                self.assertNotIn(Path(name).name, (SOURCE_FILENAME, MAC_CACHE_KEY_FILENAME))
            self.assertEqual(bundle.read(f"{contents}/MacOS/VPN-X"), b"bundle")
            self.assertEqual(bundle.read(f"{contents}/_CodeSignature/CodeResources"), b"clean")
            info = plistlib.loads(bundle.read(f"{contents}/Info.plist"))
            self.assertEqual(info["CFBundleVersion"], APP_VERSION)
            self.assertEqual(info["CFBundleShortVersionString"], APP_VERSION)
            key = f"{contents}/Resources/{build_unix.PUBLIC_KEY}"
            if public_key:
                self.assertEqual(bundle.read(key), public_key.read_bytes())
            else:
                self.assertNotIn(key, bundle.namelist())
            if os.name == "posix":
                self.assertTrue(bundle.getinfo(f"{contents}/MacOS/VPN-X").external_attr >> 16 & 0o111)
                self.assertEqual(bundle.read(f"{contents}/Frameworks/clash/mihomo"), b"core")
                self.check_mac_links(bundle, contents)

    def check_mac_links(self, bundle, contents):
        resources = f"{contents}/Resources"
        for name, target in (("clash", b"../Frameworks/clash"), ("mihomo", b"../Frameworks/clash/mihomo")):
            info = bundle.getinfo(f"{resources}/{name}")
            self.assertTrue(stat.S_ISLNK(info.external_attr >> 16))
            self.assertEqual(bundle.read(info), target)
        self.assertNotIn(f"{resources}/clash/mihomo", bundle.namelist())

    def test_prepare_stages_native_core_and_data_at_repo_root(self):
        def download(url, target, digest):
            if target.suffix == ".gz":
                self.assertIn("mihomo-linux-arm64-", url)
                target.write_bytes(gzip.compress(b"test core"))
            else:
                target.write_bytes(target.name.encode())

        with (patch.object(prepare_unix, "ROOT", self.root),
              patch.object(prepare_unix, "ARCH", "arm64"),
              patch.object(prepare_unix, "download", side_effect=download),
              patch.object(prepare_unix.requests, "get") as request):
            request.return_value.json.return_value = {"assets": [
                {"name": name, "browser_download_url": f"https://example.invalid/{name}", "digest": "sha256:test"}
                for name in ("geosite.dat", "country.mmdb")
            ]}
            prepare_unix.prepare()
        self.assertEqual((self.root / "clash/mihomo").read_bytes(), b"test core")
        for name in ("geosite.dat", "Country.mmdb"):
            self.assertEqual((self.root / "clash/resources" / name).read_bytes(), name.encode())

    def test_prepare_universal2_uses_both_pins_and_preserves_existing_native_data(self):
        def download(url, target, digest):
            target.write_bytes(gzip.compress(b"test core"))

        def lipo(args, check):
            self.assertTrue(check)
            self.assertEqual(args[0], "/usr/bin/lipo")
            if "-create" in args:
                self.assertEqual([args[i + 1] for i, value in enumerate(args) if value == "-arch"],
                                 ["arm64", "x86_64"])
                Path(args[args.index("-output") + 1]).write_bytes(b"universal core")

        self.run.side_effect = lipo
        with (patch.object(prepare_unix, "ROOT", self.root),
              patch.object(prepare_unix.sys, "platform", "darwin"),
              patch.object(prepare_unix, "ARCH", "arm64"),
              patch.object(prepare_unix, "download", side_effect=download) as fetch,
              patch.object(prepare_unix.requests, "get") as request):
            prepare_unix.prepare(universal2=True)
        request.assert_not_called()
        self.assertCountEqual([(call.args[1].name, call.args[2]) for call in fetch.call_args_list],
                              [(f"mihomo-{name}-{prepare_unix.VERSION}.gz", digest)
                               for (system, _), (name, digest) in prepare_unix.CORES.items() if system == "darwin"])
        self.assertEqual(self.run.call_args.args[0][-3:], ["-verify_arch", "arm64", "x86_64"])
        self.assertEqual((self.root / "clash/mihomo-universal2").read_bytes(), b"universal core")
        for name in ("mihomo", "resources/Country.mmdb", "resources/geosite.dat"):
            self.assertEqual((self.root / "clash" / name).read_bytes(), b"test input")

    def test_universal2_requires_mac_and_a_separate_core(self):
        with self.assertRaises(SystemExit):
            prepare_unix.prepare(universal2=True)
        with self.assertRaises(VPNError):
            build_unix.build(self.output, universal2=True)
        with patch.object(build_unix.sys, "platform", "darwin"), self.assertRaisesRegex(VPNError, "mihomo-universal2"):
            build_unix.build(self.output, universal2=True)
        self.run.assert_not_called()

    def test_universal2_uses_fat_core_and_host_arch_for_runtime_check(self):
        core = self.root / "clash/mihomo-universal2"
        core.write_bytes(b"universal core")
        core.chmod(0o755)
        public_key = self.root / "public.bin"
        public_key.write_bytes(bytes(32))
        with patch.object(build_unix.sys, "platform", "darwin"):
            build_unix.build(self.output, public_key=public_key, universal2=True)
        commands = [call.args[0] for call in self.run.call_args_list if "PyInstaller" in call.args[0]]
        self.assertEqual(len(commands), 1)
        for command in commands:
            self.assertEqual(command[command.index("--target-arch") + 1], "universal2")
        checks = [call.args[0] for call in self.run.call_args_list if "--check-update" in call.args[0]]
        self.assertEqual([check[4] for check in checks], ["arm64"])
        self.assertTrue((self.output / f"{RELEASE_NAME}-darwin-universal2.zip").is_file())
        self.assertEqual((self.root / "clash/mihomo").read_bytes(), b"test input")
        self.check_update("darwin", "universal2", public_key)

    def test_masked_linux_build_collects_only_explicit_files(self):
        build_unix.build(self.output)
        command = self.run.call_args_list[0].args[0]
        data = {command[i + 1] for i, arg in enumerate(command) if arg == "--add-data"}
        self.assertEqual(data, {f"{self.assets / 'logo.ico'}:.", f"{self.assets / 'vpnx-guide.md'}:.",
                                f"{self.root / 'clash/resources/geosite.dat'}:clash/resources",
                                f"{self.root / 'clash/resources/Country.mmdb'}:clash/resources"})
        self.assertIn(f"{self.root / 'clash/mihomo'}:clash", command)
        self.assertIn("--onefile", command)
        self.assertNotIn("keyring", command)
        self.assertEqual([call.args[0][-1] for call in self.run.call_args_list[1:]],
                         ["--check-startup", "--check-clash"])
        self.assertFalse((self.output / SOURCE_FILENAME).exists())
        with open_tar(self.output / f"{RELEASE_NAME}-linux-arm64.tar.gz") as bundle:
            self.assertEqual([f.name for f in bundle.getmembers() if f.isfile()], ["VPN-X/VPN-X"])
        self.check_update("linux")

    def test_optional_ssl_resource_is_collected_when_present(self):
        self.ssl_resource.write_bytes(b"test resource")
        build_unix.build(self.output)
        command = self.run.call_args_list[0].args[0]
        data = [command[i + 1] for i, arg in enumerate(command) if arg == "--add-data"]
        self.assertIn(f"{self.ssl_resource}:.", data)

    def test_masked_mac_archive_contains_only_the_app(self):
        with patch.object(build_unix.sys, "platform", "darwin"):
            build_unix.build(self.output)
        commands = [call.args[0] for call in self.run.call_args_list if "PyInstaller" in call.args[0]]
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertNotIn("--onefile", command)
        self.assertIn("--onedir", command)
        self.assertIn("--windowed", command)
        self.assertNotIn("--target-arch", command)
        self.assertEqual(command[command.index("--exclude-module") + 1], "keyring")
        self.assertEqual(command[command.index("--icon") + 1], str(self.assets / "macos/AppIcon.icns"))
        checks = [call.args[0] for call in self.run.call_args_list if call.args[0][-1].startswith("--check-")]
        self.assertEqual([cmd[-1] for cmd in checks], ["--check-startup", "--check-clash"])
        self.assertEqual(Path(checks[-1][0]).parts[-4:], ("VPN-X.app", "Contents", "MacOS", "VPN-X"))
        self.assertFalse((self.output / SOURCE_FILENAME).exists())
        self.assertEqual(self.signed_keys, [None])
        with ZipFile(self.output / f"{RELEASE_NAME}-darwin-arm64.zip") as bundle:
            self.assertEqual({name.split("/")[0] for name in bundle.namelist()}, {"VPN-X.app"})
            self.assertEqual(bundle.read("VPN-X.app/Contents/MacOS/VPN-X"), b"bundle")
            self.assertFalse(any(SOURCE_FILENAME in name for name in bundle.namelist()))
            self.assertFalse(any(MAC_CACHE_KEY_FILENAME in name for name in bundle.namelist()))
            if os.name == "posix":
                self.check_mac_links(bundle, "VPN-X.app/Contents")
        self.check_update("darwin")

    def test_mac_update_rejects_preexisting_personal_files(self):
        app = self.root / "VPN-X.app"
        resources = app / "Contents" / "Resources"
        resources.mkdir(parents=True)
        for filename in (SOURCE_FILENAME, MAC_CACHE_KEY_FILENAME):
            with self.subTest(filename=filename), patch.object(build_unix.sys, "platform", "darwin"):
                private = resources / filename
                private.write_bytes(b"private")
                with self.assertRaisesRegex(VPNError, "个人"):
                    build_unix.write_update(app, self.root / "update.zip")
                private.unlink()

    @unittest.skipUnless(os.name == "posix", "Unix symlinks")
    def test_mac_update_rejects_absolute_and_escaping_links(self):
        app = self.root / "VPN-X.app"
        resources = app / "Contents" / "Resources"
        resources.mkdir(parents=True)
        for target in (str(resources), "../../../outside"):
            with self.subTest(target=target), patch.object(build_unix.sys, "platform", "darwin"):
                link = resources / "invalid"
                link.symlink_to(target)
                with self.assertRaisesRegex(VPNError, "链接"):
                    build_unix.write_update(app, self.root / "update.zip")
                link.unlink()

    def test_mac_embedded_source_is_signed_with_app_and_excluded_from_update(self):
        source = CatalogSource(self.source.url, self.source.key, "https://example.com/update.json")
        path = self.root / SOURCE_FILENAME
        source.save(path)
        public_key = self.root / "public.bin"
        public_key.write_bytes(bytes(32))
        with patch.object(build_unix.sys, "platform", "darwin"):
            with self.assertRaisesRegex(VPNError, "update-public-key"):
                build_unix.build(self.output, embed_catalog_source=path)
            self.run.assert_not_called()
            build_unix.build(self.output, embed_catalog_source=path, public_key=public_key)
        for call in self.run.call_args_list:
            if "PyInstaller" in call.args[0]:
                for private_name in (SOURCE_FILENAME, MAC_CACHE_KEY_FILENAME):
                    self.assertFalse(any(private_name in value for value in call.args[0]))
        self.assertEqual(self.signed_sources, [None, source])
        self.assertFalse((self.output / SOURCE_FILENAME).exists())
        resource = f"VPN-X.app/Contents/Resources/{SOURCE_FILENAME}"
        key_path = f"VPN-X.app/Contents/Resources/{MAC_CACHE_KEY_FILENAME}"
        key = (self.output / key_path).read_bytes()
        self.assertEqual(len(key), 32)
        self.assertEqual(self.signed_keys, [None, key])
        self.assertEqual(CatalogSource.load(self.output / resource), source)
        archive = self.output / f"{RELEASE_NAME}-darwin-arm64.zip"
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.output / key_path).stat().st_mode), 0o600)
            for private in (archive, self.output / "VPN-X.app", self.output / resource):
                self.assertEqual(private.stat().st_mode & 0o077, 0)
        with ZipFile(archive) as bundle:
            self.assertEqual({name.split("/")[0] for name in bundle.namelist()}, {"VPN-X.app"})
            self.assertEqual([name for name in bundle.namelist() if SOURCE_FILENAME in name], [resource])
            self.assertEqual(bundle.read(resource), (self.output / resource).read_bytes())
            self.assertEqual(bundle.read(key_path), key)
            self.assertEqual(bundle.read("VPN-X.app/Contents/_CodeSignature/CodeResources"), b"personal")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(bundle.getinfo(key_path).external_attr >> 16), 0o600)
        self.check_update("darwin", public_key=public_key)

    def test_personal_mac_builds_generate_independent_cache_keys(self):
        with patch.object(build_unix.sys, "platform", "darwin"):
            for _ in range(2):
                build_unix.build(self.output, embed_catalog_source=self.root / SOURCE_FILENAME)
        self.assertEqual(self.signed_keys[::2], [None, None])
        self.assertNotEqual(*self.signed_keys[1::2])

    def test_embedded_source_requires_mac_and_excludes_sidecar(self):
        path = self.root / SOURCE_FILENAME
        with self.assertRaises(VPNError):
            build_unix.build(self.output, embed_catalog_source=path)
        with patch.object(build_unix.sys, "platform", "darwin"), self.assertRaises(VPNError):
            build_unix.build(self.output, catalog_source=path, embed_catalog_source=path)
        self.run.assert_not_called()

    def test_sidecar_with_update_url_still_requires_public_key(self):
        path = self.root / SOURCE_FILENAME
        CatalogSource(self.source.url, self.source.key, "https://example.com/update.json").save(path)
        for platform in ("darwin", "linux"):
            with (self.subTest(platform=platform), patch.object(build_unix.sys, "platform", platform),
                  self.assertRaises(VPNError)):
                build_unix.build(self.output, catalog_source=path)
        self.run.assert_not_called()

    def test_mac_source_beside_application_and_never_embedded_in_update(self):
        with patch.object(build_unix.sys, "platform", "darwin"):
            public_key = self.root / "public.bin"
            public_key.write_bytes(bytes(32))
            build_unix.build(self.output, self.root / SOURCE_FILENAME, public_key)
            command = self.run.call_args_list[0].args[0]
            self.assertTrue(any(value.endswith("update-public-key.bin:.") for value in command))
            identities = [call.args[0] for call in self.run.call_args_list if "--check-update" in call.args[0]]
            self.assertEqual(len(identities), 1)
            for check in identities:
                self.assertEqual(check[2:], [APP_VERSION, "darwin", "arm64", public_key.read_bytes().hex()])
            self.assertFalse(any(SOURCE_FILENAME in value for value in command))
            self.assertEqual(CatalogSource.load(self.output / SOURCE_FILENAME), self.source)
            self.assertEqual(self.signed_sources, [None])
            self.assertEqual(self.signed_keys, [None])
            with ZipFile(self.output / f"{RELEASE_NAME}-darwin-arm64.zip") as bundle:
                self.assertEqual(bundle.read("VPN-X/VPN-X.app/Contents/MacOS/VPN-X"), b"bundle")
                self.assertIn("VPN-X/catalog-source.json", bundle.namelist())
                info = plistlib.loads(bundle.read("VPN-X/VPN-X.app/Contents/Info.plist"))
                self.assertEqual(info["CFBundleShortVersionString"], APP_VERSION)
            self.check_update("darwin", public_key=public_key)

    def test_invalid_key_or_stale_private_source_blocks_masked_build(self):
        with self.assertRaises(VPNError):
            build_unix.build(self.output, public_key=self.assets / "logo.ico")
        self.source.save(self.output / SOURCE_FILENAME)
        with self.assertRaises(VPNError):
            build_unix.build(self.output)
        self.run.assert_not_called()
