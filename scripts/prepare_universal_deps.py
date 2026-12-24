"""Merge matching wheel binaries in a dedicated macOS universal2 build venv."""
from importlib.metadata import distributions
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory


ARCHES = {"arm64", "x86_64"}
LIPO = "/usr/bin/lipo"


def architectures(path):
    return set(subprocess.check_output([LIPO, "-archs", path], text=True).split())


def thin_files(site):
    for package in distributions(path=[str(site)]):
        for record in package.files or ():
            if record.suffix not in (".so", ".dylib"):
                continue
            path = site / record
            if record.is_absolute() or ".." in record.parts or path.resolve() != path:
                raise SystemExit(f"拒绝修改虚拟环境外的文件或符号链接：{record}")
            missing = ARCHES - architectures(path)
            if not missing:
                continue
            # Only allow a package name and an exact version, never a URL or pip option.
            pin = f"{package.name}=={package.version}"
            if len(missing) != 1 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9][A-Za-z0-9_.!+-]*", pin):
                raise SystemExit(f"无法合并 {pin} 的 {record}")
            yield missing.pop(), pin, record


def prepare():
    prefix = Path(sys.prefix).resolve()
    site = Path(sysconfig.get_path("platlib")).resolve()
    if (sys.platform != "darwin"
            or prefix == Path(sys.base_prefix).resolve() or not (prefix / "pyvenv.cfg").is_file()
            or not site.is_relative_to(prefix) or not ARCHES <= architectures(sys.executable)):
        raise SystemExit("请使用独立的 macOS universal2 Python 构建虚拟环境")

    files = list(thin_files(site))
    with TemporaryDirectory(prefix=".universal2-", dir=prefix) as folder:
        work = Path(folder)
        for arch in sorted({item[0] for item in files}):
            pins = sorted({pin for required, pin, _ in files if required == arch})
            subprocess.run(["/usr/bin/arch", "-" + arch, sys.executable, "-I", "-m", "pip", "--isolated",
                            "--disable-pip-version-check", "install", "--only-binary=:all:", "--no-deps",
                            "--no-compile", "--no-input", "--target", work / arch, *pins], check=True)

        # Prepare every replacement before changing any installed file.
        replacements = []
        for index, (arch, pin, record) in enumerate(files):
            current = site / record
            other = work / arch / record
            if not other.is_file() or other.resolve() != other or arch not in (slices := architectures(other)):
                raise SystemExit(f"{pin} 的 {arch} wheel 缺少匹配的二进制文件：{record}")
            if len(slices) > 1:
                part = work / f"slice-{index}"
                subprocess.run([LIPO, other, "-thin", arch, "-output", part], check=True)
                other = part
            merged = work / f"merged-{index}"
            subprocess.run([LIPO, "-create", current, other, "-output", merged], check=True)
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", merged], check=True)
            subprocess.run([LIPO, merged, "-verify_arch", "arm64", "x86_64"], check=True)
            shutil.copymode(current, merged)
            replacements.append((merged, current))
        for merged, current in replacements:
            merged.replace(current)
    print(f"已准备 macOS universal2 依赖，合并 {len(files)} 个二进制文件")


if __name__ == "__main__":
    prepare()
