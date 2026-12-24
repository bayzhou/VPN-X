"""Exercise the update bundle layout without running any archived binary."""
from io import BytesIO
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import warnings
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from vpnx.core.catalog import VPNError
from vpnx.services import mac_archive as mac


ROOT = "VPN-X/VPN-X.app/Contents"
RESOURCES = ROOT + "/Resources"
FRAMEWORK = ROOT + "/Frameworks/Kit.framework"
BASE = [
    ("VPN-X/target.json", b"{}"),
    (ROOT + "/Info.plist", b"plist"),
    (ROOT + "/MacOS/VPN-X", b"app", stat.S_IFREG | 0o755),
]


def archive(entries):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as bundle, warnings.catch_warnings():
        warnings.filterwarnings("ignore", "Duplicate name", UserWarning)
        for name, data, *mode in entries:
            if mode:
                name = ZipInfo(name)
                name.create_system = 3
                name.external_attr = mode[0] << 16
            bundle.writestr(name, data)
    return ZipFile(stream)


def link(name, target):
    return name, target, stat.S_IFLNK | 0o777


class MacArchiveTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.dest = self.folder / "VPN-X.app"

    def reject(self, entries):
        with archive(entries) as bundle:
            with self.assertRaises(VPNError):
                mac.validate(bundle)
            with self.assertRaises(VPNError):
                mac.extract(bundle, self.dest)
        self.assertFalse(self.dest.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX bundle permissions and symlinks")
    def test_framework_links_before_files_and_preserved_modes(self):
        entries = [
            ("VPN-X/", b""), ("VPN-X/VPN-X.app/", b""), (ROOT + "/", b""),
            link(RESOURCES + "/Kit", "../Frameworks/Kit.framework/Kit"),
            link(FRAMEWORK + "/Kit", "Versions/Current/Kit"),
            link(FRAMEWORK + "/Versions/Current", "A"),
            (FRAMEWORK + "/Versions/A/Kit", b"framework", stat.S_IFREG | 0o4755),
            (RESOURCES + "/certifi/cacert.pem", b"CA", stat.S_IFREG | 0o644),
            (RESOURCES + "/update-public-key.bin", bytes(32)),
            (RESOURCES + "/empty/", b""),
        ] + BASE
        with archive(entries) as bundle:
            self.assertIsNone(mac.validate(bundle))
            self.assertIsNone(mac.extract(bundle, self.dest))
        contents = self.dest / "Contents"
        alias = contents / "Resources/Kit"
        self.assertTrue(alias.is_symlink())
        self.assertEqual(os.readlink(alias), "../Frameworks/Kit.framework/Kit")
        self.assertEqual(alias.read_bytes(), b"framework")
        self.assertEqual(stat.S_IMODE(alias.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((contents / "MacOS/VPN-X").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((contents / "Resources/certifi/cacert.pem").stat().st_mode), 0o644)
        self.assertTrue((contents / "Resources/empty").is_dir())
        self.assertEqual(list(self.dest.iterdir()), [contents])

    def test_required_regular_files(self):
        for entry in BASE:
            others = [item for item in BASE if item is not entry]
            with self.subTest(name=entry[0]):
                self.reject(others)
                self.reject(others + [(entry[0], b"")])
                self.reject(others + [link(entry[0], "Info.plist")])
                self.reject(BASE + [entry])

    def test_extraneous_paths_and_personal_material(self):
        for name in ("extra", "VPN-X/extra", "VPN-X/VPN-X.app/extra", "/" + ROOT + "/a",
                     RESOURCES + "/../unsafe", ROOT + "//file", ROOT + "/./file", ROOT + "/a\\b",
                     ROOT + "/x:y", RESOURCES + "/CATALOG-SOURCE.json", RESOURCES + "/local-data-key.bin",
                     RESOURCES + "/settings.json", RESOURCES + "/ai-key.personal.enc",
                     RESOURCES + "/secrets/other.vxp", RESOURCES + "/macOS-key-passphrase.txt",
                     RESOURCES + "/signing.pem"):
            with self.subTest(name=name):
                self.reject(BASE + [(name, b"bad")])

    def test_collisions_include_implicit_directories_and_links_in_either_order(self):
        for pair in (
            [(ROOT + "/macos/another", b"x")],
            [(ROOT + "/INFO.PLIST", b"x")],
            [(ROOT + "/Info.plist/child", b"x")],
            [link(RESOURCES, "MacOS"), (RESOURCES + "/file", b"x")],
            [(RESOURCES + "/", b""), (RESOURCES, b"bad")],
        ):
            for entries in (BASE + pair, pair[::-1] + BASE):
                with self.subTest(pair=pair):
                    self.reject(entries)

    def test_invalid_link_targets(self):
        for value in (b"", b"\xff", b"../Info.plist\x00", b"/tmp", b"C:\\file",
                      b"../../../outside", b"../../target.json", b"absent", b"../Info.plist/file",
                      b"self", b"..", b"x" * 1025):
            with self.subTest(value=value[:30]):
                self.reject(BASE + [link(RESOURCES + "/self", value)])
        self.reject(BASE + [link(ROOT + "/A", "B"), link(ROOT + "/B", "A")])
        # The first link resolves to a shallower directory. Resolve it before "..".
        self.reject(BASE + [link(FRAMEWORK + "/alias", "../../MacOS"),
                            link(RESOURCES + "/bad", "../Frameworks/Kit.framework/alias/../../Info.plist")])

    def test_unsupported_types_encryption_and_size_limits(self):
        self.reject(BASE + [(ROOT + "/fifo", b"", stat.S_IFIFO | 0o600)])
        self.reject(BASE + [link(RESOURCES + "/", "../MacOS")])
        self.reject(BASE + [(ROOT + "/bomb", b"z" * 8192)])
        for attr, value in (("flag_bits", 1), ("compress_size", 0), ("file_size", mac.MAX_FILE + 1),
                            ("orig_filename", mac.EXECUTABLE + "\0hidden")):
            with self.subTest(attr=attr), archive(BASE) as bundle:
                setattr(bundle.getinfo(mac.EXECUTABLE), attr, value)
                with self.assertRaises(VPNError):
                    mac.validate(bundle)
        with patch.object(mac, "MAX_TOTAL", 9):
            self.reject(BASE)
        with patch.object(mac, "MAX_ENTRIES", 2):
            self.reject(BASE)

    def test_existing_destination_and_corrupt_payload(self):
        self.dest.mkdir()
        sentinel = self.dest / "keep"
        sentinel.write_bytes(b"existing")
        with archive(BASE) as bundle, self.assertRaises(VPNError):
            mac.extract(bundle, self.dest)
        self.assertEqual(sentinel.read_bytes(), b"existing")
        second = self.folder / "second.app"
        with archive(BASE) as bundle, self.assertRaises(VPNError):
            bundle.getinfo(mac.EXECUTABLE).CRC ^= 1
            mac.extract(bundle, second)
        self.assertFalse(second.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX staging links")
    def test_staging_directory_cannot_be_a_link(self):
        linked = self.folder / "staging"
        linked.symlink_to(self.folder, target_is_directory=True)
        (self.folder / "nested").mkdir()
        for parent in (linked, linked / "nested"):
            with archive(BASE) as bundle, self.assertRaises(VPNError):
                mac.extract(bundle, parent / self.dest.name)
            self.assertFalse((parent / self.dest.name).exists())
