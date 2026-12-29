//! 编排层：分配本地端口，拉起 FastAPI 后端与 Next.js 前端两个 sidecar 进程，
//! 健康就绪后通知窗口跳转；应用退出时回收进程树（与上游 launcher.py 同策略）。
//!
//! 开发模式：设 `DEEPTUTOR_DEV=1` 并通过
//! `DEEPTUTOR_DEV_PYTHON / DEEPTUTOR_DEV_NODE / DEEPTUTOR_DEV_WEB / DEEPTUTOR_DEV_HOME`
//! 指向源码环境；生产模式则使用安装包资源目录内的捆绑运行时。

use serde::Serialize;
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Emitter, Manager};

const BACKEND_READY_TIMEOUT: Duration = Duration::from_secs(90);
const FRONTEND_READY_TIMEOUT: Duration = Duration::from_secs(120);
const TAIL_CAPACITY: usize = 200;

#[derive(Serialize, Clone)]
struct Status<'a> {
    phase: &'a str,
    message: String,
    url: Option<String>,
    log: Option<String>,
}

fn emit(
    app: &AppHandle,
    phase: &'static str,
    message: impl Into<String>,
    url: Option<String>,
    log: Option<String>,
) {
    let _ = app.emit(
        "runtime-status",
        Status {
            phase,
            message: message.into(),
            url,
            log,
        },
    );
}

type LogTail = Arc<Mutex<VecDeque<String>>>;

fn new_tail() -> LogTail {
    Arc::new(Mutex::new(VecDeque::with_capacity(TAIL_CAPACITY)))
}

fn push_tail(tail: &LogTail, line: String) {
    let mut q = tail.lock().unwrap();
    if q.len() >= TAIL_CAPACITY {
        q.pop_front();
    }
    q.push_back(line);
}

fn tail_snapshot(tail: &LogTail, max_lines: usize) -> String {
    let q = tail.lock().unwrap();
    q.iter()
        .rev()
        .take(max_lines)
        .rev()
        .cloned()
        .collect::<Vec<_>>()
        .join("\n")
}

fn spawn_tail_reader(child: &mut Child, tail: LogTail) {
    if let Some(stdout) = child.stdout.take() {
        spawn_reader_thread(stdout, tail.clone());
    }
    if let Some(stderr) = child.stderr.take() {
        spawn_reader_thread(stderr, tail);
    }
}

fn spawn_reader_thread<S: Read + Send + 'static>(stream: S, tail: LogTail) {
    std::thread::spawn(move || {
        let reader = BufReader::new(stream);
        for line in reader.lines().map_while(Result::ok) {
            push_tail(&tail, line);
        }
    });
}

pub struct Children {
    closing: bool,
    pub backend: Option<Child>,
    pub frontend: Option<Child>,
}

impl Children {
    pub fn new() -> Self {
        Self {
            closing: false,
            backend: None,
            frontend: None,
        }
    }
}

impl Drop for Children {
    fn drop(&mut self) {
        if let Some(c) = self.backend.as_mut() {
            kill_child(c);
        }
        if let Some(c) = self.frontend.as_mut() {
            kill_child(c);
        }
    }
}

fn kill_child(child: &mut Child) {
    if matches!(child.try_wait(), Ok(Some(_))) {
        return;
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let pid = child.id().to_string();
        // Kill the whole tree while the root PID is still alive; once
        // child.kill() terminates the parent, taskkill can no longer discover
        // its descendants (MCP stdio helpers would leak).
        let _ = Command::new("taskkill")
            .args(["/PID", &pid, "/T", "/F"])
            .creation_flags(0x0800_0000)
            .output();
        let _ = child.kill();
    }
    #[cfg(not(windows))]
    {
        let _ = child.kill();
    }
}

pub fn kill_children(state: &tauri::State<'_, crate::AppState>) {
    let mut kids = state.children.lock().unwrap();
    kids.closing = true;
    let mut retired = Children::new();
    retired.backend = kids.backend.take();
    retired.frontend = kids.frontend.take();
    drop(kids);
    drop(retired);
}

struct RuntimeConfig {
    python: PathBuf,
    node: String,
    web_server_js: PathBuf,
    home: PathBuf,
    /// 内置 FFmpeg 所在目录（生产模式 runtime/ffmpeg）。deeptutor 全部按裸程序名
    /// 调 ffmpeg/ffprobe 且无路径配置项，只能在拉起后端时把它前置进 PATH。
    /// dev 模式为 None（开发机自行装 ffmpeg）。
    ffmpeg_bin: Option<PathBuf>,
    /// 内置 Node 所在目录（生产模式 runtime/node）。video_lesson 课件管线按裸
    /// 程序名查 node（build.mjs 编译 + WASM 逐帧校验），同样前置进 PATH。
    node_bin: Option<PathBuf>,
    /// 预装的 Remotion 构建运行时（runtime/remotion，内含 node_modules）。
    /// video_lesson 的 ensure_runtime 通过 DEEPTUTOR_REMOTION_RUNTIME 找到它，
    /// 依赖已预装则跳过 npm ci——便携版没有 npm，也不能联网装。
    remotion_runtime: Option<PathBuf>,
}

/// 剥离 Windows verbatim 路径前缀（\\?\），Node 的模块加载器不接受该前缀
fn simplify(p: PathBuf) -> PathBuf {
    let s = p.as_os_str().to_string_lossy();
    if let Some(stripped) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{stripped}"))
    } else if let Some(stripped) = s.strip_prefix(r"\\?\") {
        PathBuf::from(stripped.to_string())
    } else {
        p
    }
}

/// 便携/绿色版判定：资源目录（即 exe 同级）存在 `portable.flag` 时，
/// 数据目录取程序目录本身，使整个程序目录可连同配置与知识库一起搬移（U 盘场景）。
/// 取程序目录而非其 `data/` 子目录，是因为 DeepTutor 自身会在 home 下再建 `data/`，
/// 这样落盘正好是 `<程序目录>/data/`，与文档描述一致。安装版无此标记，仍写入系统 app_data_dir。
fn portable_home(res: &std::path::Path) -> Option<PathBuf> {
    res.join("portable.flag").is_file().then(|| res.to_path_buf())
}

/// 递归复制（知识库播种用；文件量小、一次性，不引入额外依赖）。
fn copy_path(from: &Path, to: &Path) -> std::io::Result<()> {
    let meta = std::fs::metadata(from)?;
    if meta.is_dir() {
        std::fs::create_dir_all(to)?;
        for entry in std::fs::read_dir(from)? {
            let entry = entry?;
            copy_path(&entry.path(), &to.join(entry.file_name()))?;
        }
    } else {
        if let Some(parent) = to.parent() {
            std::fs::create_dir_all(parent)?;
        }
        std::fs::copy(from, to)?;
    }
    Ok(())
}

/// 把安装目录里的内置知识库播种到数据目录（安装版首启 / 版本升级时刷新）。
///
/// 为什么需要：`knowledge_cards/store.py` 打包态只认 `DEEPTUTOR_HOME/knowledge`。
/// 安装版 home 是 `%APPDATA%\app.linkey.desktop`，而内容随程序装在 `$INSTDIR\knowledge`，
/// 不播种的话知识卡、k12 索引与知识图谱全部读不到（功能静默降级，不报错）。
/// 便携版 home == 资源目录，两路径相同，直接跳过。
fn seed_knowledge(res: &Path, home: &Path) {
    let src = res.join("knowledge");
    if !src.is_dir() {
        return;
    }
    let dst = home.join("knowledge");
    if dst.as_path() == src {
        return; // 便携版：内容就在 home 下
    }
    let stamp_path = dst.join(".linkey-seed");
    let version = env!("CARGO_PKG_VERSION");
    let stamped = std::fs::read_to_string(&stamp_path)
        .map(|s| s.trim() == version)
        .unwrap_or(false);
    let has_cards = dst
        .join("cards")
        .read_dir()
        .map(|mut it| it.next().is_some())
        .unwrap_or(false);
    if stamped && has_cards {
        return;
    }
    let _ = std::fs::create_dir_all(&dst);
    for name in [
        "index.json",
        "snapshot.json",
        "crosswalk.json",
        "manifest.json",
        "alignments.json",
        "k12",
        "cards",
        "kgraph",
        "taxonomy",
        "textbook",
        "interactive_figures",
    ] {
        let from = src.join(name);
        if !from.exists() {
            continue;
        }
        let to = dst.join(name);
        if to.is_dir() {
            let _ = std::fs::remove_dir_all(&to);
        } else if to.exists() {
            let _ = std::fs::remove_file(&to);
        }
        if let Err(e) = copy_path(&from, &to) {
            eprintln!("knowledge seed: {} -> {} 失败: {e}", from.display(), to.display());
            return; // 半成品不写戳，下次启动重试
        }
    }
    let _ = std::fs::write(&stamp_path, format!("{version}\n"));
}

fn resolve_config(app: &AppHandle) -> Result<RuntimeConfig, String> {
    if std::env::var("DEEPTUTOR_DEV").as_deref() == Ok("1") {
        let req = |k: &str| -> Result<String, String> {
            std::env::var(k).map_err(|_| format!("缺少环境变量 {k}"))
        };
        return Ok(RuntimeConfig {
            python: PathBuf::from(req("DEEPTUTOR_DEV_PYTHON")?),
            node: std::env::var("DEEPTUTOR_DEV_NODE").unwrap_or_else(|_| "node".into()),
            web_server_js: PathBuf::from(req("DEEPTUTOR_DEV_WEB")?),
            home: PathBuf::from(req("DEEPTUTOR_DEV_HOME")?),
            ffmpeg_bin: None,
            node_bin: None,
            remotion_runtime: std::env::var("DEEPTUTOR_REMOTION_RUNTIME")
                .ok()
                .map(PathBuf::from),
        });
    }
    let res = simplify(
        app.path()
            .resource_dir()
            .map_err(|e| format!("resource_dir 解析失败: {e}"))?,
    );
    let home = match portable_home(&res) {
        Some(dir) => simplify(dir),
        None => {
            let home = simplify(
                app.path()
                    .app_data_dir()
                    .map_err(|e| format!("app_data_dir 解析失败: {e}"))?,
            );
            // 0.2.x 及更早版本以 app.deeptutor.desktop 为数据目录；升到 0.3.0 换了
            // identifier，首次启动时把旧目录整体搬移过来，保住用户的设置与知识库。
            if !home.exists() {
                if let Some(legacy) = home.parent().map(|p| p.join("app.deeptutor.desktop")) {
                    if legacy.is_dir() {
                        let _ = std::fs::rename(&legacy, &home);
                    }
                }
            }
            home
        }
    };
    seed_knowledge(&res, &home);
    Ok(RuntimeConfig {
        python: simplify(res.join("runtime").join("python").join("python.exe")),
        node: simplify(res.join("runtime").join("node").join("node.exe"))
            .to_string_lossy()
            .into_owned(),
        web_server_js: simplify(res.join("runtime").join("web").join("server.js")),
        home,
        ffmpeg_bin: {
            let dir = simplify(res.join("runtime").join("ffmpeg"));
            dir.is_dir().then_some(dir)
        },
        node_bin: {
            let dir = simplify(res.join("runtime").join("node"));
            dir.is_dir().then_some(dir)
        },
        remotion_runtime: {
            // 预装的 Remotion 构建运行时（prepare_runtime 预装 node_modules）。
            // 目录存在才注入：缺失时 video_lesson 走自身安装逻辑并如实报不可用。
            let dir = simplify(res.join("runtime").join("remotion"));
            dir.is_dir().then_some(dir)
        },
    })
}

fn free_port() -> Result<u16, String> {
    let listener = TcpListener::bind("127.0.0.1:0").map_err(|e| e.to_string())?;
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();
    drop(listener);
    Ok(port)
}

fn parse_http_ready(buf: &[u8], require_ready_body: bool) -> bool {
    let text = String::from_utf8_lossy(buf);
    let status = text
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|code| code.parse::<u16>().ok());
    match status {
        Some(code) if require_ready_body => {
            // 后端 /health/ready 只在初始化完成且协调器可用时返回 200 + {"status":"ready"}；
            // 5xx/503 或未就绪的响应必须继续等待，不能把“初始化失败”当成就绪。
            code == 200 && text.split_once("\r\n\r\n")
                .and_then(|(_, body)| serde_json::from_str::<serde_json::Value>(body).ok())
                .is_some_and(|body| body["status"] == "ready")
        }
        Some(code) => (200..400).contains(&code),
        None => false,
    }
}

fn wait_http_ready(
    app: &AppHandle,
    port: u16,
    path: &str,
    timeout: Duration,
    require_ready_body: bool,
) -> Result<(), String> {
    let start = Instant::now();
    let req = format!("GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n");
    // Windows can retry a refused loopback connection for seconds.
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    while start.elapsed() < timeout {
        {
            let state = app.state::<crate::AppState>();
            let mut kids = state.children.lock().unwrap();
            if kids.closing {
                return Err("正在关闭应用".into());
            }
            if let Some(status) = kids.backend.as_mut().and_then(|c| c.try_wait().ok().flatten()) {
                return Err(format!("后端进程提前退出 ({status})"));
            }
            if let Some(status) = kids.frontend.as_mut().and_then(|c| c.try_wait().ok().flatten()) {
                return Err(format!("前端进程提前退出 ({status})"));
            }
        }
        if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(120)) {
            let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
            if stream.write_all(req.as_bytes()).is_ok() {
                let mut buf = Vec::new();
                let mut chunk = [0u8; 1024];
                loop {
                    match stream.read(&mut chunk) {
                        Ok(0) => break,
                        Ok(n) => {
                            buf.extend_from_slice(&chunk[..n]);
                            if buf.len() >= 8192 || parse_http_ready(&buf, require_ready_body) {
                                break;
                            }
                        }
                        Err(_) => break,
                    }
                }
                if parse_http_ready(&buf, require_ready_body) {
                    return Ok(());
                }
            }
        }
        std::thread::sleep(Duration::from_millis(80));
    }
    Err(if require_ready_body {
        "后端服务未在超时时间内就绪 (/health/ready)"
    } else {
        "前端服务未在超时时间内就绪"
    }.into())
}

fn no_console_window(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW，避免 sidecar 启动时闪现控制台
        cmd.creation_flags(0x0800_0000);
    }
    #[cfg(not(windows))]
    let _ = cmd;
}

fn kill_all(app: &AppHandle) {
    let state = app.state::<crate::AppState>();
    kill_children(&state);
}

fn fail(app: &AppHandle, message: &str, log: Option<String>) {
    *app.state::<crate::AppState>().startup_error.lock().unwrap() = Some(message.to_owned());
    emit(app, "failed", message, None, log);
}

fn append_startup_log(home: &Path, phase: &str, timings: &[(&str, u128)]) {
    let mut map = serde_json::Map::new();
    for (key, value) in timings {
        map.insert((*key).to_string(), serde_json::json!(value));
    }
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let record = serde_json::json!({
        "ts": ts,
        "phase": phase,
        "timings_ms": map,
    });
    let path = home.join("startup.log");
    if let Ok(meta) = std::fs::metadata(&path) {
        // Keep the startup log small; each launch appends one short JSON line.
        if meta.len() > 512 * 1024 {
            let _ = std::fs::remove_file(&path);
        }
    }
    if let Ok(mut file) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
    {
        let _ = writeln!(file, "{record}");
    }
}

pub fn orchestrate(app: &AppHandle) {
    let startup_started = Instant::now();
    let mut startup_timings: Vec<(&'static str, u128)> = Vec::new();
    let cfg = match resolve_config(app) {
        Ok(c) => c,
        Err(e) => {
            fail(app, &format!("解析运行时配置失败: {e}"), None);
            return;
        }
    };

    emit(app, "progress", "分配本地端口…", None, None);
    let (backend_port, frontend_port) = match (free_port(), free_port()) {
        (Ok(b), Ok(f)) if b != f => (b, f),
        _ => {
            fail(app, "本地端口分配失败", None);
            return;
        }
    };
    startup_timings.push(("config_and_ports", startup_started.elapsed().as_millis()));

    if let Err(e) = std::fs::create_dir_all(&cfg.home) {
        fail(app, &format!("无法创建数据目录: {e}"), None);
        return;
    }

    // 云端课件库默认地址：未配置时自动指向云端工厂，应用端自动同步已发布微课。
    if !cfg.home.join("cloud_lessons_api.txt").is_file() {
        let _ = std::fs::write(
            cfg.home.join("cloud_lessons_api.txt"),
            "https://linkey-cloud-factory-366349-14-1258703484.sh.run.tcloudbase.com\n",
        );
    }

    emit(app, "progress", "正在唤醒学习助手…", None, None);
    let mut backend_cmd = Command::new(&cfg.python);
    backend_cmd
        .args([
            "-m",
            "uvicorn",
            "deeptutor.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            &backend_port.to_string(),
            "--no-access-log",
            "--no-proxy-headers",
        ])
        .env("DEEPTUTOR_HOME", &cfg.home)
        .env("DEEPTUTOR_LAUNCHER_PID", std::process::id().to_string())
        .env("PYTHONUTF8", "1")
        .current_dir(&cfg.home)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // 内置 FFmpeg / Node 前置进 PATH：前者供语音识别/播客/视频转写按裸程序名
    // 查找，后者供 video_lesson 课件管线（build.mjs + WASM 校验）使用。
    // DEEPTUTOR_REMOTION_RUNTIME 指向预装的课件构建运行时（含 node_modules），
    // ensure_runtime 命中后跳过 npm ci——便携版没有 npm。
    {
        let mut paths = Vec::new();
        if let Some(dir) = &cfg.ffmpeg_bin {
            paths.push(dir.clone());
        }
        if let Some(dir) = &cfg.node_bin {
            paths.push(dir.clone());
        }
        if !paths.is_empty() {
            paths.extend(std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default()));
            if let Ok(joined) = std::env::join_paths(&paths) {
                backend_cmd.env("PATH", joined);
            }
        }
    }
    if let Some(dir) = &cfg.remotion_runtime {
        backend_cmd.env("DEEPTUTOR_REMOTION_RUNTIME", dir);
    }
    no_console_window(&mut backend_cmd);

    let backend_tail = new_tail();
    let mut backend = match backend_cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            fail(app, &format!("后端进程启动失败: {e}"), None);
            return;
        }
    };
    spawn_tail_reader(&mut backend, backend_tail.clone());
    let mut children = Children::new();
    children.backend = Some(backend);
    startup_timings.push(("backend_spawned", startup_started.elapsed().as_millis()));

    // Start Node in parallel with the Python backend's boot. The frontend was
    // previously launched only after /health/ready, which serialized two slow
    // startup phases; spawning it here overlaps Node startup with FastAPI's
    // module loading and still waits for both readiness gates before navigating.
    emit(app, "progress", "正在准备学习空间…", None, None);
    let mut frontend_cmd = Command::new(&cfg.node);
    frontend_cmd
        .arg(&cfg.web_server_js)
        .env("PORT", frontend_port.to_string())
        .env("HOSTNAME", "127.0.0.1")
        .env("BACKEND_PORT", backend_port.to_string())
        .env(
            "DEEPTUTOR_API_BASE_URL",
            format!("http://127.0.0.1:{backend_port}"),
        )
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    no_console_window(&mut frontend_cmd);

    let frontend_tail = new_tail();
    let mut frontend = match frontend_cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            let log = tail_snapshot(&backend_tail, 40);
            kill_all(app);
            fail(app, &format!("前端进程启动失败: {e}"), Some(log));
            return;
        }
    };
    spawn_tail_reader(&mut frontend, frontend_tail.clone());
    children.frontend = Some(frontend);
    {
        let state = app.state::<crate::AppState>();
        let mut active = state.children.lock().unwrap();
        if active.closing {
            return;
        }
        *active = children;
    }

    startup_timings.push(("frontend_spawned", startup_started.elapsed().as_millis()));

    emit(app, "progress", "正在唤醒学习助手…", None, None);
    if let Err(reason) = wait_http_ready(app, backend_port, "/health/ready", BACKEND_READY_TIMEOUT, true) {
        let log = format!("{}\n{}", tail_snapshot(&backend_tail, 40), tail_snapshot(&frontend_tail, 20));
        kill_all(app);
        fail(app, &reason, Some(log));
        return;
    }
    startup_timings.push(("backend_ready", startup_started.elapsed().as_millis()));

    emit(app, "progress", "正在打开学习空间…", None, None);
    if let Err(reason) = wait_http_ready(app, frontend_port, "/", FRONTEND_READY_TIMEOUT, false) {
        let log = format!(
            "--- 前端日志(尾) ---\n{}\n\n--- 后端日志(尾) ---\n{}",
            tail_snapshot(&frontend_tail, 30),
            tail_snapshot(&backend_tail, 30)
        );
        kill_all(app);
        fail(app, &reason, Some(log));
        return;
    }
    startup_timings.push(("frontend_ready", startup_started.elapsed().as_millis()));

    // 品牌统一为 LinKey 后，产品名不再用来区分变体（默认配置与 tutor 配置同为
    // LinKey），启动落点固定为品牌入口门 /tutor/lock：Logo + 方法>答案 + 主门卡，
    // 再由入口按档案数分流到 /tutor/profiles 或 /tutor。
    // 落 "/" 会命中上游 LinkKey 的旧双门页（/lock），不能再用。
    let start_path = "tutor/lock";
    let url = format!("http://127.0.0.1:{frontend_port}/{start_path}");
    startup_timings.push(("ready", startup_started.elapsed().as_millis()));
    append_startup_log(&cfg.home, "ready", &startup_timings);
    if let Some(window) = app.get_webview_window("main") {
        if let Ok(parsed) = url.parse::<tauri::Url>() {
            if window.navigate(parsed).is_ok() {
                return;
            }
        }
    }
    // navigate 失败时由 splash 页面监听事件自行跳转
    emit(app, "ready", "LinKey 已就绪", Some(url), None);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn http_ready_rejects_5xx_and_waits_for_ready_body() {
        assert!(!parse_http_ready(b"HTTP/1.1 503 Service Unavailable\r\n\r\n", false));
        assert!(!parse_http_ready(
            b"HTTP/1.1 503 Service Unavailable\r\n\r\n{\"status\":\"not_ready\"}",
            true
        ));
        assert!(!parse_http_ready(b"HTTP/1.1 200 OK\r\n\r\n{\"status\":\"not_ready\"}", true));
        assert!(parse_http_ready(
            b"HTTP/1.1 200 OK\r\ncontent-length: 18\r\n\r\n{\"status\":\"ready\"}",
            true
        ));
        assert!(parse_http_ready(b"HTTP/1.1 307 Temporary Redirect\r\n\r\n", false));
        assert!(parse_http_ready(b"HTTP/1.1 200 OK\r\n\r\n<html>", false));
        assert!(!parse_http_ready(b"", false));
        assert!(!parse_http_ready(b"HTTP/1.1 200 OK\r\n\r\n{\"status\":\"not_ready\",\"other\":\"ready\"}", true));
    }

    #[test]
    fn simplify_strips_verbatim_prefix() {
        // Windows verbatim 前缀 \\?\ 与 UNC 前缀 \\?\UNC\ 都要被剥掉，
        // Node 模块加载器不接受这两个前缀（上游真机踩过的坑）。
        assert_eq!(
            simplify(PathBuf::from(r"\\?\C:\Program Files\app")),
            PathBuf::from(r"C:\Program Files\app")
        );
        assert_eq!(
            simplify(PathBuf::from(r"\\?\UNC\server\share")),
            PathBuf::from(r"\\server\share")
        );
        // 无前缀的路径原样返回。
        let plain = PathBuf::from(r"D:\linktutor\runtime");
        assert_eq!(simplify(plain.clone()), plain);
    }

    #[test]
    fn portable_home_requires_flag_file() {
        let dir = std::env::temp_dir().join("linkey-portable-test");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        // 无 portable.flag：返回 None（安装版行为）。
        assert_eq!(portable_home(&dir), None);
        // 有 portable.flag：返回程序目录本身。
        std::fs::write(dir.join("portable.flag"), b"").unwrap();
        assert_eq!(portable_home(&dir), Some(dir.clone()));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn free_port_binds_loopback_and_is_ephemeral() {
        let p = free_port().expect("应当能分配到一个本地端口");
        assert!(p > 0, "端口号应大于 0");
        // 分配的端口应立即可再次绑定（证明是刚释放的空闲端口）。
        let listener = std::net::TcpListener::bind(("127.0.0.1", p))
            .expect("free_port 返回的端口应立即可用");
        drop(listener);
    }

    #[test]
    fn tail_keeps_capacity_and_snapshots_last_n() {
        let tail = new_tail();
        for i in 0..250 {
            push_tail(&tail, format!("line-{i}"));
        }
        // 容量 200，只保留最后 200 行。
        let all = tail_snapshot(&tail, 1000);
        assert_eq!(all.lines().count(), TAIL_CAPACITY);
        assert!(all.starts_with("line-50"), "最老的应该是 line-50，实际: {}", all);
        assert!(all.ends_with("line-249"));
        // 取最后 3 行。
        let last3 = tail_snapshot(&tail, 3);
        assert_eq!(last3, "line-247\nline-248\nline-249");
    }

    #[test]
    fn seed_knowledge_skips_when_stamped_and_seeded() {
        // 验证播种的幂等保护：已打戳且有卡时不再重复复制（避免每次启动覆盖用户数据）。
        let base = std::env::temp_dir().join("linkey-seed-test");
        let _ = std::fs::remove_dir_all(&base);
        let src = base.join("res");
        let home = base.join("home");
        std::fs::create_dir_all(src.join("knowledge").join("cards")).unwrap();
        std::fs::write(src.join("knowledge").join("index.json"), b"{}").unwrap();
        std::fs::create_dir_all(home.join("knowledge").join("cards")).unwrap();
        std::fs::write(home.join("knowledge").join("index.json"), b"{}").unwrap();
        // 打上当前版本戳：seed_knowledge 应直接 return，不覆盖。
        let version = env!("CARGO_PKG_VERSION");
        std::fs::write(home.join("knowledge").join(".linkey-seed"), format!("{version}\n")).unwrap();
        // 放一个用户修改过的卡，验证不会被覆盖。
        let user_card = home.join("knowledge").join("cards").join("user-card.json");
        std::fs::write(&user_card, b"USER DATA").unwrap();

        seed_knowledge(&src, &home);

        let after = std::fs::read_to_string(&user_card).unwrap();
        assert_eq!(after, "USER DATA", "已播种的目录不应在每次启动被覆盖");
        let _ = std::fs::remove_dir_all(&base);
    }
}
