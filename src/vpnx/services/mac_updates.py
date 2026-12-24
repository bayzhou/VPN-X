"""Replace a macOS application in place, retaining the old bundle until startup succeeds."""
from contextlib import contextmanager, suppress
import ctypes
import hashlib
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys

from vpnx.core.catalog import SOURCE_FILENAME, VPNError, atomic
from vpnx.platform_paths import MAC_CACHE_KEY_FILENAME
from vpnx.services import updates


BUNDLE_ID = "com.bayzhou.vpnx"
MAIN = Path("Contents/MacOS/VPN-X")
RESOURCES = Path("Contents/Resources")
PUBLIC_KEY = "update-public-key.bin"


def validate_bundle(app, release, key):
    """Check the fixed paths before following any links or copying personal data."""
    for path in (app, app / "Contents", app / MAIN.parent, app / RESOURCES):
        if path.is_symlink() or not path.is_dir():
            raise VPNError("应用包目录无效")
    info = app / "Contents/Info.plist"
    public = app / RESOURCES / PUBLIC_KEY
    for path in (info, app / MAIN, public):
        if path.is_symlink() or not path.is_file():
            raise VPNError("应用包缺少必要文件或包含无效链接")
    if info.stat().st_size > 1024 * 1024:
        raise VPNError("应用版本信息过大")
    try:
        data = plistlib.loads(info.read_bytes())
    except (plistlib.InvalidFileException, ValueError, TypeError):
        raise VPNError("无法读取应用版本信息") from None
    if (not isinstance(data, dict) or data.get("CFBundleIdentifier") != BUNDLE_ID
            or data.get("CFBundleExecutable") != MAIN.name
            or data.get("CFBundleVersion") != release or data.get("CFBundleShortVersionString") != release):
        raise VPNError("应用标识或版本不匹配")
    if public.stat().st_size != 32 or public.read_bytes() != key:
        raise VPNError("更新公钥不匹配")


def installed_bundle(release, key):
    exe = Path(sys.executable)
    if not exe.is_absolute() or len(exe.parents) < 3 or exe.parents[2].suffix != ".app":
        raise VPNError("请先将新版 VPN-X.app 安装到可写的应用程序目录")
    app = exe.parents[2]
    if exe != app / MAIN:
        raise VPNError("应用启动位置无效")
    validate_bundle(app, release, key)
    if not os.access(app.parent, os.W_OK | os.X_OK):
        raise VPNError("安装目录只读，请将 VPN-X.app 移到有写入权限的应用程序目录")
    return app


def codesign(app, *, sign=False):
    """Only re-seal local ad-hoc builds. Never strip an Apple developer signature."""
    def run(*args):
        return subprocess.run(["/usr/bin/codesign", *args, str(app)], capture_output=True,
                              timeout=60, check=True)
    if sign:
        if b"Signature=adhoc" not in run("--display", "--verbose=3").stderr.splitlines():
            raise VPNError("不能修改开发者签名的应用，请使用匹配的安装包")
        run("--force", "--sign", "-")
    run("--verify", "--deep", "--strict", "--all-architectures")


def preserve_personal_files(installed, candidate):
    """The distribution defaults and the cache key stay local. User overrides live outside the app."""
    changed = False
    for filename, limit in ((SOURCE_FILENAME, 32768), (MAC_CACHE_KEY_FILENAME, 32)):
        src = installed / RESOURCES / filename
        dest = candidate / RESOURCES / filename
        if dest.is_symlink() or dest.exists():
            raise VPNError("通用更新包不应包含个人配置")
        if src.is_symlink():
            raise VPNError("个人配置不能是符号链接")
        if not src.exists():
            continue
        if not src.is_file() or src.stat().st_size > limit:
            raise VPNError("原应用内的个人配置无效")
        data = src.read_bytes()
        if filename == MAC_CACHE_KEY_FILENAME and len(data) != 32:
            raise VPNError("原应用内的缓存密钥无效")
        candidate.chmod(0o700)
        atomic(dest, data)
        changed = True
    if changed:
        codesign(candidate, sign=True)


def exchange(app, candidate):
    # Darwin's RENAME_SWAP exchanges two non-empty directories in one filesystem operation.
    swap = ctypes.CDLL(None, use_errno=True).renamex_np
    swap.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    swap.restype = ctypes.c_int
    if swap(os.fsencode(app), os.fsencode(candidate), 0x00000002):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _workdir(app):
    # One bounded slot per application and user. No globbing in Applications.
    return app.with_name(f".{app.name}.vpnx-update-{os.getuid()}")


def _identity(app):
    info = app.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise VPNError("安装目录已被替换")
    return f"{info.st_dev}:{info.st_ino}".encode()


def _owner(app):
    return os.fsencode(app) + b"\0" + _identity(app)


def _discard_stage(app):
    work = _workdir(app)
    if work.is_symlink():
        raise VPNError("更新暂存目录不能是符号链接")
    if not work.exists():
        return
    info = work.stat()
    marker = work / "owner"
    backup = work / "VPN-X.app"
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096
            or marker.read_bytes() != _owner(app)
            or backup.is_symlink() or any(p not in (marker, backup) for p in work.iterdir())):
        raise VPNError("无法确认更新暂存目录的归属，已保留原文件")
    if backup.exists():
        shutil.rmtree(backup)
    marker.unlink()
    work.rmdir()


@contextmanager
def staged_bundle(app):
    """Run preflight inside the context. The caller activates only after all checks pass."""
    _discard_stage(app)
    work = _workdir(app)
    work.mkdir(mode=0o700)
    marker = work / "owner"
    try:
        marker.write_bytes(_owner(app))
    except (OSError, VPNError):
        with suppress(OSError):
            work.rmdir()
        raise
    candidate = work / "VPN-X.app"
    try:
        yield candidate
    finally:
        # Cleanup is only allowed while the known-good bundle is at the install path.
        # A failed rollback leaves a mismatched marker, even across future restarts.
        with suppress(OSError, VPNError):
            _discard_stage(app)


def activate(app, candidate, confirm):
    marker = _workdir(app) / "owner"
    previous, new = _identity(app), _identity(candidate)
    if (candidate != marker.parent / "VPN-X.app" or marker.is_symlink()
            or marker.read_bytes() != os.fsencode(app) + b"\0" + previous):
        raise VPNError("自检期间安装目录发生变化，已停止更新")

    def check_swap():
        if _identity(app) != new or _identity(candidate) != previous:
            raise VPNError("替换期间应用目录发生变化，已保留备份")

    exchange(app, candidate)
    check_swap()
    try:
        confirm(app / MAIN)
    except BaseException:
        check_swap()
        exchange(app, candidate)
        raise
    check_swap()
    # Commit only after the new process signals it is healthy. Once committed a
    # transient deletion failure is safe to retry during the next startup.
    atomic(marker, _owner(app))


def clean_legacy_runtime(root, release, key):
    """Retire only the old updater's versioned files, never unrelated user state."""
    folder = root / "runtime"
    if folder.is_symlink() or not folder.is_dir():
        return
    current = folder / "current.json"
    active = updates.version(release)
    if current.is_symlink() or not current.is_file() or current.stat().st_size > 16384:
        return
    try:
        previous = updates.verify_manifest(current.read_bytes(), key)
    except VPNError:
        return
    if updates.version(previous.version) > active:
        return
    legacy = folder / f"VPN-X-{previous.version}"
    if legacy.is_symlink():
        return
    if legacy.exists():
        if not legacy.is_file():
            return
        with legacy.open("rb") as binary:
            if hashlib.file_digest(binary, "sha256").hexdigest() != previous.executable_sha256:
                return
        legacy.unlink()
    current.unlink()
    if not any(folder.iterdir()):
        folder.rmdir()


def maintain(root, release, key):
    app = installed_bundle(release, key)
    _discard_stage(app)
    clean_legacy_runtime(root, release, key)
    cache = root / "updates"
    if cache.is_dir() and not cache.is_symlink():
        for file in cache.iterdir():
            if (re.fullmatch(r"[0-9a-f]{24}\.part|health-[0-9a-f]{24}", file.name)
                    and not file.is_symlink() and file.is_file()):
                file.unlink()
