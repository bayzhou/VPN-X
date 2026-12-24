"""Build a native VPN-X application, distribution archive and signed-update input."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from vpnx.app_info import APP_NAME, APP_VERSION, RELEASE_NAME
from vpnx.core.catalog import CatalogSource, SOURCE_FILENAME, VPNError, atomic
from vpnx.platform_paths import ARCH, MAC_CACHE_KEY_FILENAME


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_KEY = "update-public-key.bin"
# Some Python runtimes read this file next to ssl.py for every TLS context.
SSL_RESOURCE = Path(ssl.__file__).with_name("codex-rejected-cas.pem")


def verify_universal2(path):
    subprocess.run(["/usr/bin/lipo", str(path), "-verify_arch", "arm64", "x86_64"], check=True)


def freeze(work, public_key, *, onedir=False, universal2=False):
    """Keep both PyInstaller builds independent of personal resources."""
    work.mkdir(exist_ok=True)
    dist = work / "dist"
    package = ROOT / "src" / "vpnx"
    assets = package / "assets"
    core = ROOT / "clash" / ("mihomo-universal2" if universal2 else "mihomo")
    if not core.is_file() or not os.access(core, os.X_OK):
        option = " --universal2" if universal2 else ""
        raise VPNError(f"缺少可执行文件 clash/{core.name}，请先运行 python -m scripts.prepare_unix{option}")
    if universal2:
        verify_universal2(core)
        # Both packaged runtimes look up the helper under the same native name.
        staged = work / "clash" / "mihomo"
        staged.parent.mkdir()
        shutil.copy2(core, staged)
        core = staged
    args = [
        sys.executable, "-m", "PyInstaller", "--onedir" if onedir else "--onefile", "--windowed", "--noupx",
        "--name", APP_NAME, "--paths", str(ROOT / "src"), "--specpath", str(work), "--distpath", str(dist),
        "--workpath", str(work / "objects"), "--add-binary", f"{core}:clash",
    ]
    for asset, destination in ((assets / "logo.ico", "."), (assets / "vpnx-guide.md", "."),
                               (ROOT / "clash/resources/geosite.dat", "clash/resources"),
                               (ROOT / "clash/resources/Country.mmdb", "clash/resources")):
        if not asset.is_file():
            raise VPNError(f"缺少构建资源 {asset.relative_to(ROOT)}")
        args.extend(["--add-data", f"{asset}:{destination}"])
    if SSL_RESOURCE.is_file():
        args.extend(["--add-data", f"{SSL_RESOURCE}:."])
    if public_key:
        key = public_key.read_bytes()
        if len(key) != 32:
            raise VPNError("更新公钥应为 32 字节的 Ed25519 原始公钥")
        target = work / PUBLIC_KEY
        target.write_bytes(key)
        args.extend(["--add-data", f"{target}:."])
    if sys.platform == "darwin":
        if universal2:
            args.extend(["--target-arch", "universal2"])
        args.extend(["--exclude-module", "keyring", "--icon", str(assets / "macos" / "AppIcon.icns"),
                     "--osx-bundle-identifier", "com.bayzhou.vpnx"])
    subprocess.run([*args, str(package / "__main__.py")], cwd=ROOT, check=True)
    return dist


def prepare_mac_bundle(bundle):
    info = bundle / "Contents" / "Info.plist"
    metadata = plistlib.loads(info.read_bytes())
    metadata.update(CFBundleVersion=APP_VERSION, CFBundleShortVersionString=APP_VERSION)
    info.write_bytes(plistlib.dumps(metadata))
    # Changing Info.plist invalidates PyInstaller's ad-hoc signature.
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)], check=True)
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(bundle)], check=True)


def write_mac_archive(root, archive):
    """Store the app's framework and resource links as Unix symlinks."""
    with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=4) as bundle:
        bundle.write(root, root.name)
        for path in root.rglob("*"):
            name = path.relative_to(root.parent).as_posix()
            if path.is_symlink():
                link = ZipInfo(name)
                link.create_system = 3  # Unix file mode in the high 16 bits.
                link.external_attr = path.lstat().st_mode << 16
                bundle.writestr(link, os.fsencode(os.readlink(path)))
            else:
                bundle.write(path, name)


def check_runtime(executable, public_key=None):
    env = os.environ.copy()
    if sys.platform == "linux" and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
    for check in ("--check-startup", "--check-clash"):
        subprocess.run([str(executable), check], cwd=executable.parent, env=env, check=True, timeout=90)
    if public_key:
        subprocess.run([str(executable), "--check-update", APP_VERSION, sys.platform, ARCH,
                        public_key.read_bytes().hex()], cwd=executable.parent, env=env, check=True, timeout=90)


def write_update(executable, archive, *, universal2=False):
    target = {"platform": sys.platform, "arch": "universal2" if universal2 else ARCH, "version": APP_VERSION}
    with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=4) as bundle:
        bundle.write(executable, f"{APP_NAME}/{APP_NAME}")
        bundle.writestr(f"{APP_NAME}/target.json", json.dumps(target) + "\n")
    with ZipFile(archive) as bundle:
        if bundle.testzip() is not None:
            raise VPNError("更新 ZIP 完整性检查失败")


def build(output_dir=None, catalog_source=None, public_key=None, *, embed_catalog_source=None, universal2=False):
    if sys.platform not in ("darwin", "linux") or ARCH not in ("x86_64", "arm64"):
        raise VPNError("请在 macOS 或 Linux 的 x86_64 或 arm64 环境中原生构建")
    if universal2 and sys.platform != "darwin":
        raise VPNError("--universal2 仅适用于 macOS")
    platform_name = f"{sys.platform}-{'universal2' if universal2 else ARCH}"
    prefix = f"{RELEASE_NAME}-{platform_name}"
    if embed_catalog_source and (sys.platform != "darwin" or catalog_source):
        raise VPNError("内置目录来源仅用于 macOS 专用包，不能同时指定外置来源")
    source_path = embed_catalog_source or catalog_source
    source = CatalogSource.load(source_path) if source_path else None
    if catalog_source and source.update_url and not public_key:
        raise VPNError("指定了更新链接，请同时提供 --update-public-key")
    edition = "personal" if embed_catalog_source else ("unmasked" if source else "masked")
    output = (output_dir or ROOT / "dist" / f"V{APP_VERSION}" / platform_name / edition).resolve()
    output.mkdir(mode=0o700 if embed_catalog_source else 0o755, parents=True, exist_ok=True)
    if not catalog_source and (output / SOURCE_FILENAME).exists():
        raise VPNError("目标目录已有目录来源文件，请为屏蔽版选择单独的输出目录")

    with TemporaryDirectory(prefix=".vpnx-build-", dir=output) as temporary:
        work = Path(temporary)
        standalone = freeze(work / "standalone", public_key, universal2=universal2) / APP_NAME
        if universal2:
            verify_universal2(standalone)
        check_runtime(standalone, public_key)
        update = work / f"{prefix}-Update.zip"
        write_update(standalone, update, universal2=universal2)

        # Package a clean folder, never the workspace or an existing output directory.
        package = work / "package" / APP_NAME
        package.mkdir(parents=True)
        if sys.platform == "darwin":
            # The installed app must receive Dock events directly, without a
            # one-file bootloader parent. The updater still needs a single file.
            dist = freeze(work / "application", public_key, onedir=True, universal2=universal2)
            bundle = dist / f"{APP_NAME}.app"
            if universal2:
                verify_universal2(bundle / "Contents" / "MacOS" / APP_NAME)
                verify_universal2(bundle / "Contents" / "Frameworks" / "clash" / "mihomo")
            if embed_catalog_source:
                # Keep the personal source inside the signed app only. The update
                # executable has already been archived without user data.
                bundle.chmod(0o700)
                resources = bundle / "Contents" / "Resources"
                source.save(resources / SOURCE_FILENAME)
                atomic(resources / MAC_CACHE_KEY_FILENAME, secrets.token_bytes(32))
            prepare_mac_bundle(bundle)
            check_runtime(bundle / "Contents" / "MacOS" / APP_NAME, public_key)
            bundle.rename(package / bundle.name)
        else:
            standalone.rename(package / APP_NAME)
        if catalog_source:
            source.save(package / SOURCE_FILENAME)
        if sys.platform == "darwin":
            # A Mac ZIP opens directly to the app unless a legacy sidecar is requested.
            archive = work / f"{prefix}.zip"
            write_mac_archive(package if catalog_source else package / f"{APP_NAME}.app", archive)
        else:
            archive = Path(shutil.make_archive(str(work / prefix), "gztar", package.parent, package.name))
        if embed_catalog_source:
            archive.chmod(0o600)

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
    parser.add_argument("--universal2", action="store_true", help="build for macOS arm64 and x86_64 together")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--catalog-source", type=Path, help="include the private source beside the app")
    sources.add_argument("--embed-catalog-source", type=Path,
                         help="macOS only: include the plaintext source in a private, single-app package")
    parser.add_argument("--update-public-key", type=Path, help="raw 32-byte Ed25519 public key")
    args = parser.parse_args()
    try:
        build(args.output_dir, args.catalog_source, args.update_public_key,
              embed_catalog_source=args.embed_catalog_source, universal2=args.universal2)
    except (OSError, VPNError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
