"""Validate and unpack the signed updater's PyInstaller macOS bundle layout."""
from collections import deque
from pathlib import Path
import re
import shutil
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED
import zlib

from vpnx.core.catalog import SOURCE_FILENAME, VPNError
from vpnx.platform_paths import MAC_CACHE_KEY_FILENAME


APP = "VPN-X/VPN-X.app"
CONTENTS = f"{APP}/Contents"
EXECUTABLE = f"{CONTENTS}/MacOS/VPN-X"
PLIST = f"{CONTENTS}/Info.plist"
TARGET = "VPN-X/target.json"
MAX_ENTRIES = 5000
MAX_TOTAL = 1536 * 1024**2
MAX_FILE = 512 * 1024**2
PRIVATE = {
    SOURCE_FILENAME, MAC_CACHE_KEY_FILENAME, "settings.json", "restore.json", "restore.json.dpapi",
    "ai-key.json.dpapi", "ai-key.json.enc", "ai-key.personal.enc", "ai-usage.json",
    ".pass", "macos-key-passphrase.txt", "vpn-x.lock",
}
ZIP_ERRORS = (BadZipFile, OSError, EOFError, ValueError, RuntimeError, zlib.error)


def _unsafe(part):
    name = part.lower()
    return (not re.fullmatch(r"[a-zA-Z0-9_.+ -]{1,255}", part) or part.endswith((" ", "."))
            or name in PRIVATE or name.endswith((".vxp", ".key", ".p12", ".pfx"))
            or (name.endswith(".pem") and name not in ("cacert.pem", "codex-rejected-cas.pem")))


def _check_links(links, directories, files):
    # Resolve each component against the archive, including framework links such
    # as Versions/Current. A ".." following a link applies to its actual target.
    for name, target in links.items():
        parent = name.split("/")[:-1]
        pending = deque(target.split("/"))
        hops = 0
        while pending:
            part = pending.popleft()
            if part == ".":
                continue
            if part == "..":
                if len(parent) <= 3:  # VPN-X/VPN-X.app/Contents
                    raise VPNError("更新包中的符号链接越界")
                parent.pop()
                continue
            path = "/".join((*parent, part))
            if path in links:
                hops += 1
                if hops > 32:
                    raise VPNError("更新包中的符号链接循环或层数过多")
                pending.extendleft(reversed(links[path].split("/")))
            elif path in directories or (path in files and not pending):
                parent.append(part)
            else:
                raise VPNError("更新包中的符号链接指向无效路径")
        if name.startswith("/".join(parent) + "/"):
            raise VPNError("更新包中的符号链接指向上级目录")


def _plan(bundle):
    directories, files, links, seen = set(), {}, {}, set()
    total = 0
    if len(bundle.infolist()) > MAX_ENTRIES:
        raise VPNError("更新包文件数量过多")
    for entry in bundle.infolist():
        name = entry.filename.removesuffix("/")
        parts = name.split("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (entry.orig_filename != entry.filename or len(name) > 512 or len(parts) > 32
                or any(_unsafe(part) for part in parts)
                or not (name.startswith(CONTENTS + "/") or name == TARGET
                        or entry.is_dir() and name in ("VPN-X", APP, CONTENTS))
                # Only compression-level, data-descriptor and UTF-8 flags are supported.
                or entry.flag_bits & ~0x080E or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
            raise VPNError("更新包包含不安全的路径、用户配置或不支持的格式")
        if name in seen:
            raise VPNError("更新包包含重复路径")
        seen.add(name)
        directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
        total += entry.file_size
        if (total > MAX_TOTAL or not 0 <= entry.file_size <= MAX_FILE
                or entry.compress_type == ZIP_STORED and entry.compress_size != entry.file_size
                or entry.file_size > 300 * entry.compress_size):
            raise VPNError("更新包解压大小或压缩比超过限制")
        if entry.is_dir():
            if kind not in (0, stat.S_IFDIR) or entry.file_size:
                raise VPNError("更新包中的目录无效")
            directories.add(name)
        elif kind == stat.S_IFLNK:
            if not 0 < entry.file_size <= 1024 or entry.compress_size > 4096:
                raise VPNError("更新包中的符号链接长度无效")
            try:
                with bundle.open(entry) as source:
                    target = source.read(1025)
                if len(target) != entry.file_size:
                    raise BadZipFile("Unexpected link size")
                links[name] = target.decode("ascii")
            except ZIP_ERRORS as error:
                raise VPNError("无法读取更新包中的符号链接") from error
        elif kind in (0, stat.S_IFREG):
            files[name] = entry
        else:
            raise VPNError("更新包包含不支持的文件类型")

    paths = directories | seen
    if (len(paths) > MAX_ENTRIES or len({name.lower() for name in paths}) != len(paths)
            or directories.intersection(files) or directories.intersection(links)):
        raise VPNError("更新包包含冲突的文件、目录或符号链接")
    for name, limit in ((TARGET, 1024), (PLIST, 1024**2), (EXECUTABLE, MAX_FILE)):
        if name not in files or not 0 < files[name].file_size <= limit:
            raise VPNError("更新包缺少必要文件或文件大小无效")
    del files[TARGET]
    _check_links(links, directories, files)
    return directories - {"VPN-X", APP}, files, links


def validate(bundle):
    _plan(bundle)


def extract(bundle, destination):
    """Create one new .app in the caller's private staging directory."""
    directories, files, links = _plan(bundle)
    destination = Path(destination)
    for parent in destination.absolute().parents:
        if parent.is_symlink():
            # macOS itself aliases /var and /tmp to their locations under /private.
            if parent in (Path("/var"), Path("/tmp")) and parent.resolve() == Path("/private") / parent.name:
                continue
            raise VPNError("更新暂存目录不能使用符号链接")
    try:
        destination.mkdir(mode=0o700)
    except OSError as error:
        raise VPNError("无法新建更新应用目录") from error

    try:
        # Create real directories and files exclusively. No write ever traverses
        # a link from the archive, regardless of ZIP member order.
        for name in sorted(directories):
            (destination / name.removeprefix(APP + "/")).mkdir(mode=0o755)
        for name, entry in files.items():
            path = destination / name.removeprefix(APP + "/")
            with bundle.open(entry) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output, length=256 * 1024)
                if output.tell() != entry.file_size:
                    raise BadZipFile("Unexpected file size")
            permissions = (entry.external_attr >> 16) & 0o755 or 0o644
            path.chmod(permissions | (0o100 if name == EXECUTABLE else 0))
        for name, target in links.items():
            (destination / name.removeprefix(APP + "/")).symlink_to(target)
    except ZIP_ERRORS as error:
        shutil.rmtree(destination, ignore_errors=True)
        raise VPNError("无法安全解压 macOS 更新包") from error
