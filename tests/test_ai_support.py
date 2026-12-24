import base64
from datetime import date
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from vpnx import platform_paths
from vpnx.core.catalog import (
    CatalogSource, DEFAULT_AI_MODEL, VPNError, decode_catalog, decode_catalog_details,
    encrypt, protect, validate_ai_model,
)
from vpnx.services.ai_support import (
    DAILY_LIMIT, DailyQuota, cloud_answer, key_file, load_ai_config, local_answer,
    read_topics, restore_ai_config, save_ai_config,
)


def memory_keyring():
    store = Mock()
    entries = {}
    store.get_password.side_effect = lambda service, account: entries.get((service, account))
    store.set_password.side_effect = lambda service, account, value: entries.update({(service, account): value})
    return store


class AISupportTests(unittest.TestCase):
    def mac_bundle(self, path):
        self.enterContext(patch.object(platform_paths, "FROZEN", True))
        app = path / "VPN-X.app" / "Contents"
        self.enterContext(patch.object(platform_paths, "APP_DIR", app / "MacOS"))
        key = app / "Resources" / platform_paths.MAC_CACHE_KEY_FILENAME
        key.parent.mkdir(parents=True)
        key.write_bytes(bytes(range(32)))
        return key

    def test_vxp_preserves_key_under_encryption_and_legacy_payload_still_loads(self):
        rows = [{"name": "Example", "url": "https://example.test/subscribe"}]
        password = "local-catalog-password"
        key = "sk-test-example-secret"
        model = "deepseek-v4-pro"
        encrypted = encrypt(rows, password, {"mode": "rule"}, ai_key=key, ai_model=model)
        self.assertNotIn(key.encode(), encrypted)
        vendors, settings, restored, selected = decode_catalog_details(encrypted, password)
        self.assertEqual((vendors[0].name, settings, restored, selected), ("Example", {"mode": "rule"}, key, model))
        self.assertEqual(decode_catalog(encrypted, password), (vendors, settings))
        self.assertEqual(decode_catalog_details(encrypt(rows, password, ai_key=key), password)[2:], (key, DEFAULT_AI_MODEL))
        self.assertEqual(decode_catalog_details(encrypt(rows, password), password)[2:], ("", DEFAULT_AI_MODEL))
        with self.assertRaises(VPNError):
            validate_ai_model("bad model\nname")

    def test_local_key_storage_is_encrypted_and_bound_to_source(self):
        # Windows uses DPAPI. macOS gets a test bundle, Linux an in-memory store.
        with TemporaryDirectory() as tmp, patch("vpnx.core.catalog._credential_store", return_value=memory_keyring()):
            path = Path(tmp)
            if sys.platform == "darwin":
                self.mac_bundle(path)
            key = "sk-test-local-secret"
            save_ai_config(path, "source-a", key, "deepseek-v4-pro")
            self.assertNotIn(key.encode(), key_file(path).read_bytes())
            self.assertEqual(load_ai_config(path, "source-a"), (key, "deepseek-v4-pro"))
            self.assertEqual(load_ai_config(path, "source-b"), ("", DEFAULT_AI_MODEL))
            save_ai_config(path, "source-a", "")
            self.assertEqual(load_ai_config(path, "source-a"), ("", DEFAULT_AI_MODEL))

    def test_unix_credentials_reuse_the_native_key_and_reject_tampering(self):
        for platform in ("darwin", "linux"):
            store = memory_keyring()
            with (self.subTest(platform=platform), TemporaryDirectory() as folder, patch.object(sys, "platform", platform),
                  patch("vpnx.core.catalog._credential_store", return_value=store)):
                if platform == "darwin":
                    key = self.mac_bundle(Path(folder))
                first = protect(b"example")
                second = protect(b"example")
                self.assertNotEqual(first, second)
                self.assertEqual(protect(first.encode(), decode=True), b"example")
                self.assertEqual(protect(second, decode=True), b"example")
                damaged = bytearray(base64.b64decode(first))
                damaged[-1] ^= 1
                with self.assertRaises(VPNError):
                    protect(base64.b64encode(damaged), decode=True)
                if platform == "darwin":
                    self.assertEqual(store.mock_calls, [])
                    key.unlink()
                else:
                    store.set_password.assert_called_once()
                    self.assertEqual(len(base64.b64decode(store.set_password.call_args.args[2])), 32)
                missing = memory_keyring()
                with patch("vpnx.core.catalog._credential_store", return_value=missing), self.assertRaises(VPNError):
                    protect(first, decode=True)
                missing.set_password.assert_not_called()

    @patch.object(sys, "platform", "darwin")
    def test_mac_migrates_and_rotates_cache_from_matching_vxp_without_keychain(self):
        with TemporaryDirectory() as tmp, patch("vpnx.core.catalog._credential_store") as credentials:
            data = Path(tmp)
            key = self.mac_bundle(data)
            source = CatalogSource("https://example.test/a.vxp", "test-catalog-password")
            old = data / "ai-key.json.enc"
            old.write_bytes(b"legacy-keychain-ciphertext")
            self.assertEqual(restore_ai_config(data, source), ("", DEFAULT_AI_MODEL))
            expected = "sk-example-case-only", "deepseek-v4-pro"
            cache = data / f"subscriptions-{source.identity()}.vxp"
            cache.write_bytes(encrypt([{"name": "Example", "url": "https://example.test/sub"}],
                                      source.key, ai_key=expected[0], ai_model=expected[1]))
            self.assertEqual(restore_ai_config(data, source), expected)
            first = key_file(data).read_bytes()
            self.assertNotIn(expected[0].encode(), first)
            with patch("vpnx.services.ai_support.decode_catalog_details", side_effect=AssertionError):
                self.assertEqual(restore_ai_config(data, source), expected)
            other = CatalogSource("https://example.test/b.vxp", source.key)
            self.assertEqual(restore_ai_config(data, other), ("", DEFAULT_AI_MODEL))
            key.write_bytes(bytes(reversed(range(32))))
            self.assertEqual(restore_ai_config(data, source), expected)
            self.assertNotEqual(key_file(data).read_bytes(), first)
            self.assertEqual(load_ai_config(data, source.identity()), expected)
            self.assertEqual(old.read_bytes(), b"legacy-keychain-ciphertext")
            key.unlink()
            key_file(data).unlink()
            self.assertEqual(restore_ai_config(data, source), expected)
            self.assertFalse(key_file(data).exists())
            credentials.assert_not_called()

    @patch.object(sys, "platform", "darwin")
    def test_mac_rejects_external_or_invalid_cache_keys(self):
        with TemporaryDirectory() as tmp, patch("vpnx.core.catalog._credential_store") as credentials:
            data = Path(tmp)
            key = self.mac_bundle(data)
            for bad in (b"", bytes(31), bytes(33)):
                key.write_bytes(bad)
                with self.assertRaises(VPNError):
                    protect(b"example")
            key.unlink()
            sibling = data / key.name
            sibling.write_bytes(bytes(32))
            with self.assertRaises(VPNError):
                protect(b"example")
            key.symlink_to(sibling)
            with self.assertRaises(VPNError):
                protect(b"example")
            credentials.assert_not_called()

    def test_locked_keyring_does_not_write_or_replace_credentials(self):
        with (TemporaryDirectory() as tmp, patch.object(sys, "platform", "linux"),
              patch("vpnx.core.catalog._credential_store", side_effect=RuntimeError("locked"))):
            path = Path(tmp)
            with self.assertRaises(VPNError):
                save_ai_config(path, "source", "sk-test-local-secret")
            self.assertFalse(key_file(path).exists())
            key_file(path).write_bytes(b"existing ciphertext")
            with self.assertRaises(VPNError):
                save_ai_config(path, "source", "sk-test-local-secret")
            self.assertEqual(key_file(path).read_bytes(), b"existing ciphertext")

    def test_quota_is_persistent_and_rolls_over_on_next_local_day(self):
        with TemporaryDirectory() as tmp:
            day = Mock(return_value=date(2026, 11, 20))
            quota = DailyQuota(Path(tmp), day)
            self.assertEqual(quota.remaining(), DAILY_LIMIT)
            for _ in range(100):
                quota.reserve()
            reopened = DailyQuota(Path(tmp), day)
            with self.assertRaises(VPNError):
                reopened.reserve()
            day.return_value = date(2026, 11, 21)
            self.assertEqual(reopened.remaining(), DAILY_LIMIT)

    def test_exact_help_answer_is_local_and_cloud_context_is_small_and_redacted(self):
        topics = read_topics()
        self.assertIn("系统代理", local_answer("没有网怎么办？", topics))
        for question in ("如何使用xpn-x", "如何使用 VPN-X？", "VPN-X 怎么用"):
            answer = local_answer(question, topics)
            self.assertIn("点击「一键启动」即可", answer)
            self.assertIn("不用填写任何配置", answer)
        self.assertIsNone(local_answer("TUN 有关的问题需要进一步分析", topics))
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        response = Mock(status_code=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = [json.dumps({"choices": [{"message": {"content": "连接正常"}}]}).encode()]
        session.post.return_value = response
        key = "sk-test-remote-secret"
        secret = "private-password"
        with patch("vpnx.services.ai_support.requests.Session", return_value=session):
            result = cloud_answer(key, f"TUN 有问题 {secret}", [("user", "too old"),
                                  ("assistant", "word" * 200), ("user", "https://private.example/token")],
                                  "代理运行中", topics, model="deepseek-v4-pro", secrets=(secret,))
        self.assertEqual(result, "连接正常")
        kwargs = session.post.call_args.kwargs
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {key}")
        data = kwargs["json"]
        self.assertEqual(data["model"], "deepseek-v4-pro")
        self.assertLessEqual(data["max_tokens"], 384)
        self.assertIn("相关指南", data["messages"][0]["content"])
        self.assertNotIn(secret, str(data))
        self.assertNotIn("private.example", str(data))
        self.assertNotIn("too old", str(data))
