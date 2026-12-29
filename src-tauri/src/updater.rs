//! 应用内更新：检查 GitHub Releases 上的 latest.json，经镜像列表下载新安装包，
//! minisign 验签后静默安装并重启。
//!
//! 通道：`zhanglaoweicn/linkey-release`（公开仓库，latest.json 与安装包作为 Release 资产）。
//!
//! 镜像策略（2026-12-11 重写）：先并发探测各源速度，按实测从快到慢下载；
//! 每源给固定测速窗口，窗口内达不到 64KB/s **且后面有探测活着的备选源**才换源；
//! 慢但活着的源不换给探测失败的死源，并留作兜底（2026-12-25 修复 0.3.24
//! 把唯一可用的 gh-proxy 换掉、换到三个死源上全灭的问题）。**预算按剩余字节算**
//! （剩余 ÷ 64KB/s + 120 秒开销），不再写死秒数——写死 300 秒意味着 61MB 的包
//! 必须 204KB/s，实测 150KB/s 的源会在 75% 处被掐断，用户白等还看到「失败」。
//! 断点续传文件跨进程保留，换源/重试都不重下。
//! 完整性不依赖镜像——下载物一律用内嵌公钥验签。
//! 便携模式（portable.flag 存在）不支持自更新，直接跳过。
//! 测试钩子：`LINKEY_UPDATE_URL` 覆盖清单地址；`LINKEY_MIRRORS`（逗号分隔）覆盖镜像列表。

use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use minisign_verify::{PublicKey, Signature};
use serde::Deserialize;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_dialog::DialogExt;

const RELEASE_LATEST_URL: &str =
    "https://github.com/zhanglaoweicn/linkey-release/releases/latest/download/latest.json";

/// 镜像顺序即优先级：国内反代在前，GitHub 直连垫底（直连实测 62 KB/s，58MB 要 15 分钟）。
/// 空串代表直连，拼出来就是原始 URL。
const DEFAULT_MIRRORS: &[&str] = &[
    "https://ghfast.top/",
    "https://gh-proxy.com/",
    "https://gh.llkk.cc/",
    "",
];

/// 单源测速窗口：进窗口满 SPEED_WINDOW 还没达到 MIN_ACCEPTABLE_RATE，换源。
const SPEED_WINDOW: Duration = Duration::from_secs(20);
/// 单次尝试的连接超时：连不上就是连不上，10 秒够握手了。
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// 能接受的最低速度，也是**下载预算的唯一依据**（2026-12-11）。
///
/// 0.3.13 的失败真因就在这里：预算是写死的 300 秒，61MB 要 300 秒意味着
/// 至少 204 KB/s，而实测 ghfast 只有 150 KB/s——下到 45MB（75%）被预算
/// 掐断，用户白等 5 分钟，看到的还是「下载超时，请手动下载」。
///
/// 现在预算按字节算，且取一个**明显低于实际观测值**的门槛：32 KB/s。宁可让
/// 慢网用户多等十几分钟把包下完，也不要让他「差 15MB 重新来过」——失败意味着
/// 已消耗的流量和时间全白费，这比慢难受得多。
const BUDGET_MIN_RATE: f64 = 32.0 * 1024.0;

/// 换源阈值：低于这个速度才考虑换源，且**只在后面还有活着的备选源时**换。
/// 比预算门槛高（64 > 32），是为了让「换到更快的源」比「硬等这个慢源」更划算；
/// 但如果这是最后一个源，就闭嘴继续下——没有备选时挑剔只会变成失败。
const MIN_ACCEPTABLE_RATE: f64 = 64.0 * 1024.0;
/// 停滞阈值：低于这个速度视为源已经卡死，哪怕备选源探测失败也值得换过去试。
/// 48KB/s 这种「慢但还在出数据」不在此列——0.3.24 的失败正是把它换成了三个死源。
const STALL_RATE: f64 = 4.0 * 1024.0;
/// 预算里的固定开销：连接、换源、验签、拉起安装器。
const BUDGET_OVERHEAD: Duration = Duration::from_secs(120);
/// 全局硬上限：再慢也不让用户对着进度条等过一小时。
const BUDGET_CAP: Duration = Duration::from_secs(3600);

/// 按「剩余字节 ÷ 最低可接受速度 + 固定开销」算预算，封顶 BUDGET_CAP。
///
/// 61MB 全量 → 约 33 分钟；1GB 运行时 → 封顶 1 小时。都比「差 15MB 就报失败」好。
fn budget_for(remaining: u64) -> Duration {
    let secs = (remaining as f64 / BUDGET_MIN_RATE) as u64 + BUDGET_OVERHEAD.as_secs();
    Duration::from_secs(secs.min(BUDGET_CAP.as_secs()))
}

/// 一个候选下载源及其探测阶段的实测速度（0 表示探测失败/不可达）。
#[derive(Clone)]
struct Candidate {
    url: String,
    probe_rate: f64,
    /// 兜底重试标记：慢但下出过数据的源只回炉一次，避免死循环。
    is_fallback: bool,
}

/// 是否该因为「慢」放弃当前源。
///
/// 三个条件同时满足才换：
///  - 还有没试过的备选源；
///  - 当前源低于换源门槛；
///  - 备选里有一个探测阶段就活着的源（实测 ≥ 换源门槛），或者当前源已经
///    近乎停滞（< STALL_RATE）。
///
/// 反例正是 0.3.24 的现场：gh-proxy 48KB/s，另外三个源探测全 0（DNS 失败/超时）。
/// 旧逻辑只看「还有没试过」，把唯一出数据的源换掉，换到三个死源上全灭。
fn should_switch_source(rate: f64, has_untried: bool, has_live_alternative: bool) -> bool {
    has_untried
        && rate < MIN_ACCEPTABLE_RATE
        && (has_live_alternative || rate < STALL_RATE)
}

/// 并发探测各镜像：每个源只取开头 512KB 或 6 秒，谁快排前面。
///
/// 0.3.13 之前是「第一个通过测速窗口的源就一路用到死」——ghfast 150 KB/s
/// 能过 100 KB/s 的门槛，于是全程只试过这一个源，旁边可能有个 2 MB/s 的
/// 源一次都没被调用过。探测成本是 4×512KB，换的是选对源。
fn rank_candidates(url: &str) -> (Vec<Candidate>, Option<u64>) {
    use std::sync::{Arc, Mutex};

    const PROBE_BYTES: u64 = 512 * 1024;
    const PROBE_TIMEOUT: Duration = Duration::from_secs(6);

    let candidates = artifact_candidates(url);
    // (序号, 实测字节/秒, 该源报的完整大小)
    let scores = Arc::new(Mutex::new(Vec::<(usize, f64, Option<u64>)>::new()));
    let mut handles = Vec::new();

    for (idx, cand) in candidates.iter().enumerate() {
        let cand = cand.clone();
        let scores = Arc::clone(&scores);
        handles.push(std::thread::spawn(move || {
            // 探测失败算 0 分，但**不淘汰**：探测被墙不代表下载也不行，
            // 排序靠后仍然会被试到。
            let mut rate = 0.0f64;
            let mut total: Option<u64> = None;
            if let Ok(client) = reqwest::blocking::Client::builder()
                .connect_timeout(CONNECT_TIMEOUT)
                .timeout(PROBE_TIMEOUT)
                .user_agent("linkey-updater")
                .build()
            {
                let started = Instant::now();
                if let Ok(mut resp) = client
                    .get(&cand)
                    .header(reqwest::header::RANGE, format!("bytes=0-{}", PROBE_BYTES - 1))
                    .send()
                {
                    if resp.status().is_success() {
                        // 206 时 content_length 只是这一段，完整大小在 Content-Range 的斜杠后面。
                        total = resp
                            .headers()
                            .get(reqwest::header::CONTENT_RANGE)
                            .and_then(|v| v.to_str().ok())
                            .and_then(|s| s.rsplit('/').next().map(|t| t.trim().to_string()))
                            .and_then(|t| t.parse::<u64>().ok())
                            .or_else(|| resp.content_length());
                        let mut got = 0u64;
                        let mut buf = [0u8; 32 * 1024];
                        while got < PROBE_BYTES {
                            match resp.read(&mut buf) {
                                Ok(0) => break,
                                Ok(n) => got += n as u64,
                                Err(_) => break,
                            }
                        }
                        let secs = started.elapsed().as_secs_f64().max(0.001);
                        rate = got as f64 / secs;
                    }
                }
            }
            if let Ok(mut list) = scores.lock() {
                list.push((idx, rate, total));
            }
        }));
    }
    for h in handles {
        let _ = h.join();
    }

    let mut list = scores.lock().map(|l| l.clone()).unwrap_or_default();
    // 快的在前；同分（多为 0）保持原顺序，直连垫底的策略不变。
    list.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));
    if list.is_empty() {
        return (
            candidates
                .into_iter()
                .map(|url| Candidate {
                    url,
                    probe_rate: 0.0,
                    is_fallback: false,
                })
                .collect(),
            None,
        );
    }
    // 大小取各源报的最大值：镜像分块返回时可能报得偏小，取大者更保守。
    let total = list.iter().filter_map(|(_, _, t)| *t).max();
    (
        list.iter()
            .map(|(idx, rate, _)| Candidate {
                url: candidates[*idx].clone(),
                probe_rate: *rate,
                is_fallback: false,
            })
            .collect(),
        total,
    )
}

/// minisign 公钥（.updater-keys/linkey.key.pub 的内层 base64），私钥由发布者离线保管。
const PUBKEY_B64: &str = "RWRu7dSqbWSndQBp9/KhRWpF9py9ZR2tNjHQD/SUzOyhe3N5vqEKM0cW";

#[derive(Deserialize, Clone, serde::Serialize)]
struct LayerArtifact {
    url: String,
    signature: String,
}

#[derive(Deserialize, Clone)]
struct PlatformArtifact {
    url: String,
    signature: String,
    /// 基础层指纹。与本地 runtime/base.json 一致时不必重下 1GB 运行时。
    #[serde(default)]
    layer: Option<String>,
    #[serde(default)]
    base: Option<LayerArtifact>,
}

#[derive(Deserialize, Clone)]
struct LatestManifest {
    version: String,
    #[serde(default)]
    notes: String,
    platforms: std::collections::HashMap<String, PlatformArtifact>,
}

#[derive(Clone, serde::Serialize)]
struct UpdateInfo {
    version: String,
    notes: String,
    url: String,
    signature: String,
    layer: Option<String>,
    base: Option<LayerArtifact>,
}

fn mirrors() -> Vec<String> {
    if let Ok(s) = std::env::var("LINKEY_MIRRORS") {
        let list: Vec<String> = s.split(',').map(|m| m.trim().to_string()).collect();
        if !list.is_empty() {
            return list;
        }
    }
    DEFAULT_MIRRORS.iter().map(|m| m.to_string()).collect()
}

fn latest_json_candidates() -> Vec<String> {
    let base = std::env::var("LINKEY_UPDATE_URL").unwrap_or_else(|_| RELEASE_LATEST_URL.to_string());
    mirrors().iter().map(|m| format!("{m}{base}")).collect()
}

fn artifact_candidates(url: &str) -> Vec<String> {
    mirrors().iter().map(|m| format!("{m}{url}")).collect()
}

fn build_client(total: Duration) -> Result<reqwest::blocking::Client, String> {
    reqwest::blocking::Client::builder()
        // 阻塞版没有 read_timeout，只能给单次请求一个总时长；真正的「慢」由
        // download_artifact 里的测速窗口判定（时间 + 字节数双判据）。
        .connect_timeout(CONNECT_TIMEOUT)
        .timeout(total)
        .user_agent("linkey-updater")
        .build()
        .map_err(|e| e.to_string())
}

fn http_get(url: &str, timeout: Duration) -> Result<reqwest::blocking::Response, String> {
    build_client(timeout)?
        .get(url)
        .send()
        .and_then(|r| r.error_for_status())
        .map_err(|e| format!("{url} -> {e}"))
}

/// 断点续传文件放在固定目录，跨进程保留：用户这次下到 40MB 断了，下次接着下，
/// 不再从 0 开始。验签会兜住被写坏的半截文件，所以脏数据不会装进去。
fn resume_dir() -> PathBuf {
    let dir = std::env::temp_dir().join("linkey-update-cache");
    let _ = std::fs::create_dir_all(&dir);
    dir
}

fn human_speed(bytes: u64, secs: f64) -> String {
    if secs <= 0.0 {
        return "0 KB/s".into();
    }
    format!("{:.0} KB/s", bytes as f64 / 1024.0 / secs)
}

fn is_portable(app: &AppHandle) -> bool {
    app.path()
        .resource_dir()
        .map(|d| d.join("portable.flag").is_file())
        .unwrap_or(false)
}

fn parse_manifest(body: &str) -> Option<UpdateInfo> {
    let m: LatestManifest = serde_json::from_str(body).ok()?;
    let a = m.platforms.get("windows-x86_64")?;
    Some(UpdateInfo {
        version: m.version,
        notes: m.notes,
        url: a.url.clone(),
        signature: a.signature.clone(),
        layer: a.layer.clone(),
        base: a.base.clone(),
    })
}

/// 本地已安装的基础层指纹。缺失（老版本安装）视为不同，走一次全量。
fn local_layer(app: &AppHandle) -> Option<String> {
    let path = app.path().resource_dir().ok()?.join("runtime").join("base.json");
    let text = std::fs::read_to_string(path).ok()?;
    let value: serde_json::Value = serde_json::from_str(&text).ok()?;
    value.get("layer")?.as_str().map(|s| s.to_string())
}

// A reachable mirror can still be stale. Compare only valid stable versions,
// independent of mirror order. The first copy wins ties.
fn newest_manifest(current: &semver::Version, bodies: impl Iterator<Item = String>) -> Option<UpdateInfo> {
    let mut best = current.clone();
    let mut result = None;
    for body in bodies {
        let Some(info) = parse_manifest(&body) else { continue };
        let Ok(remote) = semver::Version::parse(&info.version) else { continue };
        if !remote.pre.is_empty() || remote.cmp_precedence(&best).is_le()
            || info.url.trim().is_empty() || info.signature.trim().is_empty()
        {
            continue;
        }
        best = remote;
        result = Some(info);
    }
    result
}

fn check_for_update() -> Option<UpdateInfo> {
    let current = semver::Version::parse(env!("CARGO_PKG_VERSION")).ok()?;
    let bodies = latest_json_candidates().into_iter().filter_map(|ep| {
        http_get(&ep, Duration::from_secs(15)).ok()?.text().ok()
    });
    newest_manifest(&current, bodies)
}

fn create_update_window(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("updater") {
        let _ = w.set_focus();
        return;
    }
    // 品牌跟随构建配置（2026-11-21）：tauri.conf=LinKey / LinkTutor 覆盖配置
    // 各自 productName 不同，弹窗标题不能写死。
    let update_title = app
        .config()
        .product_name
        .clone()
        .map(|p| format!("{p} 更新"))
        .unwrap_or_else(|| "更新".to_string());
    let _ = tauri::WebviewWindowBuilder::new(
        app,
        "updater",
        tauri::WebviewUrl::App("update.html".into()),
    )
    .title(&update_title)
    .inner_size(420.0, 170.0)
    .resizable(false)
    .center()
    .always_on_top(true)
    .build();
}

fn emit_progress(app: &AppHandle, phase: &str, received: u64, total: u64) {
    let _ = app.emit(
        "update-progress",
        serde_json::json!({ "phase": phase, "received": received, "total": total }),
    );
}

/// 带标签的下载进度：更新时可能连续下两个包（更新包 58MB + 运行时 1GB），
/// 不带标签的话进度条会从 100% 跳回 0%，看着像出错。
fn emit_download(app: &AppHandle, label: &str, received: u64, total: u64) {
    let _ = app.emit(
        "update-progress",
        serde_json::json!({
            "phase": "download",
            "received": received,
            "total": total,
            "label": label,
        }),
    );
}

/// 把 url 下载到 dir/file_name，按实测速度从快到慢逐个镜像尝试。
/// 调用方负责创建 dir 与验签。
///
/// 三个判据同时生效：
///  - **先测速再下**：各源先各取 512KB/6 秒，谁快先用谁（见 rank_candidates）；
///  - **过慢换源**：进窗口满 SPEED_WINDOW 仍达不到 MIN_ACCEPTABLE_RATE、且后面
///    确实有探测活着的备选源（或当前源已停滞）才换；慢但活着的源不换给死源；
///  - **断点续传**：半截文件留在 resume_dir()，换源带 Range 接着下；下出过进度
///    的慢源留作兜底，其他源全灭后回到它续传。
///
/// 预算不再是一个写死的秒数：它按剩余字节算（见 budget_for）。这条是 2026-12-11
/// 的修复核心——0.3.13 用固定 300 秒，61MB 的包下到 75% 被掐断，用户白等 5 分钟。
///
/// TOCTOU 加固：dir 由调用方建为随机子目录，验签后立即执行——
/// 固定可预测路径给同用户进程留出了在"验签通过"与"bat 执行"之间替换文件的窗口。
fn download_artifact(
    dir: &Path,
    url: &str,
    file_name: &str,
    label: &str,
    progress: &dyn Fn(&str, u64, u64),
) -> Result<PathBuf, String> {
    let dest = dir.join(file_name);
    // 续传文件用固定名，跨进程复用；落盘时再改名进随机目录。
    let part = resume_dir().join(format!("{file_name}.part"));
    let started = Instant::now();
    let hard_deadline = started + BUDGET_CAP;
    let mut last_err = String::from("无可用下载源");

    let (mut attempts, probed_total) = rank_candidates(url);
    let source_count = attempts.len();
    // 慢但确实下出过数据的源：其他源全部失败后回到它继续续传（只回炉一次）。
    let mut slow_working: Vec<Candidate> = Vec::new();
    log(&format!(
        "下载{label}：{} 个源按实测速度排序，探测到大小 {}",
        source_count,
        probed_total
            .map(|t| format!("{:.1} MB", t as f64 / 1024.0 / 1024.0))
            .unwrap_or_else(|| "未知".into())
    ));

    let mut idx = 0usize;
    while idx < attempts.len() {
        let cand = attempts[idx].clone();
        if Instant::now() >= hard_deadline {
            last_err = timeout_message(label, started.elapsed());
            break;
        }
        let have = std::fs::metadata(&part).map(|m| m.len()).unwrap_or(0);
        // 单请求超时＝这次还允许花的时间。它同时兜住「连上了但不发数据」的假活源：
        // 阻塞版 reqwest 没有 read_timeout，只有整请求超时能打断卡死的 read()。
        let attempt_budget = match probed_total {
            Some(total) => budget_for(total.saturating_sub(have)),
            // 探测没拿到大小（源都不认 Range 或全失败）时给一个宽松上限。
            None => Duration::from_secs(1800),
        };
        let attempt_budget = attempt_budget
            .min(hard_deadline.saturating_duration_since(Instant::now()))
            .max(Duration::from_secs(30));
        let client = build_client(attempt_budget)?;
        let mut req = client.get(&cand.url);
        if have > 0 {
            req = req.header(reqwest::header::RANGE, format!("bytes={have}-"));
        }
        let resp = match req.send() {
            Ok(r) if r.status().is_success() => r,
            Ok(r) if r.status() == reqwest::StatusCode::RANGE_NOT_SATISFIABLE && have > 0 => {
                // 416 说明续传区间已越过文件末尾：若大小已知且已下满，
                // 直接落盘完成；否则清掉损坏的 .part 从头再试。
                if let Some(total) = probed_total {
                    if have == total {
                        std::fs::rename(&part, &dest)
                            .map_err(|e| format!("落盘失败：{e}"))?;
                        progress(label, have, have);
                        log(&format!("{label}已完整存在（{have} 字节），跳过重复下载"));
                        return Ok(dest);
                    }
                }
                let _ = std::fs::remove_file(&part);
                last_err = format!("{} -> HTTP 416（已重置续传）", cand.url);
                idx += 1;
                continue;
            }
            Ok(r) => {
                last_err = format!("{} -> HTTP {}", cand.url, r.status());
                idx += 1;
                continue;
            }
            Err(e) => {
                last_err = format!("{} -> {e}", cand.url);
                idx += 1;
                continue;
            }
        };
        // 镜像不认 Range 时会退回 200 + 全量，这时半截文件作废，从头下。
        let resumed = resp.status() == reqwest::StatusCode::PARTIAL_CONTENT;
        if !resumed && have > 0 {
            let _ = std::fs::remove_file(&part);
        }
        let mut received: u64 = if resumed { have } else { 0 };
        let total = if resumed {
            have + resp.content_length().unwrap_or(0)
        } else {
            resp.content_length().unwrap_or(0)
        };
        // 拿到真实大小后收紧本次截止时间：按「还剩多少字节」而不是按固定秒数。
        let deadline = Instant::now() + budget_for(total.saturating_sub(received));
        log(&format!(
            "下载{label}：源 {}/{} {}（已有 {} / {}，预算 {} 秒）",
            idx + 1,
            attempts.len(),
            if cand.url == url { "GitHub 直连" } else { &cand.url },
            received,
            total,
            deadline.saturating_duration_since(Instant::now()).as_secs()
        ));
        progress(label, received, total);

        let mut file = if resumed {
            std::fs::OpenOptions::new()
                .append(true)
                .create(true)
                .open(&part)
        } else {
            std::fs::File::create(&part)
        }
        .map_err(|e| format!("创建临时文件失败: {e}"))?;

        let mut stream = resp;
        let mut buf = [0u8; 64 * 1024];
        let mut failed = false;
        let base_received = received;
        let mut win_start = Instant::now();
        let mut win_base = received;
        loop {
            match stream.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    if file.write_all(&buf[..n]).is_err() {
                        last_err = "写临时文件失败（磁盘空间不足？）".to_string();
                        failed = true;
                        break;
                    }
                    received += n as u64;
                    if received % (512 * 1024) < n as u64 {
                        progress(label, received, total);
                    }
                    if win_start.elapsed() >= SPEED_WINDOW {
                        let gained = received - win_base;
                        let elapsed = win_start.elapsed();
                        let rate = gained as f64 / elapsed.as_secs_f64();
                        let has_untried = idx + 1 < attempts.len();
                        // 只把「探测阶段实测够快」的源当作值得换过去的备选；
                        // 探测全灭的源（DNS 失败、超时）不配让正在出数据的源让位。
                        let has_live_alternative = attempts[idx + 1..]
                            .iter()
                            .any(|c| c.probe_rate >= MIN_ACCEPTABLE_RATE);
                        if should_switch_source(rate, has_untried, has_live_alternative) {
                            last_err = format!(
                                "{} 过慢（{}），已换源续传",
                                cand.url,
                                human_speed(gained, elapsed.as_secs_f64())
                            );
                            failed = true;
                            break;
                        }
                        if rate < MIN_ACCEPTABLE_RATE {
                            log(&format!(
                                "{} 偏慢（{}），但没有可用备选源，留在当前源继续下载",
                                cand.url,
                                human_speed(gained, elapsed.as_secs_f64())
                            ));
                        }
                        win_start = Instant::now();
                        win_base = received;
                    }
                    if Instant::now() >= deadline || Instant::now() >= hard_deadline {
                        last_err = "本次下载超时，已换源续传".to_string();
                        failed = true;
                        break;
                    }
                }
                Err(e) => {
                    last_err = format!("{} -> {e}", cand.url);
                    failed = true;
                    break;
                }
            }
        }
        drop(file);
        if failed || (total != 0 && received != total) {
            if !failed {
                last_err = format!("{} -> 数据不完整（{received}/{total}）", cand.url);
            }
            log(&format!("{last_err}（已保存 {received} 字节）"));
            // 这个源已经下出过数据却被中途放弃（慢/网络抖动）：留作兜底，
            // 等后面的源都失败后回到它，用 .part 断点续传。
            if received > base_received
                && !cand.is_fallback
                && !slow_working.iter().any(|c| c.url == cand.url)
            {
                let mut fb = cand.clone();
                fb.is_fallback = true;
                slow_working.push(fb);
            }
            if idx + 1 >= attempts.len() && !slow_working.is_empty() {
                for fb in slow_working.drain(..) {
                    log(&format!("回到此前有进度的源续传：{}", fb.url));
                    attempts.push(fb);
                }
            }
            idx += 1;
            continue; // 保留 part，下一个源接着下
        }
        std::fs::rename(&part, &dest).map_err(|e| format!("落盘失败：{e}"))?;
        progress(label, received, received);
        log(&format!("{label}下载完成：{received} 字节"));
        return Ok(dest);
    }
    Err(last_err)
}

/// 超时/放弃时的说明。
///
/// **不再把下载地址拼进文案**：它会被窗口宽度截断（「…//github.com/…/LinKey-Up…」），
/// 又不可选中复制，只会让用户以为拿到了一个坏链接。要地址就走
/// offer_manual_download()——自动进剪贴板 + 一键开浏览器。
fn timeout_message(label: &str, used: Duration) -> String {
    format!(
        "{label}下载超时（已用 {} 秒）。\n\n已下载的部分会保留，再点一次「立即更新」从断点接着下。",
        used.as_secs()
    )
}

/// 验签失败说明下载物已损坏（半截续传文件或镜像返回了错误内容），
/// 留着只会让下一次继续失败——删掉，下次从头来。
fn discard_resume(file_name: &str) {
    let _ = std::fs::remove_file(resume_dir().join(format!("{file_name}.part")));
}

/// 随机更新目录：三个文件（Setup / runtime / 签名）必须同目录，
/// 安装器靠 $EXEDIR 找旁载包。
fn make_update_dir() -> Result<PathBuf, String> {
    let dir = std::env::temp_dir().join(format!(
        "linkey-update-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0)
    ));
    std::fs::create_dir_all(&dir).map_err(|e| format!("创建更新临时目录失败: {e}"))?;
    Ok(dir)
}

fn log(msg: &str) {
    use std::io::Write as _;
    let path = std::env::temp_dir().join("linkey-update.log");
    if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
        let _ = writeln!(
            f,
            "[{}] {}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs())
                .unwrap_or(0),
            msg
        );
    }
}

/// 更新尝试记录。0.3.10 的三次失败循环就是因为没有任何地方记住「这个版本我试过了、
/// 而且没成功」——每次启动都当第一次，同样弹窗、同样失败、同样重启。连失败两次
/// 就停止自动重试，改成人话指引用户手动下载，别让人跟一个必败的循环死磕。
#[derive(serde::Serialize, serde::Deserialize, Default)]
struct UpdateState {
    #[serde(default)]
    version: String,
    #[serde(default)]
    attempts: u32,
    #[serde(default)]
    last_error: String,
}

fn state_path(app: &AppHandle) -> Option<PathBuf> {
    let dir = app.path().app_data_dir().ok()?;
    let _ = std::fs::create_dir_all(&dir);
    Some(dir.join("update_state.json"))
}

fn read_state(app: &AppHandle) -> UpdateState {
    state_path(app)
        .and_then(|p| std::fs::read_to_string(p).ok())
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or_default()
}

fn write_state(app: &AppHandle, st: &UpdateState) {
    if let Some(p) = state_path(app) {
        if let Ok(t) = serde_json::to_string_pretty(st) {
            let _ = std::fs::write(p, t);
        }
    }
}

/// 同版本连续失败达到这个次数就不再自动弹更新框，转为一次性手动指引。
const MAX_AUTO_ATTEMPTS: u32 = 2;

/// 手动下载入口。给浏览器的地址**不带镜像前缀**——`https://ghfast.top/https://github.com/…`
/// 这种双协议地址在地址栏里看着就像钓鱼链接，用户第一反应是不敢点（2026-12-11 反馈）。
/// 镜像只用于应用内下载；浏览器走原域名，被墙了再让用户用页面里的镜像说明。
const MANUAL_DOWNLOAD_URL: &str =
    "https://github.com/zhanglaoweicn/linkey-release/releases/latest/download/LinKey-Update.exe";

/// 把地址放进剪贴板。MessageBox 里的文字既不能选中也不能复制，把长地址塞进去
/// 等于让用户手抄——这是 2026-12-11 那条「无法复制下载地址」反馈的根源。
///
/// 用系统自带的 clip.exe（读 stdin 即复制）：比拉起 PowerShell 快一个量级，
/// 也不会被安全软件当成「脚本执行」报可疑。传的是纯 ASCII 地址，不用担心内码。
fn copy_to_clipboard(text: &str) -> bool {
    use std::io::Write as _;
    use std::os::windows::process::CommandExt;
    let child = std::process::Command::new("clip.exe")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
        .spawn();
    let mut child = match child {
        Ok(c) => c,
        Err(_) => return false,
    };
    if let Some(mut stdin) = child.stdin.take() {
        if stdin.write_all(text.as_bytes()).is_err() {
            return false;
        }
        // 关掉 stdin，clip 才知道输入结束（否则会一直等下去）。
    }
    child.wait().map(|s| s.success()).unwrap_or(false)
}

/// 对话框必须在主线程展示（后台线程直接调用会静默失败）
fn show_dialog(app: &AppHandle, msg: String) {
    let app2 = app.clone();
    let title = app
        .config()
        .product_name
        .clone()
        .map(|p| format!("{p} 更新"))
        .unwrap_or_else(|| "更新".to_string());
    let _ = app.run_on_main_thread(move || {
        app2.dialog().message(msg).title(&title).show(|_| {});
    });
}

/// 自动更新彻底失败时的兜底：**不再往弹窗里塞地址**。
///
/// 旧文案是一整段「请手动安装（把下面的地址复制到浏览器打开…）：https://…」——
/// 三个问题同时踩中（2026-12-11 用户反馈）：
///   1) MessageBox 的文字不可选中，用户复制不了，只能手抄；
///   2) 地址被窗口宽度截断成「…//github.com/…/LinKey-Up…」，看着像坏链接；
///   3) 「请手动安装」让人以为要自己解压、放文件。
/// 现在：地址先自动进剪贴板，弹窗只讲「为什么失败 + 下一步做什么」，
/// 一个按钮直接把浏览器打开到下载地址。
fn offer_manual_download(app: &AppHandle, version: &str, reason: &str) {
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons};
    use tauri_plugin_opener::OpenerExt;

    let copied = copy_to_clipboard(MANUAL_DOWNLOAD_URL);
    let body = format!(
        "自动更新到 {version} 没有成功。\n\n\
         原因：{reason}\n\n\
         {}\
         下载完成后请先从托盘退出 LinKey，再双击安装包（约 58MB）。",
        if copied {
            "下载地址已复制到剪贴板，也可以直接粘到浏览器地址栏。\n"
        } else {
            ""
        }
    );
    let title = app
        .config()
        .product_name
        .clone()
        .map(|p| format!("{p} 更新"))
        .unwrap_or_else(|| "更新".to_string());
    let app2 = app.clone();
    let _ = app.run_on_main_thread(move || {
        let inner = app2.clone();
        app2.dialog()
            .message(body)
            .title(title)
            .buttons(MessageDialogButtons::OkCancelCustom(
                "用浏览器下载".into(),
                "稍后再说".into(),
            ))
            .show(move |go| {
                if go {
                    let _ = inner.opener().open_url(MANUAL_DOWNLOAD_URL, None::<&str>);
                }
            });
    });
}

fn verify_signature(installer: &PathBuf, signature: &str) -> Result<(), String> {
    let pk = PublicKey::from_base64(PUBKEY_B64).map_err(|e| format!("内置公钥异常: {e}"))?;
    // tauri signer 产出的 .sig 是「minisign 文件整体再 base64 一层」，先解外层
    use base64::Engine as _;
    let inner = base64::engine::general_purpose::STANDARD
        .decode(signature.trim())
        .map_err(|e| format!("签名外层解码失败: {e}"))?;
    let sig_text = String::from_utf8(inner).map_err(|e| format!("签名编码异常: {e}"))?;
    let sig = Signature::decode(&sig_text).map_err(|e| format!("签名格式异常: {e}"))?;
    let data = std::fs::read(installer).map_err(|e| format!("读取安装包失败: {e}"))?;
    pk.verify(&data, &sig, false)
        .map_err(|_| "签名验证失败：下载内容与发布者不一致，已取消安装".to_string())
}

/// 安装并重启。**这一步是 0.3.11 更新失败三次的真凶**：
///
/// 安装包声明了 `RequestExecutionLevel admin`，旧代码用 `cmd /C xxx.bat` 去调它。
/// CreateProcess 遇到需要提权的程序只返回 740（ERROR_ELEVATION_REQUIRED），
/// **不会弹 UAC**——cmd 拿到错误码，打一行字，接着执行下一行的 `start 旧版`。
/// 于是用户看到的是：进度条走完 → 窗口关闭 → 重启后还是旧版本，无限循环。
///
/// 修法：改用 PowerShell 的 `Start-Process -Verb RunAs` 拉起安装脚本（ShellExecute
/// 路径，系统才会弹权限框）。脚本本身以管理员身份运行，之后的安装器无需再次提权。
fn install_and_relaunch(installer: &PathBuf) -> Result<(), String> {
    let app_exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let dir = installer
        .parent()
        .map(|d| d.to_path_buf())
        .unwrap_or_else(std::env::temp_dir);
    let bat = dir.join("linkey-install.bat");
    let exit_log = std::env::temp_dir().join("linkey-update-install.log");
    // 先记下本次要装的版本，重启后用来判断到底装上没有。
    log(&format!(
        "准备执行安装脚本（需管理员权限）：installer={}",
        installer.display()
    ));
    std::fs::write(
        &bat,
        format!(
            "@echo off\r\n\
setlocal\r\n\
set /a n=0\r\n\
:wait\r\n\
tasklist /fi \"imagename eq LinKey.exe\" 2>nul | find /i \"LinKey.exe\" >nul\r\n\
if errorlevel 1 goto kill\r\n\
set /a n+=1\r\n\
if %n% geq 90 goto kill\r\n\
timeout /t 1 /nobreak >nul\r\n\
goto wait\r\n\
:kill\r\n\
for /f \"tokens=2\" %%p in ('tasklist /fi \"imagename eq LinKey.exe\" /fo list ^| find /i \"PID:\"') do taskkill /f /t /pid %%p >nul 2>&1\r\n\
timeout /t 3 /nobreak >nul\r\n\
\"{}\" /S\r\n\
echo EXIT=%errorlevel% >> \"{}\"\r\n\
timeout /t 2 /nobreak >nul\r\n\
if exist \"{}\" start \"\" \"{}\"\r\n\
exit\r\n",
            installer.display(),
            exit_log.display(),
            app_exe.display(),
            app_exe.display()
        ),
    )
    .map_err(|e| format!("写安装脚本失败: {e}"))?;

    // 注意：绝不能加 DETACHED_PROCESS——脱离会话的进程弹不出 UAC，正是上一个版本的坑。
    // PowerShell 单引号字符串内需把 ' 转义为 ''，否则路径含撇号会破坏命令。
    let bat_escaped = bat.display().to_string().replace('\'', "''");
    let ps = format!(
        "Start-Process -FilePath 'cmd.exe' -ArgumentList '/c','\"{}\"' -Verb RunAs -WindowStyle Hidden",
        bat_escaped
    );
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        std::process::Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                &ps,
            ])
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW（保留同一会话，UAC 才弹得出来）
            .spawn()
            .map_err(|e| format!("启动安装脚本失败: {e}"))?;
    }
    // 给 PowerShell 与 UAC 对话框一点时间先起来，再让主进程退出腾出文件占用。
    std::thread::sleep(Duration::from_millis(2000));
    Ok(())
}

/// 去掉行内 Markdown 标记（`**`、反引号、列表前缀）。
fn strip_md(s: &str) -> String {
    s.replace("**", "")
        .replace('`', "")
        .trim()
        .trim_start_matches("- ")
        .trim()
        .to_string()
}

/// 从发布说明里提取一行摘要：优先取前两个二级标题（`## ...`），
/// 没有标题就取第一行正文；超长截断。
///
/// 整篇 Markdown 更新日志放进系统 MessageBox 会变成一屏密密麻麻的滚动文字，
/// 用户既读不完也找不到按钮（2026-12-25 反馈）。完整日志留在 Release 页。
fn notes_summary(notes: &str) -> String {
    let mut parts: Vec<String> = Vec::new();
    for line in notes.lines() {
        if let Some(rest) = line.trim().strip_prefix("## ") {
            let cleaned = strip_md(rest);
            if !cleaned.is_empty() {
                parts.push(cleaned);
                if parts.len() == 2 {
                    break;
                }
            }
        }
    }
    if parts.is_empty() {
        if let Some(line) = notes
            .lines()
            .map(str::trim)
            .find(|l| !l.is_empty() && !l.starts_with('#'))
        {
            parts.push(strip_md(line));
        }
    }
    let mut summary = parts.join("；");
    const MAX_CHARS: usize = 60;
    if summary.chars().count() > MAX_CHARS {
        summary = summary.chars().take(MAX_CHARS).collect::<String>() + "…";
    }
    summary
}

fn prompt_and_install(app: AppHandle, info: UpdateInfo) {
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons};
    // 测试钩子：LINKEY_UPDATE_AUTO=1 时跳过确认对话框（仅用于自动化验证更新链路）
    if std::env::var("LINKEY_UPDATE_AUTO").as_deref() == Ok("1") {
        start_download(app, info);
        return;
    }
    let title = app
        .config()
        .product_name
        .clone()
        .map(|p| format!("{p} 更新"))
        .unwrap_or_else(|| "更新".to_string());
    let summary = notes_summary(&info.notes);
    let message = format!(
        "发现新版本 {}，是否下载并安装？\n\n{}\
         下载完成后会自动安装并重启。\n\
         安装时系统会弹出「是否允许此应用对你的设备进行更改」，请点「是」。",
        info.version,
        if summary.is_empty() {
            String::new()
        } else {
            format!("更新内容：{summary}\n\n")
        }
    );
    app.dialog()
        .message(message)
        .title(title)
        .buttons(MessageDialogButtons::OkCancelCustom(
            "立即更新".into(),
            "稍后".into(),
        ))
        .show(move |yes: bool| {
            if !yes {
                return;
            }
            start_download(app, info);
        });
}

fn run_update(app: &AppHandle, info: &UpdateInfo) -> Result<(), String> {
    let dir = make_update_dir()?;
    let setup_name = format!("LinKey_{}_x64-setup.exe", info.version);
    log(&format!(
        "开始更新 v{}（镜像 {} 个，目录 {}）",
        info.version,
        artifact_candidates(&info.url).len(),
        dir.display()
    ));

    // 1. 安装包：壳 + 业务层，约 61MB。每次更新必下。
    // 预算由 download_artifact 按剩余字节自己算，不再传固定秒数——0.3.13 就是
    // 被那个 300 秒害的：61MB 下到 75% 被掐断，白等 5 分钟。
    let progress = |label: &str, got: u64, total: u64| emit_download(app, label, got, total);
    let installer = download_artifact(&dir, &info.url, &setup_name, "更新包", &progress)?;
    log("安装包下载完成");
    emit_progress(app, "verify", 0, 0);
    verify_signature(&installer, &info.signature).map_err(|e| {
        discard_resume(&setup_name);
        format!("安装包校验未通过：{e}")
    })?;

    // 2. 基础层：层号一致就不下——这是把日常更新从 1GB 压到 64MB 的关键。
    let need_base = match (info.layer.as_deref(), local_layer(app).as_deref()) {
        (Some(remote), Some(local)) => remote != local,
        _ => true, // 本地没有 base.json（老安装）→ 当作过期
    };
    if need_base {
        match &info.base {
            Some(base) => {
                log("基础层有变更，下载运行时包（约 1GB）");
                let runtime = download_artifact(
                    &dir, &base.url, "LinKey-runtime.zip", "运行时", &progress,
                )?;
                verify_signature(&runtime, &base.signature).map_err(|e| {
                    discard_resume("LinKey-runtime.zip");
                    format!("运行时包校验未通过：{e}")
                })?;
                log("基础层下载并验签完成");
            }
            None => log("清单未提供基础层，沿用本地运行时"),
        }
    } else {
        log("基础层未变，跳过运行时下载");
    }

    emit_progress(app, "install", 0, 0);
    install_and_relaunch(&installer)
}

fn note_attempt(app: &AppHandle, version: &str, err: Option<&str>) {
    let mut st = read_state(app);
    if st.version != version {
        st.version = version.to_string();
        st.attempts = 0;
    }
    st.attempts = st.attempts.saturating_add(1);
    if let Some(e) = err {
        st.last_error = e.to_string();
    }
    write_state(app, &st);
}

fn start_download(app: AppHandle, info: UpdateInfo) {
    std::thread::spawn(move || {
        create_update_window(&app);
        emit_progress(&app, "start", 0, 0);
        match run_update(&app, &info) {
            Ok(()) => {
                // 记账在「安装脚本已拉起」这一刻：脚本能不能装成，要到下次启动才知道，
                // 下次启动比对版本号来清算（见 spawn_check）。
                note_attempt(&app, &info.version, None);
                log("安装脚本已启动，应用退出");
                app.exit(0);
            }
            Err(e) => {
                log(&format!("更新失败: {e}"));
                note_attempt(&app, &info.version, Some(&e));
                emit_progress(&app, "error", 0, 0);
                show_dialog(&app, format!("更新失败：\n{e}"));
            }
        }
    });
}

pub fn spawn_check(app: AppHandle) {
    std::thread::spawn(move || {
        if is_portable(&app) {
            return; // 便携版不自更新：数据在程序目录内，更新流程见 README
        }
        if std::env::var("DEEPTUTOR_DEV").as_deref() == Ok("1") {
            return;
        }
        // 等应用与 sidecar 稳定后再检查，避免与启动流程抢资源
        std::thread::sleep(Duration::from_secs(8));

        // 清算上次的尝试：如果当前版本已经追平（或超过）上次的目标版本，
        // 说明那次其实是装成功了的——把记账清零，别让历史失败影响下一次判断。
        let cur = env!("CARGO_PKG_VERSION");
        let mut st = read_state(&app);
        if !st.version.is_empty() {
            let caught_up = semver::Version::parse(cur)
                .ok()
                .zip(semver::Version::parse(&st.version).ok())
                .map(|(now, target)| now >= target)
                .unwrap_or(false);
            if caught_up {
                log(&format!(
                    "版本已升到 {cur}（上次目标 {}），更新记账清零",
                    st.version
                ));
                st = UpdateState::default();
                write_state(&app, &st);
            }
        }

        if let Some(info) = check_for_update() {
            if st.version == info.version && st.attempts >= MAX_AUTO_ATTEMPTS {
                log(&format!(
                    "v{} 已自动尝试 {} 次仍未生效，改为手动指引",
                    info.version, st.attempts
                ));
                let reason = if st.last_error.is_empty() {
                    "安装完成后版本没有变化".to_string()
                } else {
                    // 旧版本会把下载地址塞进错误串，历史记录里可能还是老格式：
                    // 只取第一行，别把 URL 又带回弹窗。
                    st.last_error
                        .lines()
                        .next()
                        .unwrap_or("未知原因")
                        .trim()
                        .to_string()
                };
                offer_manual_download(&app, &info.version, &reason);
                return;
            }
            prompt_and_install(app, info);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn select_versions(versions: &[&str]) -> Option<String> {
        let bodies = versions.iter().map(|version| serde_json::json!({
            "version": version,
            "platforms": {"windows-x86_64": {"url":"https://example.invalid/update", "signature":"test"}}
        }).to_string());
        newest_manifest(&semver::Version::new(0, 3, 105), bodies).map(|v| v.version)
    }

    #[test]
    fn stale_mirror_does_not_hide_newer_manifest() {
        for versions in [
            ["0.3.105", "bad", "0.3.106", "0.3.107"],
            ["0.3.107", "0.3.106", "bad", "0.3.104"],
        ] {
            assert_eq!(select_versions(&versions).as_deref(), Some("0.3.107"));
        }
    }

    #[test]
    fn stable_update_rejects_preview_downgrade_and_build_only_change() {
        assert!(select_versions(&["0.3.106-rc.1", "0.3.104", "0.3.105+build", "bad"]).is_none());
    }


    /// 更新弹窗只展示一行摘要：不再把整篇 Markdown 更新日志塞进 MessageBox。
    #[test]
    fn notes_summary_is_short_and_readable() {
        let notes = "# LinKey v0.3.24\n\n## 新增：学生壳「学习中心」四件套 + 学科策略升级\n\n- **练习中心**：……\n- **学习计划**：……\n\n## 画图解题与视频课件提质\n\n- 很多细节……\n\n## 第三段\n\n- 不应出现";
        let s = notes_summary(notes);
        assert_eq!(s, "新增：学生壳「学习中心」四件套 + 学科策略升级；画图解题与视频课件提质");
        assert!(s.chars().count() <= 61);
        assert_eq!(notes_summary(""), "");
        assert_eq!(notes_summary("# 只有标题\n\n- **要点**：内容"), "要点：内容");
    }

    /// 换源判据：0.3.24 的现场必须被判死——gh-proxy 48KB/s 是唯一活源，
    /// 另外三个源探测全 0（DNS 失败/超时），不能把它换掉。
    #[test]
    fn does_not_abandon_only_working_slow_source() {
        let slow_working = 48.0 * 1024.0;
        assert!(
            !should_switch_source(slow_working, true, false),
            "慢但活着、备选全是死源时必须留着"
        );
        assert!(
            should_switch_source(slow_working, true, true),
            "后面有探测活着的更快源时应当换"
        );
        assert!(
            should_switch_source(1.0 * 1024.0, true, false),
            "近乎停滞时可以试一下探测失败的备选"
        );
        assert!(
            !should_switch_source(slow_working, false, true),
            "没有没试过的备选时不再换"
        );
    }

    /// 预算公式：0.3.13 的「固定 300 秒」必须在这里被判死。
    ///
    /// 61MB 只有 ≥204KB/s 才下得完，实测 ghfast 给 150KB/s——于是 75% 处被掐断。
    /// 现在预算按剩余字节算：61MB / 32KB/s ≈ 1980 秒 + 120 秒开销。
    #[test]
    fn budget_scales_with_remaining_bytes() {
        let b = budget_for(60_620_581);
        assert!(
            b.as_secs() > 1500,
            "61MB 的预算必须远大于 300 秒（旧值），实际 {} 秒",
            b.as_secs()
        );
        assert_eq!(budget_for(0), BUDGET_OVERHEAD, "空文件只给固定开销");
        assert_eq!(budget_for(1_020_000_000), BUDGET_CAP, "1GB 运行时封顶");
        // 预算 ÷ 剩余字节 必须约等于「最低可接受速度」，且它必须比换源门槛更宽容，
        // 否则「过得了换源门槛的源」和「下得完的源」又会是两套标准。
        let rate =
            61_000_000f64 / (budget_for(61_000_000).as_secs() - BUDGET_OVERHEAD.as_secs()) as f64;
        assert!((rate - BUDGET_MIN_RATE).abs() / BUDGET_MIN_RATE < 0.02);
        assert!(
            BUDGET_MIN_RATE < MIN_ACCEPTABLE_RATE,
            "预算门槛必须比换源门槛宽松，否则慢源永远下不完"
        );
    }

    /// 端到端：限速本地源 + 死镜像 + 断点续传。
    ///
    /// 先起测试源（约 150KB/s，正是 ghfast 的实测速度）：
    ///   python .build-cache/upd-test/server.py 8899
    /// 再跑：
    ///   cargo test --release updater::tests -- --ignored --nocapture
    ///
    /// 这个用例要证明三件事：死镜像排到最后、半截文件用 Range 接着下、
    /// 慢源也能在预算内下完（旧代码在 300 秒处就会放弃）。
    #[test]
    #[ignore = "需要本地测试源，见注释"]
    fn downloads_from_slow_mirror_and_resumes() {
        std::env::set_var(
            "LINKEY_MIRRORS",
            "http://127.0.0.1:1/,http://127.0.0.1:8899/",
        );
        let dir = std::env::temp_dir().join("linkey-updtest");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        // 预置一半：验证续传走的是 Range，不是从头再来。
        let half = 4 * 1024 * 1024u64;
        let part = resume_dir().join("dummy.bin.part");
        std::fs::write(&part, vec![0u8; half as usize]).unwrap();

        let started = Instant::now();
        let path = download_artifact(
            &dir,
            // 必须 .exe 结尾：测试源按后缀分流，.exe 才回包体，其他回清单。
            "http://127.0.0.1:8899/LinKey-Update.exe",
            "dummy.bin",
            "测试包",
            &|_, _, _| {},
        )
        .expect("慢源也应当下完，不该在预算处放弃");
        let took = started.elapsed();
        let size = std::fs::metadata(&path).unwrap().len();
        assert_eq!(size, 8 * 1024 * 1024, "文件大小不对：{}", size);
        // 8MB 里已有 4MB，剩 4MB 按 150KB/s 约 27 秒；给足余量。
        assert!(took.as_secs() < 180, "耗时异常：{:?}", took);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
