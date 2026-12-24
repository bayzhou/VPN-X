"""Exercise Unix launch decisions without requesting privileges or changing routes."""
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from catalog import VPNError
import platform_paths
import unix_runtime


class UnixRuntimeTests(unittest.TestCase):
    def test_core_permissions_and_quoted_paths(self):
        with (TemporaryDirectory() as folder, patch.object(os, "geteuid", return_value=501, create=True),
              patch.object(sys, "platform", "darwin")):
            root = Path(folder) / "Jane's VPN-X"
            exe = root / "clash" / "mihomo"
            normal = unix_runtime.core_command(exe, root, False)
            self.assertEqual(normal[0], "/bin/sh")
            elevated = unix_runtime.core_command(exe, root, True)
            self.assertEqual(elevated[0], "/usr/bin/osascript")
            self.assertEqual(shlex.split(elevated[-1]), normal)
            with (patch.object(sys, "platform", "linux"), patch.object(Path, "exists", return_value=True),
                  patch("unix_runtime.shutil.which", return_value="/usr/bin/pkexec")):
                self.assertEqual(unix_runtime.core_command(exe, root, True), ["/usr/bin/pkexec", *normal])
                self.assertEqual(unix_runtime.core_command(exe, root, False), normal)
            with patch.object(sys, "platform", "linux"), patch.object(Path, "exists", return_value=False):
                with self.assertRaisesRegex(VPNError, "/dev/net/tun"):
                    unix_runtime.core_command(exe, root, True)

    def test_user_data_and_mac_distribution_paths(self):
        with (TemporaryDirectory() as folder, patch.object(platform_paths, "WINDOWS", False),
              patch.object(sys, "platform", "linux"), patch.dict(os.environ, XDG_CONFIG_HOME=folder)):
            self.assertEqual(platform_paths.user_data_path(), Path(folder) / "vpn-x")
            app = Path(folder) / "VPN-X.app" / "Contents" / "MacOS"
            with (patch.object(sys, "platform", "darwin"), patch.object(platform_paths, "FROZEN", True),
                  patch.object(platform_paths, "APP_DIR", app)):
                self.assertEqual(platform_paths.distribution_dir(), Path(folder))
                self.assertEqual(platform_paths.user_data_path(),
                                 Path.home() / "Library" / "Application Support" / "VPN-X")

    @unittest.skipIf(sys.platform == "win32", "POSIX process and FIFO")
    def test_closing_the_lease_stops_the_private_core(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root / "fake-core"
            exe.write_text("#!/bin/sh\nexec /bin/sleep 30\n", encoding="utf-8")
            exe.chmod(0o700)
            process, lease = unix_runtime.start_core(exe, root, False)
            try:
                with self.assertRaises(unix_runtime.subprocess.TimeoutExpired):
                    process.wait(timeout=0.2)
                lease.close()
                process.wait(timeout=4)
            finally:
                unix_runtime.stop_core(process, root, lease)
