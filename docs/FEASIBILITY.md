# DeepTutor Desktop 可行性调研报告

> 调研日期：2026-09-16 ｜ 调研对象：[HKUDS/DeepTutor](https://github.com/HKUDS/DeepTutor)（v1.6.8, commit a7c30a5, 39.7k stars, Apache-2.0）
> 结论先行：**可以构建 Tauri + Rust 桌面端，形态为"Tauri 壳 + 双 sidecar 承载现有 Python/Node 进程"，纯 Rust 重写不可行。**

---

## 1. DeepTutor 架构事实（源码核实）

| 维度 | 事实 |
|---|---|
| 后端 | FastAPI + uvicorn，ASGI 入口 `deeptutor.api.main:app`，默认端口 8001，约 30 个 router |
| 前端 | Next.js 16 / React 19，`output: "standalone"`（`web/next.config.js`），默认端口 3782 |
| 前后端通信 | 浏览器只发**同源相对路径**（`web/shared/api/client.ts` 中 `apiUrl/wsUrl` 为恒等函数）；`web/proxy.ts`（Next 16 的 proxy/middleware）将 `/api/*`、`/ws/*`、`/files/*` rewrite 到后端；代理目标由 env `DEEPTUTOR_API_BASE_URL` → `BACKEND_PORT` → `NEXT_PUBLIC_API_BASE` 兜底解析（`web/lib/backend-runtime-config.ts`） |
| 流式 | **WebSocket**（非 SSE），主聊天链路 `web/features/chat/transport/TurnRuntimeClient.ts`，断线续传 + 序号重放 |
| 官方启动链 | `deeptutor start` → `deeptutor/runtime/launcher.py`：spawn uvicorn 子进程 → 轮询 `/health/ready`（60s）→ spawn `node server.js`（120s）。后端/前端恒为两个子进程，无单进程模式 |
| 官方分发行态 | PyPI wheel 为 `py3-none-any`，构建时由 `scripts/prepare_web_package.py` 把 Next standalone 产物注入 `deeptutor_web/` 包，运行时仍需 PATH 上的 Node 20+ |
| 数据存储 | 全部落 `<home>/data/`（JSON/YAML 设置 + FAISS 索引 + SQLite），home 由 `--home` / `DEEPTUTOR_HOME` / cwd 解析 |
| 外部依赖 | 必需：一个 LLM provider（OpenAI 兼容端点即可）；可选：搜索 API、远程解析器等；**最小本地闭环 = Ollama + PyMuPDF/Docling 本地解析 + FAISS** |
| 仓库现状 | 无任何 Tauri/Electron/PyInstaller 尝试（全库检索 0 命中）；Roadmap 欢迎社区 adaptation |

### 依赖分级（`pyproject.toml`）

- **核心（装 deeptutor 即装）**：`faiss-cpu`、`llama-index`(+bm25/faiss 插件)、`PyMuPDF`、`numpy`、fastapi/uvicorn/websockets、openai/anthropic/tiktoken、mcp、aiosqlite 等 —— 均有 Windows 预编译 wheel
- **可选 extras（v1 桌面版不打包）**：`rag-rerank`（引入 torch，+1.5–2GB）、`parse-docling`、`parse-markitdown`、`math-animator`（manim，需 ffmpeg/cairo）、`partners`（IM 渠道 SDK）、`graphrag`、`rag-lightrag`
- Python 版本约束 `>=3.11,<3.15`；faiss-cpu 对 Py≥3.14 要求 ≥1.12.0 → **桌面运行时固定 3.12 最稳**

## 2. 为什么不能"纯 Rust 重写" / 为什么不能"静态导出"

- **纯 Rust 重写不可行**：LlamaIndex 生态、FAISS、PyMuPDF/MinerU/Docling 文档解析、各 agent 管道均无 Rust 对等实现，重写等于再造项目（人年级工作量）。
- **前端静态导出（output: 'export'）不成立**：`proxy.ts` 是 Node 运行时的服务端代理；知识库大文件上传走专用 App Router Route Handler（matcher 刻意排除）；auth 门在 proxy 内校验 cookie。三者在静态导出下全部失效，需大改源码且升级跟随成本高。浏览器端 `apiUrl/wsUrl` 写死相对路径，`NEXT_PUBLIC_API_BASE` 在客户端不参与 URL 构造。
- **结论**：保留官方 standalone 形态（Node sidecar 跑 `server.js`）是唯一低侵入路径——这恰是官方 Docker/PyPI 的既有形态。

## 3. 推荐架构：Tauri v2 壳 + 双 sidecar

```
┌─ DeepTutor Desktop.exe (Tauri v2, Rust) ──────────────────┐
│  WebView2 窗口 → http://127.0.0.1:<frontend_port>          │
│  Rust 编排层:                                              │
│   1. TcpListener bind("127.0.0.1:0") ×2 → 分配空闲端口      │
│   2. spawn python.exe -m uvicorn deeptutor.api.main:app    │
│      (env: DEEPTUTOR_HOME=%APPDATA%\DeepTutor, PYTHONUTF8=1)│
│   3. 轮询 /health/ready (60s)                              │
│   4. spawn node.exe web/server.js                          │
│      (env: PORT, BACKEND_PORT, DEEPTUTOR_API_BASE_URL)     │
│   5. 轮询前端端口就绪 → 窗口导航                             │
│   6. RunEvent::Exit kill 子进程 + win32job 兜底             │
├─ resources/runtime/python/  (python-build-standalone 3.12  │
│                              + 预装 DeepTutor 核心依赖)      │
├─ resources/runtime/node/     (node.exe v22 LTS)            │
└─ resources/runtime/web/      (.next standalone + static + public)
```

**为什么走 env 注入而不是 launcher 的占位符替换**：`backend-runtime-config.ts` 在服务端运行时读 `DEEPTUTOR_API_BASE_URL`/`BACKEND_PORT` env，前端浏览器代码用相对路径——因此 standalone 产物原样打包、Rust 只传 env 即可，无需上游 launcher 的"克隆到可写目录 + 文本替换"步骤。

**进程管理要点**（社区先例沉淀）：
- Rust 侧直接 `std::process::Command`（不走 shell 插件，规避 sidecar stdout 抢管道问题 tauri#5242）
- Windows 用 Job Object（`win32job` crate, KILL_ON_JOB_CLOSE）防孤儿进程（tauri#2497）
- 全部地址写 `127.0.0.1` 而非 localhost（tauri#8072）
- PyInstaller onefile 不可用（GB 级解压冷启动 10–30s + 杀软误报），因此选 **python-build-standalone 运行时 + uv 预装 site-packages**：无解压开销、冷启动 1–3s、保留 pip 可按需补装 MinerU/Docling 等解析引擎、杀软误报率低（先例：ComfyUI Desktop 即"捆绑 Python 运行时 + server 子进程"）

## 4. 体积与体验基线

| 组成 | 体积 |
|---|---|
| Tauri 壳 (NSIS) | ~2–4 MB |
| PBS Python 3.12 运行时 | ~100–150 MB |
| 核心依赖 site-packages（faiss+llama-index+PyMuPDF+fastapi 栈，无 torch） | ~300–500 MB |
| node.exe + Next standalone 前端 | ~100–180 MB |
| **合计安装包** | **约 500 MB – 1 GB**，冷启动约 2–5 s |

## 5. 风险清单

| 风险 | 缓解 |
|---|---|
| 杀软误报 | PBS 运行时（非 PyInstaller）误报率低；发布前可做代码签名 |
| 上游更新 | vendor 固定 tag + `scripts/prepare_runtime.py` 一键重跑；API 层稳定（官方 wheel 机制未变） |
| 双端口占用 | Rust 侧随机分配空闲端口（不再固定 8001/3782），彻底规避冲突 |
| 中文路径/编码 | `PYTHONUTF8=1` + DEEPTUTOR_HOME 固定 `%APPDATA%\DeepTutor`（上游已有 GBK 容错） |
| extras 功能缺失 | rerank/Docling/Manim v1 不内置；PBS 保留 pip，可在设置内按需补装（后续版本做"组件管理"UI） |
| WS 代理 | 前端 standalone server 自带 /ws 反代，webview 同源直连，无需 CORS 处理 |

## 6. 实施进度

- [x] Phase 0：工具链检查（Rust 1.97 / Node 24 / uv 0.11）、源码克隆（v1.6.8）
- [x] Phase 1：后端基线（venv 3.12 + 核心依赖 + `/health/ready` 实测通过）；前端基线（npm ci + standalone 构建完成，产物 82MB）
- [x] Phase 2：Tauri v2 壳 + Rust 编排层；dev 模式实测双 sidecar 链路、UI 完整渲染、点 × 退出后进程树全部回收（无孤儿进程）
- [x] Phase 3：prepare_runtime.py 运行时组装完成（python 627MB + node 83MB + web 76MB = 786MB）
- [x] Phase 4（验证）：生产模式（无 dev env）实测通过——uvicorn 从捆绑 PBS python 启动、node 从捆绑 runtime 启动、UI 完整渲染（侧边栏显示 v1.6.8）、数据落 %APPDATA%\app.deeptutor.desktop
- [x] Phase 4（打包）：NSIS 安装包构建完成 —— `src-tauri/target/release/bundle/nsis/DeepTutor Desktop_0.1.0_x64-setup.exe`（**185MB**，LZMA 压缩；安装后占用约 800MB）
- [x] 安装实测：静默安装到 `%LOCALAPPDATA%\DeepTutor Desktop\`（含 WebView2Loader.dll 修复），启动后 uvicorn/node 均从安装目录运行，UI 完整渲染（DeepTutor v1.6.8），数据落 `%APPDATA%\app.deeptutor.desktop`，控制面板有标准卸载项

### 踩坑记录（已全部修复）

| 问题 | 现象 | 修复 |
|---|---|---|
| rustup windows-gnu 链接失败 | `cannot find crt2.o/-lkernel32`：shim 代理的 MinGW-Builds gcc 14.1 安装残缺 | `src-tauri/.cargo/config.toml` 显式指定 MSYS2 mingw64 gcc 16.1 为 linker |
| Next static 404 白屏 | standalone 内自定义 distDir 名保留（`.next-deeptutor/`），static 误按 Docker 布局放 `.next/static` | static 拷到 `standalone/.next-deeptutor/static`（跟随 distDir 命名） |
| Node 启动 EISDIR 'D:' | Tauri `resource_dir()` 返回 `\\?\` verbatim 路径，Node CJS loader 不支持，路径解析退化为裸盘符 | Rust 侧 `simplify()` 剥离 verbatim/UNC 前缀（Python 不受影响，故仅 node 崩） |
| tauri-build os error 32 | 手工建的 junction 使 target/debug/runtime 与源 runtime 同物理树，tauri-build 的资源拷贝自拷贝冲突 | 删除 junction——tauri-build 本就会把 resources 拷到 target 旁 |
| 安装版启动报缺 WebView2Loader.dll | windows-gnu 工具链下 Tauri NSIS 打包不自动携带该 DLL（dev 可用因 target 目录存在） | DLL 作为 bundle 资源安装到 exe 同级目录（`bundle.resources` + prepare_runtime.py 自动拷贝） |
| Git Bash 下 NSIS 静默安装失效 | `/S` 被 MSYS 路径转换吞掉 | 用 `powershell Start-Process -ArgumentList '/S'` 传参 |
| 升 v1.6.12 后首启转圈 ~2 分钟后报"前端未就绪" | 上游把前端 `/` 改为 307 跳转（新导航），壳的就绪探测硬匹配 ` 200` 永不通过，120s 超时误杀双 sidecar | `wait_http_ready` 改为「响应首行为 `HTTP/` 即就绪」，不匹配具体状态码 |

## 7. 参考来源

- 源码（v1.6.8）：`pyproject.toml`、`deeptutor/runtime/launcher.py`、`deeptutor/runtime/home.py`、`deeptutor/api/main.py`、`web/next.config.js`、`web/proxy.ts`、`web/lib/proxy-policy.ts`、`web/lib/backend-runtime-config.ts`、`web/shared/api/client.ts`、`web/features/chat/transport/TurnRuntimeClient.ts`、`scripts/prepare_web_package.py`、`Dockerfile`、`CONTAINERIZATION.md`、`.github/workflows/pypi-release.yml`
- Tauri：[Sidecar 指南](https://v2.tauri.app/develop/sidecar/)、tauri issues #2497/#5242/#8072、[Dyad sidecar 实现](https://github.com/dyad-sh/dyad)
- 打包先例：[ComfyUI Desktop](https://github.com/Comfy-Org/ComfyUI_Desktop)（捆绑 Python 运行时）、[AnythingLLM](https://github.com/Mintplex-Labs/anything-llm)、[python-build-standalone](https://github.com/astral-sh/python-build-standalone)、[next-tauri](https://github.com/sirily11/next-tauri)（Bun 打包 Next standalone）
- 已知坑：PyInstaller 杀软误报（pyinstaller#5341）、FAISS Windows DLL（faiss#2129）、Next 静态导出限制（[官方文档](https://nextjs.org/docs/app/guides/static-exports)）
