"""Locate immutable resources separately from per-user state."""
import os
from pathlib import Path
import platform
import sys


WINDOWS = sys.platform == "win32"
FROZEN = getattr(sys, "frozen", False)
_machine = platform.machine().lower()
ARCH = {"amd64": "x86_64", "aarch64": "arm64"}.get(_machine, _machine)
APP_DIR = Path(sys.executable if FROZEN else __file__).resolve().parent
ASSETS = Path(getattr(sys, "_MEIPASS", APP_DIR))


def user_data_path():
    if WINDOWS:
        return Path(os.environ["LOCALAPPDATA"]) / "VPN-X"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "VPN-X"
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config.is_absolute():
        config = Path.home() / ".config"
    return config / "vpn-x"


def distribution_dir():
    if sys.platform == "darwin" and FROZEN and APP_DIR.parent.name == "Contents":
        return APP_DIR.parents[2]  # Folder containing VPN-X.app
    return APP_DIR


USER_DATA = user_data_path()
