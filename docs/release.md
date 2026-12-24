# 构建与更新

从仓库根目录执行命令。发布新版本前，在 [app_info.py](../src/vpnx/app_info.py) 中提高 `APP_VERSION`。
应用只下载版本号高于当前运行版本的更新。各平台可以共用 VXP，更新清单须与安装包匹配。

## macOS 通用版

**macOS V1.9 的第二次发布引入整包更新。** 旧版更新程序只接受单文件更新包，同版本也不会触发下载。
使用 V1.8 或首次发布的 V1.9 的用户需要按 ⌘Q 退出应用，再用重新发布的安装 ZIP 手动替换一次
`VPN-X.app`。保留用户数据目录。个人版用户应获取重新发布的个人版安装包，以便接收后续在线更新。

### 构建安装包与更新包

以下流程在 Apple 芯片 Mac 上使用支持 universal2 的 Python 3.13、Xcode 命令行工具和 Rosetta。
此构建使用 PySide6 Essentials 6.9.3，以兼顾仍在使用较早 macOS 版本的 Intel 设备。
`prepare_universal_deps` 会从同版本的另一架构 wheel 取出对应扩展，在专用虚拟环境里合并和临时签名。
`prepare_unix` 核对两份 Mihomo 的 SHA-256 后合并内核，已有的分流数据会保留。

```sh
python3.13 -m venv .venv-macos
source .venv-macos/bin/activate
python -m pip install -e ".[build]"
python -m scripts.prepare_universal_deps
python -m scripts.prepare_unix --universal2
keys="$HOME/Library/Application Support/VPN-X Signing/macOS"
```

首次发布如果尚无 Mac 密钥，运行以下命令。已发布的客户端信任安装时内置的公钥，后续版本须复用相同的密钥对。
单独备份私钥和口令，避免把它们放进源码、应用或下载目录。

```sh
mkdir -p "$keys"
chmod 700 "$keys"
python -m scripts.sign_update keygen "$keys/vpn-x-signing.pem" "$keys/update-public-key.bin"
```

在个人版的来源文件中设置 `update_url`，指向 Windows 清单同目录下的 `vpn-x-darwin-universal2.json`。
该文件中的 VXP 网址和密钥可沿用。命令中的来源文件应先在高级模式中配置好。

```sh
python -m scripts.build_unix --universal2 \
  --embed-catalog-source "$HOME/Library/Application Support/VPN-X/catalog-source.json" \
  --update-public-key "$keys/update-public-key.bin"
```

个人版 ZIP 解压后只有 `VPN-X.app`。来源链接、VXP 密钥和每次构建生成的本机缓存密钥随个人版交付，
能读取应用包的人也能读取这些内容。不要公开安装 ZIP 或个人版应用。构建公开屏蔽版时，单独运行
`python -m scripts.build_unix --universal2`，省略来源和更新公钥参数。仅将 `masked` 下的安装 ZIP 上传到 GitHub Release。
屏蔽版不含订阅密钥、缓存密钥、更新地址和专用更新公钥。未屏蔽安装包仅可放入受控的私有目录。
本地构建使用临时签名。通过 Apple 开发者身份分发时，需另行完成开发者签名和公证。

构建脚本用 PyInstaller 的 `--onedir --windowed` 生成完整应用，写入版本号、签名并运行自检。
在加入任何个人资源之前，先把这份应用写入 `-Update.zip`。更新 ZIP 包含以下内容。

| 路径 | 内容 |
| --- | --- |
| `VPN-X/target.json` | `platform` 为 `darwin`，`arch` 为 `universal2`，`version` 与 `APP_VERSION` 一致 |
| `VPN-X/VPN-X.app/Contents/` | 完整的签名应用，包括主程序、框架、Mihomo 和资源，保留相对符号链接与可执行权限 |

个人版构建完成更新 ZIP 后，才向安装包内加入 `catalog-source.json` 和随机生成的 `local-data-key.bin`，
重新签名并自检。更新 ZIP 不含这两个文件。安装 ZIP 供用户解压安装，更新 ZIP 供应用自动下载。

### 发布与安装在线更新

以下命令将两个架构共用的更新 ZIP 和签名清单单独放入 `OSS` 目录。将 `base` 换成实际 HTTPS 目录，不带末尾斜线。

```sh
version=$(python -c 'from vpnx.app_info import APP_VERSION; print(APP_VERSION)')
out="dist/V${version}/darwin-universal2"
file="VPN-X-V${version}-darwin-universal2-Update.zip"
base="https://updates.example.com"
mkdir -p "$out/OSS"
cp "$out/personal/$file" "$out/OSS/$file"
python -m scripts.sign_update sign "$keys/vpn-x-signing.pem" \
  "$out/OSS/$file" "$base/$file" "$out/OSS/vpn-x-darwin-universal2.json"
```

先上传 `-Update.zip`，再上传 `vpn-x-darwin-universal2.json`。公钥已内置于应用，无须另行上传密钥文件。
客户端验证清单签名、更新包大小和摘要，再检查应用标识、版本、架构、更新公钥及代码签名。

应用所在目录必须可写，例如 `/Applications` 或当前用户的 `~/Applications`。更新程序在同一目录暂存新版，
从现有个人版复制内置目录来源和 AI 缓存密钥。复制后仅对临时签名的应用重新签名。
若需要修改 Apple 开发者签名的应用，更新会停止，请改用匹配的完整安装包。

自检通过后，更新程序在原位置交换新旧应用并启动新版。若启动检查失败，程序尝试换回旧应用并重新启动。
如果无法确认备份归属或回滚失败，会保留备份。新版确认启动后清理旧应用和已用完的更新包。
新版本直接从安装的 `VPN-X.app` 启动。设置、目录来源和订阅缓存仍保存在
`~/Library/Application Support/VPN-X`。启动维护时仅在旧 `runtime/current.json` 验签通过、
版本不高于当前应用且对应程序摘要匹配时清理旧运行程序和清单。

## Linux 和单架构 macOS

从 [源码运行](../README.md#从源码运行) 步骤准备本机环境和内核，在目标架构下构建。

```sh
python -m pip install -e ".[build]"
python -m scripts.build_unix --update-public-key /path/to/update-public-key.bin
```

默认输出到 `dist/V1.9/<平台>-<架构>/masked`。使用 `--output-dir` 指定单独目录。
如需将外置来源文件附在程序旁边，添加 `--catalog-source /path/to/catalog-source.json`。
单架构发布使用各自对应的清单，例如 `vpn-x-darwin-arm64.json`。

例如在 Linux x86_64 中，对已内置更新公钥的构建签名：

```sh
python -m scripts.sign_update sign /path/to/vpn-x-signing.pem dist/V1.9/linux-x86_64/unmasked/VPN-X-V1.9-linux-x86_64-Update.zip https://updates.example.com/linux/x86_64/VPN-X-V1.9-linux-x86_64-Update.zip vpn-x-linux-x86_64.json
```

Linux 更新在可写的安装目录中暂存程序，使用硬链接保留旧版本，通过启动检查后清理备份。
单架构 macOS 也采用上述完整应用更新流程，`target.json` 的 `arch` 与构建架构一致。

## Windows 构建与更新

在仓库根目录下，用 64 位 Python 3.12、7-Zip 和 [Inno Setup](https://jrsoftware.org/inno-setup) 构建。安装器可选目录，目标须在本地磁盘上且普通用户不能写入；结束页可选择运行 VPN-X。

```powershell
python -m pip install -e ".[build]"
.\packaging\windows\build.ps1 -OutputDirectory 'dist' -Installer 'C:\路径\Clash.Verge_2.5.10_x64-setup.exe' -SevenZip 'C:\Program Files\7-Zip\7z.exe' -ISCC 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe' -ChineseMessages 'C:\路径\ChineseSimplified.isl' -CatalogSource 'C:\路径\catalog-source.json'
```

构建生成首次安装所需的 `VPN-X-V1.9-Setup.exe`。配置更新公钥后可生成 `VPN-X-V1.9-Update.zip`。
安装包包含 7-Zip 命令行程序和许可，7-Zip 源码见 [官方仓库](https://github.com/ip7z/7zip)。
更新 ZIP 不带用户来源文件。要启用自建更新源，先生成 Ed25519 密钥对。私钥应单独保管，只将公钥内置到安装包：

```powershell
python -m scripts.sign_update keygen 'C:\签名\vpn-x-signing.pem' 'C:\签名\update-public-key.bin'
# 构建时加 -UpdatePublicKey 'C:\签名\update-public-key.bin' -UpdateUrl 'https://updates.example.com/vpn-x.json'
python -m scripts.sign_update sign 'C:\签名\vpn-x-signing.pem' 'dist\VPN-X-V1.9-Update.zip' 'https://updates.example.com/VPN-X-V1.9-Update.zip' 'dist\vpn-x.json'
```

先上传 ZIP，再发布清单。后续版本继续使用同一把签名密钥；如果未内置公钥，安装包可以正常安装运行，
但无法信任线上更新。
