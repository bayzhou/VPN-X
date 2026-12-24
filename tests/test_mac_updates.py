"""Isolated tests for macOS rollback and the one-time legacy runtime cleanup."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from vpnx.core.catalog import VPNError
from vpnx.services import mac_updates, updates


@unittest.skipUnless(os.name == "posix", "POSIX directory permissions")
class MacUpdates(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.app = self.root / "VPN-X.app"
        self.app.mkdir()
        (self.app / "old").touch()
        self.work = mac_updates._workdir(self.app)

    def test_cleanup_ignores_untrusted_manifest_paths(self):
        cache = self.root / "updates"
        cache.mkdir()
        archive = cache / "update.zip"
        archive.touch()
        manifest = cache / "manifest.json"
        manifest.symlink_to(self.app / "old")
        with patch.object(updates, "trust_key") as key:
            updates.remove_installed_package(self.root, "1.9", self.fail)
            self.assertTrue(manifest.is_symlink())
            manifest.unlink()
            manifest.write_bytes(bytes(16385))
            updates.remove_installed_package(self.root, "1.9", self.fail)
            key.assert_not_called()
        self.assertTrue(archive.is_file())
        self.assertTrue(manifest.is_file())

    def test_native_exchange_and_rollback(self):
        if sys.platform != "darwin":
            self.skipTest("requires renamex_np")

        def fail(executable):
            self.assertEqual(executable, self.app / mac_updates.MAIN)
            self.assertTrue((self.app / "new").exists())
            raise VPNError("failed to start")

        with self.assertRaisesRegex(VPNError, "failed to start"):
            with mac_updates.staged_bundle(self.app) as candidate:
                candidate.mkdir()
                (candidate / "new").touch()
                mac_updates.activate(self.app, candidate, fail)
        self.assertTrue((self.app / "old").exists())
        self.assertFalse(self.work.exists())

    def test_failed_rollback_never_discards_the_only_backup(self):
        def interrupted(app, candidate):
            if (candidate / "old").exists():
                raise OSError("rollback failed")
            swap = self.root / "swap"
            app.rename(swap)
            candidate.rename(app)
            swap.rename(candidate)

        def fail(_):
            raise VPNError("early exit")

        with patch.object(mac_updates, "exchange", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "rollback failed"):
                with mac_updates.staged_bundle(self.app) as candidate:
                    candidate.mkdir()
                    mac_updates.activate(self.app, candidate, fail)
        with self.assertRaises(VPNError):
            mac_updates._discard_stage(self.app)
        self.assertTrue((candidate / "old").exists())

    def test_refuse_concurrent_replacement_and_unrelated_staging_directories(self):
        with mac_updates.staged_bundle(self.app) as candidate:
            candidate.mkdir()
            self.app.rename(self.root / "original.app")
            self.app.mkdir()
            (self.app / "user").touch()
            with self.assertRaises(VPNError):
                mac_updates.activate(self.app, candidate, lambda _: self.fail("must not launch"))
        self.assertTrue((self.app / "user").exists())
        with self.assertRaises(VPNError):
            mac_updates._discard_stage(self.app)

    def test_cleanup_retries_only_in_a_managed_directory(self):
        with mac_updates.staged_bundle(self.app) as candidate:
            candidate.mkdir()
            user = self.work / "keep"
            user.write_bytes(b"user")
        self.assertEqual(user.read_bytes(), b"user")
        user.unlink()
        mac_updates._discard_stage(self.app)
        self.assertFalse(self.work.exists())
        self.work.symlink_to(self.app, target_is_directory=True)
        with self.assertRaises(VPNError):
            mac_updates._discard_stage(self.app)
        self.assertTrue((self.app / "old").is_file())

    def test_only_remove_verified_legacy_runtime_and_obsolete_cache_files(self):
        runtime = self.root / "runtime"
        runtime.mkdir()
        legacy = runtime / "VPN-X-1.9"
        legacy.write_bytes(b"old")
        current = runtime / "current.json"
        key = Ed25519PrivateKey.generate()
        data = dict(platform="darwin", arch="universal2", version="1.9",
                    url="https://example.invalid/update.zip", size=99, sha256="0"*64,
                    executable_sha256=hashlib.sha256(b"old").hexdigest())
        data["signature"] = base64.b64encode(key.sign(updates.signing_bytes(data))).decode()
        public = key.public_key().public_bytes_raw()
        current.write_text(json.dumps(data))
        unrelated = runtime / "VPN-X-1.7"
        unrelated.write_bytes(b"not an installed runtime")
        cache = self.root / "updates"
        cache.mkdir()
        partial = cache / ("a"*24 + ".part")
        health = cache / ("health-" + "b"*24)
        keep = cache / "notes.part"
        for p in (partial, health, keep):
            p.touch()
        with (patch.object(sys, "platform", "darwin"), patch.object(updates, "ARCH", "arm64"),
              patch.object(mac_updates, "installed_bundle", return_value=self.app)):
            mac_updates.clean_legacy_runtime(self.root, "1.8", public)
            self.assertTrue(legacy.is_file())
            legacy.write_bytes(b"modified")
            mac_updates.clean_legacy_runtime(self.root, "1.9", public)
            self.assertTrue(current.exists())
            self.assertTrue(legacy.is_file())
            legacy.write_bytes(b"old")
            mac_updates.maintain(self.root, "1.9", public)
        self.assertFalse(current.exists())
        self.assertFalse(legacy.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(list(cache.iterdir()), [keep])
