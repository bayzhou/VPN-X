"""Prepare the pinned native Mihomo binary and routing data for a Unix build."""
import gzip
import hashlib
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import requests

from platform_paths import APP_DIR, ARCH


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


def prepare():
    if (sys.platform, ARCH) not in CORES:
        raise SystemExit("请在 macOS 或 Linux 的 x86_64 / arm64 环境运行")
    build, checksum = CORES[(sys.platform, ARCH)]
    folder = APP_DIR / "clash"
    resources = folder / "resources"
    resources.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as work:
        stage = Path(work)
        name = f"mihomo-{build}-{VERSION}.gz"
        download(f"https://github.com/MetaCubeX/mihomo/releases/download/{VERSION}/{name}",
                 stage / name, checksum)
        binary = stage / "mihomo"
        with gzip.open(stage / name) as source, binary.open("xb") as output:
            shutil.copyfileobj(source, output)
        binary.chmod(0o755)
        response = requests.get("https://api.github.com/repos/MetaCubeX/meta-rules-dat/releases/latest",
                                timeout=(10, 30))
        response.raise_for_status()
        assets = {item["name"]: item for item in response.json()["assets"]}
        for target in ("geosite.dat", "Country.mmdb"):
            asset = assets[target.lower()]
            download(asset["browser_download_url"], stage / target, asset["digest"].removeprefix("sha256:"))
        for target in ("geosite.dat", "Country.mmdb"):
            (stage / target).replace(resources / target)
        binary.replace(folder / "mihomo")
    print(f"已校验并准备 Mihomo {VERSION} · {build}")


if __name__ == "__main__":
    prepare()
