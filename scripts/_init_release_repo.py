#!/usr/bin/env python3
"""更新 linkey-release 仓库 README 的下载章节（需用新内容重跑时修改本文件后执行）。"""
import base64
import json
import subprocess
import urllib.request

r = subprocess.run(
    ["git", "credential", "fill"],
    input="protocol=https\nhost=github.com\n\n",
    capture_output=True,
    text=True,
    timeout=15,
)
token = next(
    (l.split("=", 1)[1] for l in r.stdout.splitlines() if l.startswith("password=")),
    None,
)
headers = {
    "Authorization": f"Bearer {token}",
    "Accept": "application/vnd.github+json",
    "User-Agent": "linkey-setup",
}

readme = """# LinKey 发布通道

LinKey 是基于 [DeepTutor](https://github.com/HKUDS/DeepTutor)（Apache-2.0）内核的社区桌面发行版。本仓库仅用于承载 LinKey 的安装包与自动更新清单。

## 下载（两种形态任选其一，均无需安装任何环境）

在 [Releases](https://github.com/zhanglaoweicn/linkey-release/releases/latest) 页面：

- **安装版** `LinKey_x.y.z_x64-setup.exe`：双击安装，覆盖升级自动保留数据，内置应用内自动更新（GitHub 直连优先，国内自动回退 gh-proxy.com 等镜像下载，minisign 签名校验通过后安装）
- **免安装便携版** `LinKey-x.y.z-portable-win64.zip`：解压即用，数据在程序目录 `data\\` 内，可放 U 盘随处运行；更新时下载新版 zip 并把旧目录 `data\\` 拷入
- `.sig` 文件为各产物对应的 minisign 签名（公钥内置于应用），供校验来源

系统要求：Windows 10 1809 (x64) 及以上。

## 自动更新（安装版）

应用启动后自动检查本仓库 `latest.json`，发现新版本弹窗询问，确认后经镜像加速下载、验签、静默安装并重启。便携版不做自动更新，按上述 zip 方式手动更新。

## 安全

所有产物以 minisign 签名（公钥内置于应用）。请勿从第三方渠道获取未签名的安装包。
"""

# 取现有文件 sha（更新需要）
req = urllib.request.Request(
    "https://api.github.com/repos/zhanglaoweicn/linkey-release/contents/README.md",
    headers=headers,
)
with urllib.request.urlopen(req, timeout=30) as resp:
    sha = json.load(resp)["sha"]

req = urllib.request.Request(
    "https://api.github.com/repos/zhanglaoweicn/linkey-release/contents/README.md",
    data=json.dumps(
        {
            "message": "docs: 下载页补充便携版 zip 与签名校验说明",
            "content": base64.b64encode(readme.encode()).decode(),
            "sha": sha,
        }
    ).encode(),
    headers=headers,
    method="PUT",
)
with urllib.request.urlopen(req, timeout=30) as resp:
    print("README 已更新:", json.load(resp)["commit"]["sha"][:8])
