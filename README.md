[0.3.106 RC3 试用指南](docs/rc3.md) · [预发行下载](https://github.com/zhanglaoweicn/linkey-release/releases/tag/v0.3.106-rc3)

[0.3.106 RC2 试用指南](docs/rc2.md) · [预发行下载](https://github.com/zhanglaoweicn/linkey-release/releases/tag/v0.3.106-rc2)

[0.3.106 迭代与验收计划](docs/iteration-106.md)

> **LinKey 0.3.105** · [自有代码 AGPL-3.0-only 与上游许可说明](DISTRIBUTION.md)

# LinKey

Windows 用户只需下载 LinKey-Setup.exe。0.3.105 内置离线视频工具和 WebView2 安装程序。在线服务仍需本人凭据。暂未提供 Windows 发布者代码签名，请核对发行页校验值。

开发者在桌面仓库根目录执行以下 PowerShell 命令取得配套内核。

    $pin = Get-Content -Raw vendor-revision.json | ConvertFrom-Json
    git clone $pin.repository vendor/DeepTutor
    git -C vendor/DeepTutor checkout --detach $pin.commit

[下载 Windows x64 完整安装包](https://github.com/zhanglaoweicn/linkey-release/releases/latest) · [教学内核](https://github.com/zhanglaoweicn/LinKey-core) · [使用、备份与发布说明](docs/release-105.md)

基于 [Tauri v2 + Rust](https://v2.tauri.app/) 的 [HKUDS/DeepTutor](https://github.com/HKUDS/DeepTutor) 桌面发行版：Rust 编排层拉起内置的 FastAPI 后端与 Next.js 前端，WebView2 窗口承载 UI，双击即用、无需用户安装 Python/Node。

> LinKey 是 DeepTutor 的独立社区发行版（内核源码版本见 vendor-revision.json），
> 与 HKUDS / DeepTutor 官方无隶属关系；"DeepTutor" 名称归其权利人所有，
> 本项目仅作来源标注使用。

- 可行性调研与架构决策：[docs/FEASIBILITY.md](docs/FEASIBILITY.md)

## 架构

```
LinKey.exe (Tauri 壳)
 ├─ resources/runtime/python/   python-build-standalone 3.12 + DeepTutor 核心依赖
 ├─ resources/runtime/node/     node.exe (22 LTS)
 ├─ resources/runtime/web/      Next.js standalone 产物 (server.js)
 └─ Rust 编排层: 随机端口 → spawn 后端 → /health/ready → spawn 前端 → 窗口跳转
```

## 目录

- `src-tauri/` — Tauri 壳：`src/sidecar.rs`（进程编排）、`splash/`（启动等待页）
- vendor/DeepTutor/ — 按 vendor-revision.json 锁定的 LinKey-core 源码。
- `scripts/` — 运行时组装与便携版打包脚本
- `data-home/` — 开发模式数据目录（DEEPTUTOR_HOME）

## LinKey 自有能力（camera-3d 分支）

- **高拍仪拍照导入**：聊天输入栏相机按钮 → 取景/选设备/旋转/快门（getUserMedia），
  拍出的 JPEG 直接进既有附件管线，解题/知识库等全部下游能力即取即用，后端零改动。
- **3D 立体几何可视化**：可视化能力新增核心类型 `scene3d`——模型按契约输出点/棱/面/所求线段
  的场景 JSON，后端按 k12 verify 契约（length/ratio/angle/dot，2% 容差）fail-closed 校验，
  校验不过自动打回重生成；前端原生渲染器支持拖旋、缩放、半透明面与放大浮层，
  校验徽章外显"图是否可信"。

## 开发运行（dev 模式，使用源码环境）

Windows 开发环境需要 Rust 的 windows-gnu 工具链、MinGW、Node.js 及 Python 3.12。请使用 vendor-revision.json 指定的内核版本放入 vendor/DeepTutor。内核和桌面端的源码快照需配套使用。首次运行前安装依赖并构建前端，仓库不包含个人运行数据。

`.venv` 初始化（v1.7.x 起内核按模块 wheel 安装，先构建再装入；构建解释器需带 pip）：

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe pip setuptools wheel pytest
.venv/Scripts/python.exe vendor/DeepTutor/scripts/build_modules.py --output .build-cache/modules-wheels
uv pip install --python .venv/Scripts/python.exe .build-cache/modules-wheels/*.whl
```

```bash
npm ci
# 若本机没有 .venv，可直接用仓库自带运行时 + vendor 源码：
#   DEEPTUTOR_DEV_PYTHON="$(pwd)/src-tauri/runtime/python/python.exe"
#   PYTHONPATH="$(pwd)/vendor/DeepTutor"
DEEPTUTOR_DEV=1 \
PYTHONPATH="$(pwd)/vendor/DeepTutor${PYTHONPATH:+:$PYTHONPATH}" \
DEEPTUTOR_DEV_PYTHON="$(pwd)/.venv/Scripts/python.exe" \
DEEPTUTOR_DEV_NODE=node \
DEEPTUTOR_DEV_WEB="$(pwd)/vendor/DeepTutor/web/.next-deeptutor/standalone/server.js" \
DEEPTUTOR_DEV_HOME="$(pwd)/data-home" \
npm run tauri dev
```

> 注：`.venv` 缺失时，把 `DEEPTUTOR_DEV_PYTHON` 换成 `$(pwd)/src-tauri/runtime/python/python.exe` 即可运行（仍需 `PYTHONPATH=$(pwd)/vendor/DeepTutor` 指向源码）。测试环境同理可用 `.build-cache/pytest-runtime` 作为 pytest 依赖目录。

## 打包（生产模式）

```bash
# 先将 scripts/redistribution/LinKey-Media-Source.zip 解压到 .build-cache/media
# 在 MSYS2 MINGW64 中进入该目录运行 bash build-rc6.sh，再回到桌面工程根目录
python scripts/prepare_runtime.py   # 组装 src-tauri/runtime/（PBS Python + node.exe + 前端产物）
npm run tauri build                 # NSIS 安装包
```

上游同步后需先重建前端基线（v1.6.12 起由上游 build.mjs 自动打包 static/public）：

```bash
cd vendor/DeepTutor/web && npm ci && DEEPTUTOR_NEXT_DIST_DIR=.next-deeptutor npm run build
```

### 绿色（便携免安装）版

```bash
python scripts/make_portable.py     # -> out/DeepTutor-Desktop-<ver>-portable/ 同名 zip
```

产出的目录与安装目录同构（Windows 上 `resource_dir()` 即 exe 所在目录），双击 exe 即可运行：

```
DeepTutor Desktop.exe / WebView2Loader.dll / runtime/{python,node,web}/
portable.flag   便携标记：存在时 DEEPTUTOR_HOME = 程序目录，数据落在同目录 data/
data/           用户数据（设置、API Key、知识库索引）
licenses/       许可原文 + THIRD-PARTY-NOTICES.md（按运行时包元数据自动生成）
```

> 视频课件、MP4 导出和部分转码功能需要用户另装工具。请参阅 [媒体工具安装说明](scripts/redistribution/MEDIA.md)。

删掉 `portable.flag` 即退回「数据写 `%APPDATA%\app.linkey.desktop`」的安装版行为。
0.2.x 及更早的安装版数据目录为 `%APPDATA%\app.deeptutor.desktop`，0.3.0 首次启动会自动整体迁移。
便携版不携带 WebView2 安装引导（NSIS 安装包自带），目标机缺 WebView2 时需单独安装运行时。

U 盘分发说明见 [docs/USB-使用说明.txt](docs/USB-使用说明.txt)。

## 许可

LinKey 自有代码采用 AGPL-3.0-only。上游 DeepTutor 保留 Apache-2.0。
捆绑运行时含 AGPL 系组件（PyMuPDF），分发前请阅读便携版 `licenses/THIRD-PARTY-NOTICES.md`。

[视频工具和许可条件](scripts/redistribution/MEDIA.md)
