"""Prepare the pinned Mihomo binary and routing data for a Unix build."""
from argparse import ArgumentParser
import gzip
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import requests

from vpnx.platform_paths import ARCH


ROOT = Path(__file__).resolve().parents[1]
VERSION = "v1.19.33"
CORES = {
    ("linux", "x86_64"): ("linux-amd64-compatible", "386508bfb1c72c43b6a0eda73708ecdce82546581b0ebcb16366c53757c622b6"),
    ("linux", "arm64"): ("linux-arm64", "ba408b317080ee265c46cb923a50018c1b82cbd708551cdd46a1e3e307396187"),
    ("darwin", "x86_64"): ("darwin-amd64-compatible", "eefe967b74312f70b64efa0dfa54929d00c7af8e94416e1b12df09863a40f35b"),
    ("darwin", "arm64"): ("darwin-arm64", "060b64b0f2c9a310831db0fe4adb2878de67bfa606c311813c1f13966aa504b6"),
}


def download(address, target, expected):
    digest = hashlib.sha256()
    with requests.get(address, stream=True, timeout=(10, 60)) as response:
        response.raise_for_status()
        with target.open("xb") as output:
            for block in response.iter_content(256 * 1024):
                output.write(block)
                digest.update(block)
    if digest.hexdigest() != expected:
        raise ValueError(f"{target.name} 的 SHA-256 校验失败")


def fetch_core(stage, arch):
    build, checksum = CORES[(sys.platform, arch)]
    name = f"mihomo-{build}-{VERSION}.gz"
    download(f"https://github.com/MetaCubeX/mihomo/releases/download/{VERSION}/{name}",
             stage / name, checksum)
    binary = stage / f"mihomo-{arch}"
    with gzip.open(stage / name) as source, binary.open("xb") as output:
        shutil.copyfileobj(source, output)
    binary.chmod(0o755)
    return binary


def prepare(*, universal2=False):
    if (sys.platform, ARCH) not in CORES:
        raise SystemExit("请在 macOS 或 Linux 的 x86_64 / arm64 环境运行")
    if universal2 and sys.platform != "darwin":
        raise SystemExit("--universal2 仅适用于 macOS")
    folder = ROOT / "clash"
    resources = folder / "resources"
    resources.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as work:
        stage = Path(work)
        if universal2:
            build = "darwin-universal2"
            binary = stage / "mihomo-universal2"
            arm = fetch_core(stage, "arm64")
            intel = fetch_core(stage, "x86_64")
            subprocess.run(["/usr/bin/lipo", "-create", "-arch", "arm64", str(arm),
                            "-arch", "x86_64", str(intel), "-output", str(binary)], check=True)
            subprocess.run(["/usr/bin/lipo", str(binary), "-verify_arch", "arm64", "x86_64"], check=True)
            binary.chmod(0o755)
        else:
            build = CORES[(sys.platform, ARCH)][0]
            binary = fetch_core(stage, ARCH)
        # The universal build can share already prepared routing data with the native build.
        targets = [name for name in ("geosite.dat", "Country.mmdb")
                   if not universal2 or not (resources / name).is_file()]
        if targets:
            response = requests.get("https://api.github.com/repos/MetaCubeX/meta-rules-dat/releases/latest",
                                    timeout=(10, 30))
            response.raise_for_status()
            assets = {item["name"]: item for item in response.json()["assets"]}
            for target in targets:
                asset = assets[target.lower()]
                download(asset["browser_download_url"], stage / target, asset["digest"].removeprefix("sha256:"))
            for target in targets:
                (stage / target).replace(resources / target)
        binary.replace(folder / ("mihomo-universal2" if universal2 else "mihomo"))
    print(f"已校验并准备 Mihomo {VERSION} · {build}")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--universal2", action="store_true", help="merge macOS arm64 and x86_64 cores")
    prepare(universal2=parser.parse_args().universal2)
