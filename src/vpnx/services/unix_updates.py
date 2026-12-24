"""Install signed single-file builds without modifying a signed macOS app bundle."""
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile

from vpnx.app_info import APP_VERSION
from vpnx.core.catalog import VPNError, atomic
from vpnx.platform_paths import ARCH
from vpnx.services import updates


EXECUTABLE = "VPN-X/VPN-X"
TARGET = "VPN-X/target.json"


def _target(bundle):
    if len(bundle.infolist()) != 2 or set(bundle.namelist()) != {EXECUTABLE, TARGET}:
        raise VPNError("更新包必须且只能包含单文件应用和平台说明")
    for entry in bundle.infolist():
        if (entry.orig_filename != entry.filename or entry.flag_bits & 1
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise VPNError("更新包包含链接或不支持的文件类型")
    if (not 0 < bundle.getinfo(EXECUTABLE).file_size <= 1536 * 1024**2
            or not 0 < bundle.getinfo(TARGET).file_size <= 1024):
        raise VPNError("更新包中的文件大小超出限制")
    try:
        target = json.loads(bundle.read(TARGET))
    except (ValueError, RecursionError):
        raise VPNError("更新包的平台说明无效") from None
    if (not isinstance(target, dict) or set(target) != {"platform", "arch", "version"}
            or target["platform"] not in ("darwin", "linux")
            or not (target["arch"] in ("arm64", "x86_64")
                    or (target["platform"] == "darwin" and target["arch"] == "universal2"))):
        raise VPNError("更新包的平台说明无效")
    updates.version(target["version"])
    return target


def signing_metadata(bundle, release):
    """Bind the extracted executable to the signed manifest for future macOS launches."""
    target = _target(bundle)
    if target.pop("version") != release:
        raise VPNError("更新包版本和签名版本不一致")
    with bundle.open(EXECUTABLE) as binary:
        target["executable_sha256"] = hashlib.file_digest(binary, "sha256").hexdigest()
    return target


def validate_archive(bundle, item):
    target = _target(bundle)
    if not updates.compatible_target(target["platform"], target["arch"]):
        raise VPNError("更新包与当前系统或处理器架构不匹配")
    if item and (target["platform"], target["arch"]) != (item.platform, item.arch):
        raise VPNError("更新包和签名清单的平台或处理器架构不一致")
    if item and target["version"] != item.version:
        raise VPNError("更新包和签名清单的版本不一致")


def _environment():
    return dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")


def _matches(executable, item):
    if executable.is_symlink() or not executable.is_file():
        return False
    with executable.open("rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest() == item.executable_sha256


def forward_mac(root, args):
    # The original .app remains the signed launcher. Only a verified, newer version can take over.
    if args and args[0] in ("--apply-update", "--update-health", "--update-failed",
                            "--check-startup", "--check-clash", "--check-update"):
        return None
    runtime = root / "runtime"
    try:
        raw = (runtime / "current.json").read_bytes()
        item = updates.verify_manifest(raw, updates.trust_key())
        target = runtime / f"VPN-X-{item.version}"
        if (updates.version(item.version) > updates.version(APP_VERSION)
                and not runtime.is_symlink() and target != Path(sys.executable) and _matches(target, item)):
            os.execve(target, [str(target), *args], _environment())
    except (OSError, VPNError):
        # Retain a usable bundled application if the cached version is missing or cannot be verified.
        return None
    return None


def _wait_for_exit(pid):
    if pid <= 1 or pid == os.getpid():
        raise VPNError("原版本进程号无效")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.2)
    raise VPNError("原版本在 30 秒内未退出")


def _stage(archive, candidate, item, key):
    with ZipFile(archive) as bundle:
        validate_archive(bundle, item)
        with bundle.open(EXECUTABLE) as source, candidate.open("xb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
    if not _matches(candidate, item):
        raise VPNError("新版程序与签名清单中的摘要不匹配")
    candidate.chmod(0o700)
    checks = (["--check-update", item.version, sys.platform, ARCH, key.hex()],
              ["--check-startup"], ["--check-clash"])
    for arguments in checks:
        subprocess.run([str(candidate), *arguments], cwd=candidate.parent, timeout=60,
                       env=_environment(), check=True)


def _start_and_confirm(executable, cache, commit=None):
    nonce = secrets.token_hex(12)
    ready = cache / ("health-" + nonce)
    child = subprocess.Popen([str(executable), "--update-health", nonce], cwd=executable.parent,
                             env=_environment())
    try:
        deadline = time.monotonic() + 60
        while not ready.is_file() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        if child.poll() is not None:
            raise VPNError("新版程序在确认启动前退出")
        if not ready.is_file() or ready.read_bytes() != b"ready":
            raise VPNError("新版程序未能确认启动")
        if commit:
            commit()
    except Exception:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        raise
    finally:
        with suppress(OSError):
            ready.unlink(missing_ok=True)


def _activate_mac(candidate, old, item, raw, cache):
    runtime = candidate.parent.parent
    target = runtime / f"VPN-X-{item.version}"
    os.replace(candidate, target)
    try:
        _start_and_confirm(target, cache, lambda: atomic(runtime / "current.json", raw))
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if old == runtime / f"VPN-X-{APP_VERSION}":
        with suppress(OSError):
            old.unlink()


def _activate_linux(candidate, old, cache):
    # Keep a hard link outside staging until the new process confirms successful startup.
    backup = old.with_name(f".VPN-X-previous-{secrets.token_hex(12)}")
    candidate.chmod(old.stat().st_mode & 0o755)
    os.link(old, backup)
    try:
        os.replace(candidate, old)
    except Exception:
        backup.unlink()
        raise
    try:
        _start_and_confirm(old, cache)
    except Exception:
        os.replace(backup, old)
        raise
    with suppress(OSError):
        backup.unlink()


def apply(root, parent, notify_failure):
    old = Path(sys.executable).resolve()
    cache = root / "updates"
    stage = "等待原版本退出"
    original = None
    try:
        _wait_for_exit(parent)
        stage = "锁定更新目录"
        with updates.install_lock(root):
            original = old.stat()
            stage = "校验更新清单和更新包"
            if cache.is_symlink():
                raise VPNError("更新缓存目录不能使用符号链接")
            key = updates.trust_key()
            raw = (cache / "manifest.json").read_bytes()
            item = updates.verify_manifest(raw, key)
            archive = cache / "update.zip"
            if (updates.version(item.version) <= updates.version(APP_VERSION)
                    or not updates.package_matches(archive, item)):
                raise VPNError("更新包版本或完整性检查失败")
            stage = "检查安装目录"
            directory = root / "runtime" if sys.platform == "darwin" else old.parent
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink() or not os.access(directory, os.W_OK):
                raise VPNError("安装目录只读或不允许写入")
            with TemporaryDirectory(prefix=".vpn-x-update-", dir=directory, ignore_cleanup_errors=True) as tmp:
                candidate = Path(tmp) / "VPN-X"
                stage = "解压并检查新版程序"
                _stage(archive, candidate, item, key)
                stage = "切换并启动新版"
                if sys.platform == "darwin":
                    _activate_mac(candidate, old, item, raw, cache)
                else:
                    _activate_linux(candidate, old, cache)
            with suppress(OSError, VPNError):
                updates.remove_installed_package(root, item.version, lambda _: None)
    except Exception as error:
        detail = f"{stage}失败：{updates.failure_detail(error)}"
        if original is not None:
            try:
                if not os.path.samestat(original, old.stat()):
                    notify_failure(f"{detail}\n原版本未能恢复到安装位置，已保留备份。")
                    return 1
                subprocess.Popen([str(old), "--update-failed", detail], cwd=old.parent, env=_environment())
                return 1
            except OSError as restart_error:
                detail += f"\n重新启动原版本失败：{updates.failure_detail(restart_error)}"
        notify_failure(detail)
        return 1
    return 0
