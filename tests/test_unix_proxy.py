"""Exercise native proxy transactions against simulated command output only."""
import ast
import json
import unittest
from unittest.mock import patch

from vpnx.core.catalog import VPNError
from vpnx.platforms import unix_proxy as proxy


DIRECT = (["office.example"], ["10.20.30.40"])


class UnixProxyTests(unittest.TestCase):
    def setUp(self):
        # No test in this module may invoke the host's real network configuration.
        block = patch.object(proxy.subprocess, "run", side_effect=AssertionError("unexpected native command"))
        block.start()
        self.addCleanup(block.stop)

    def test_desktop_detection_and_headless_tun(self):
        with patch.object(proxy.sys, "platform", "linux"), patch.dict(proxy.os.environ, {}, clear=True):
            self.assertEqual(proxy.prepare_proxy(1234, DIRECT, enable=False), ({}, {}))
            proxy.set_proxy({}, {})
            proxy.restore_proxy({}, {})
            with self.assertRaisesRegex(VPNError, "TUN"):
                proxy.prepare_proxy(1234, DIRECT)
            with patch.object(proxy.shutil, "which", return_value="/bin/tool"):
                proxy.os.environ["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"
                self.assertEqual(proxy._desktop(), "gnome")
                proxy.os.environ["XDG_CURRENT_DESKTOP"] = "KDE"
                self.assertEqual(proxy._desktop(), "kde6")

    def test_gnome_rollback_retry_and_external_changes(self):
        settings = {"mode": "auto", "http.use-authentication": False, "ignore-hosts": ["internal.example"],
                    "ftp.host": "legacy.example"}
        for protocol in ("http", "https", "socks"):
            settings[protocol + ".host"] = ""
            settings[protocol + ".port"] = 0
        original = settings.copy()
        fail = True

        def run(exe, action, schema, name, *args):
            self.assertEqual(exe, "gsettings")
            key = (schema.removeprefix("org.gnome.system.proxy") + "." + name).lstrip(".")
            if action == "get":
                return "false" if settings[key] is False else repr(settings[key])
            settings[key] = ast.literal_eval(args[0])
            if fail and key == "https.port" and settings[key] == 1234:
                raise VPNError("simulated failure after write")

        with patch.object(proxy, "_desktop", return_value="gnome"), patch.object(proxy, "_run", run):
            before, after = json.loads(json.dumps(proxy.prepare_proxy(1234, DIRECT)))
            self.assertEqual(settings, original)
            with self.assertRaisesRegex(VPNError, "simulated"):
                proxy.set_proxy(before, after)
            self.assertEqual(settings, original)
            fail = False
            proxy.set_proxy(before, after)
            proxy.set_proxy(before, after)
            self.assertEqual(settings["mode"], "manual")
            self.assertEqual(settings["http.port"], 1234)
            self.assertIn("internal.example", settings["ignore-hosts"])
            self.assertIn("*.office.example", settings["ignore-hosts"])
            self.assertIn("10.20.30.40", settings["ignore-hosts"])
            settings["ignore-hosts"] = ["external.example"]
            proxy.restore_proxy(before, after)
            proxy.restore_proxy(before, after)
            self.assertEqual(settings, dict(original, **{"ignore-hosts": ["external.example"]}))
            before, after = proxy.prepare_proxy(1234, DIRECT)
            proxy.set_proxy(before, after)
            settings["http.port"] = 3210
            proxy.restore_proxy(before, after)
            self.assertEqual(settings["mode"], "manual")
            self.assertEqual(settings["http.host"], "127.0.0.1")
            self.assertEqual(settings["http.port"], 3210)

    def test_gnome_prevents_unintended_authentication(self):
        with (patch.object(proxy, "_desktop", return_value="gnome"),
              patch.object(proxy, "_read", side_effect=lambda backend, service, key: key == "http.use-authentication")):
            with self.assertRaisesRegex(VPNError, "认证"):
                proxy.prepare_proxy(1234, DIRECT)

    def test_gnome_tun_only_updates_mode_and_rejects_stale_snapshot(self):
        with (patch.object(proxy, "_desktop", return_value="gnome"),
              patch.object(proxy, "_run", side_effect=["'auto'", "'manual'"]) as run):
            before, after = proxy.prepare_proxy(1234, DIRECT, enable=False)
            self.assertEqual(after["services"][""], {"mode": "none"})
            with self.assertRaisesRegex(VPNError, "其他程序"):
                proxy.set_proxy(before, after)
            self.assertTrue(all(call.args[1] == "get" for call in run.call_args_list))

    def test_kde_restores_absent_keys_and_notifies(self):
        config = {"ProxyType": "2", "httpProxy": "http://old.example:8000"}
        original = config.copy()
        signals = []

        def run(exe, *args):
            if exe == "dbus-send":
                signals.append(args)
                return
            key = args[args.index("--key") + 1]
            if exe == "kreadconfig6":
                return config.get(key, args[-1])
            self.assertEqual(exe, "kwriteconfig6")
            if args[-1] == "--delete":
                del config[key]
            else:
                config[key] = args[-1]

        with patch.object(proxy, "_desktop", return_value="kde6"), patch.object(proxy, "_run", run):
            before, after = proxy.prepare_proxy(7890, DIRECT)
            proxy.set_proxy(before, after)
            self.assertEqual(config["httpProxy"], "http://127.0.0.1:7890")
            self.assertEqual(config["ProxyType"], "1")
            self.assertIn("office.example", config["NoProxyFor"])
            proxy.restore_proxy(before, after)
            self.assertEqual(config, original)
            self.assertEqual(len(signals), 2)

    def test_mac_skips_disabled_services_and_retains_changed_endpoint(self):
        servers = {name: "Enabled: No\nServer: \nPort: 0\nAuthenticated Proxy Enabled: 0"
                   for name in proxy._MAC_PROXIES}
        bypass = ["intranet.example"]
        authenticated = False

        def run(exe, action, service=None, *args):
            self.assertEqual(exe, "/usr/sbin/networksetup")
            if action == "-listallnetworkservices":
                return "An asterisk denotes a disabled service.\nWi-Fi\n*USB LAN"
            self.assertEqual(service, "Wi-Fi")
            if action == "-getproxyautodiscovery":
                return "Auto Proxy Discovery: Off"
            if action == "-getautoproxyurl":
                return "URL: (null)\nEnabled: No"
            if action == "-getproxybypassdomains":
                return "\n".join(bypass)
            if action == "-setproxybypassdomains":
                bypass[:] = args
            elif action.startswith("-get"):
                return servers[action[4:]].replace("Enabled: 0", "Enabled: 1") if authenticated else servers[action[4:]]
            elif action.endswith("state"):
                self.assertEqual(args, ("off",))
                key = action[4:-5]
                servers[key] = servers[key].replace("Enabled: Yes", "Enabled: No")
            else:
                server, port = args
                servers[action[4:]] = f"Enabled: Yes\nServer: {server}\nPort: {port or 0}\nAuthenticated Proxy Enabled: 0"

        with patch.object(proxy.sys, "platform", "darwin"), patch.object(proxy, "_run", run):
            before, after = proxy.prepare_proxy(1234, DIRECT)
            proxy.set_proxy(before, after)
            self.assertIn("*.office.example", bypass)
            servers["webproxy"] = servers["webproxy"].replace("127.0.0.1", "external.example")
            proxy.restore_proxy(before, after)
            self.assertIn("Server: external.example", servers["webproxy"])
            self.assertIn("Enabled: No", servers["securewebproxy"])
            self.assertEqual(bypass, ["intranet.example"])
            authenticated = True
            with self.assertRaisesRegex(VPNError, "认证"):
                proxy.prepare_proxy(1234, DIRECT)
