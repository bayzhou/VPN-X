"""Build a native VPN-X application, distribution archive and signed-update input."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from app_info import APP_NAME, APP_VERSION, RELEASE_NAME
from catalog import CatalogSource, SOURCE_FILENAME, VPNError
from platform_paths import ARCH


ROOT = Path(__file__).resolve().parent
PUBLIC_KEY = "update-public-key.bin"


def freeze(work, public_key):
    """Collect specific assets only. User data stays outside the one-file executable."""
    dist = work / "dist"
    core = ROOT / "clash" / "mihomo"
    if not core.is_file() or not os.access(core, os.X_OK):
        raise VPNError("需要当前平台的可执行文件 clash/mihomo，请先运行 prepare_unix.py")
    args = [
        sys.executable, "-m", "PyInstaller", "--onefile", "--windowed", "--noupx",
        "--name", APP_NAME, "--specpath", str(work), "--distpath", str(dist),
        "--workpath", str(work / "objects"), "--add-binary", f"{core}:clash",
    ]
    for relative in ("logo.ico", "vpnx-guide.md", "clash/resources/geosite.dat", "clash/resources/Country.mmdb"):
        asset = ROOT / relative
        if not asset.is_file():
            raise VPNError(f"缺少构建资源 {relative}")
        args.extend(["--add-data", f"{asset}:{Path(relative).parent}"])
    if public_key:
        key = public_key.read_bytes()
        if len(key) != 32:
            raise VPNError("更新公钥应为 32 字节的 Ed25519 原始公钥")
        target = work / PUBLIC_KEY
        target.write_bytes(key)
        args.extend(["--add-data", f"{target}:."])
    if sys.platform == "darwin":
        # PyInstaller uses Pillow to convert the application ICO to ICNS.
        args.extend(["--icon", str(ROOT / "logo.ico"), "--osx-bundle-identifier", "com.bayzhou.vpnx"])
    subprocess.run([*args, str(ROOT / "vpn_x.py")], cwd=ROOT, check=True)
    return dist


def prepare_mac_bundle(bundle):
    info = bundle / "Contents" / "Info.plist"
    metadata = plistlib.loads(info.read_bytes())
    metadata.update(CFBundleVersion=APP_VERSION, CFBundleShortVersionString=APP_VERSION)
    info.write_bytes(plistlib.dumps(metadata))
    # Changing Info.plist invalidates PyInstaller's ad-hoc signature.
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)], check=True)
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(bundle)], check=True)


def check_runtime(executable):
    env = os.environ.copy()
    if sys.platform == "linux" and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
    for check in ("--check-startup", "--check-clash"):
        subprocess.run([str(executable), check], cwd=executable.parent, env=env, check=True, timeout=90)


def write_update(executable, archive):
    target = {"platform": sys.platform, "arch": ARCH, "version": APP_VERSION}
    with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=4) as bundle:
        bundle.write(executable, f"{APP_NAME}/{APP_NAME}")
        bundle.writestr(f"{APP_NAME}/target.json", json.dumps(target) + "\n")
    with ZipFile(archive) as bundle:
        if bundle.testzip() is not None:
            raise VPNError("更新 ZIP 完整性检查失败")


def build(output_dir=None, catalog_source=None, public_key=None):
    if sys.platform not in ("darwin", "linux") or ARCH not in ("x86_64", "arm64"):
        raise VPNError("请在 macOS 或 Linux 的 x86_64 或 arm64 环境中原生构建")
    platform_name = f"{sys.platform}-{ARCH}"
    prefix = f"{RELEASE_NAME}-{platform_name}"
    source = CatalogSource.load(catalog_source) if catalog_source else None
    if source and source.update_url and not public_key:
        raise VPNError("指定了更新链接，请同时提供 --update-public-key")
    edition = "unmasked" if source else "masked"
    output = (output_dir or ROOT / "dist" / f"V{APP_VERSION}" / platform_name / edition).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if not source and (output / SOURCE_FILENAME).exists():
        raise VPNError("目标目录已有目录来源文件，请为屏蔽版选择单独的输出目录")

    with TemporaryDirectory(prefix=".vpnx-build-", dir=output) as temporary:
        work = Path(temporary)
        dist = freeze(work, public_key)
        standalone = dist / APP_NAME
        check_runtime(standalone)
        update = work / f"{prefix}-Update.zip"
        write_update(standalone, update)

        # Package a clean folder, never the workspace or an existing output directory.
        package = work / "package" / APP_NAME
        package.mkdir(parents=True)
        if sys.platform == "darwin":
            bundle = dist / f"{APP_NAME}.app"
            prepare_mac_bundle(bundle)
            check_runtime(bundle / "Contents" / "MacOS" / APP_NAME)
            bundle.rename(package / bundle.name)
            archive_format = "zip"
        else:
            standalone.rename(package / APP_NAME)
            archive_format = "gztar"
        if source:
            source.save(package / SOURCE_FILENAME)
        archive = Path(shutil.make_archive(str(work / prefix), archive_format, package.parent, package.name))

        artifacts = [*package.iterdir(), archive, update]
        for artifact in artifacts:
            destination = output / artifact.name
            if artifact.is_dir() and destination.exists():
                # macOS cannot atomically replace a nonempty app directory.
                if destination.is_symlink() or not (destination / "Contents" / "MacOS" / APP_NAME).is_file():
                    raise VPNError("目标位置已有其他文件，请为 VPN-X.app 选择单独的输出目录")
                previous = work / "previous.app"
                destination.rename(previous)
                try:
                    artifact.rename(destination)
                except OSError:
                    previous.rename(destination)
                    raise
            else:
                artifact.replace(destination)
            print(destination)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="output directory for this edition")
    parser.add_argument("--catalog-source", type=Path, help="include the private source beside the app")
    parser.add_argument("--update-public-key", type=Path, help="raw 32-byte Ed25519 public key")
    args = parser.parse_args()
    try:
        build(args.output_dir, args.catalog_source, args.update_public_key)
    except (OSError, VPNError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
