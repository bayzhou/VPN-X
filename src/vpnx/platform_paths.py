"""Locate immutable resources separately from per-user state."""
import os
from pathlib import Path
import platform
import sys


WINDOWS = sys.platform == "win32"
FROZEN = getattr(sys, "frozen", False)
_machine = platform.machine().lower()
ARCH = {"amd64": "x86_64", "aarch64": "arm64"}.get(_machine, _machine)
PACKAGE_DIR = Path(__file__).resolve().parent
# Native tools are prepared at the checkout root. Qt resources ship in the package.
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else PACKAGE_DIR.parents[1]
ASSETS = Path(sys._MEIPASS) if FROZEN else PACKAGE_DIR / "assets"
MAC_CACHE_KEY_FILENAME = "local-data-key.bin"


def mac_cache_key_path():
    """Only a personal Mac bundle supplies a key. Never look beside the app."""
    if sys.platform == "darwin" and FROZEN and APP_DIR.parent.name == "Contents":
        path = APP_DIR.parent / "Resources" / MAC_CACHE_KEY_FILENAME
        if path.is_file() and not path.is_symlink():
            return path
    return None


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
        from vpnx.core.catalog import SOURCE_FILENAME

        resources = APP_DIR.parent / "Resources"
        if (resources / SOURCE_FILENAME).is_file():
            return resources
        # Legacy archives put the source beside the app in a dedicated folder.
        # Never treat a shared Applications folder as a VPN-X distribution.
        folder = APP_DIR.parents[2]
        if folder.name.casefold() == "applications" and folder.parent in (Path("/"), Path.home()):
            return None
        return folder
    return APP_DIR


USER_DATA = user_data_path()
