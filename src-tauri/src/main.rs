#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod sidecar;
mod updater;

use sidecar::Children;
use std::sync::Mutex;
use tauri::{Manager, RunEvent};
use tauri_plugin_opener::OpenerExt;

pub struct AppState {
    pub children: Mutex<Children>,
    startup_error: Mutex<Option<String>>,
}

/// 弹窗拦截：WebView2 的 `window.open`/`target=_blank`（含沙箱 iframe 内）默认会被
/// 丢弃，导致内置浏览页的「在浏览器中打开」按钮与外链全部无反应。这里统一接管：
/// 外部 http(s) 地址交给系统默认浏览器，内部地址（随机端口的本地 UI）一律拒绝。
///
/// 注意：`url` crate 的 `host_str()` 对 IPv6 返回**带方括号**的形式（如 `"[::1]"`），
/// 不能直接与 `"::1"` 比较——这正是 0.3.19 里 IPv6 回环地址被漏判为外链的根因。
fn is_external_browser_url(url: &tauri::Url) -> bool {
    matches!(url.scheme(), "http" | "https")
        && !matches!(
            url.host_str(),
            Some("127.0.0.1") | Some("localhost") | Some("::1") | Some("[::1]")
        )
}

/// True only when `raw` is an http origin whose host is an exact loopback host.
/// Prefix checks such as `starts_with("http://localhost")` also match
/// `http://localhost.evil.com` / `http://127.0.0.1@evil.com`, which would grant
/// camera/microphone access to attacker pages.
fn is_local_ui_origin(raw: &str) -> bool {
    let Ok(url) = raw.parse::<tauri::Url>() else {
        return false;
    };
    matches!(url.scheme(), "http")
        && matches!(
            url.host_str(),
            Some("127.0.0.1") | Some("localhost") | Some("::1") | Some("[::1]")
        )
}

/// 相机/麦克风权限自动授权（2026-11-21 真机修复）。
///
/// 背景：后端每次启动用随机端口承载本地 UI（127.0.0.1:<随机>），WebView2 的
/// 相机权限按 origin 记忆——端口一变就重新弹权限确认窗。用户没注意弹窗时
/// getUserMedia 挂起或失败（界面表现为"正在启动相机…"+"无法播放媒体"，
/// 高拍仪读题全链路不可用）。这里在壳层注册 WebView2 PermissionRequested
/// 回调：**仅对本机 UI origin 的相机/麦克风**自动 Allow，其余一律交回默认
/// 流程（不放大任何外部页面的权限）。
#[cfg(target_os = "windows")]
fn attach_media_permissions(app: &tauri::AppHandle) {
    use tauri::Manager;
    let Some(win) = app.get_webview_window("main") else {
        return;
    };
    let _ = win.with_webview(|webview| {
        use webview2_com::Microsoft::Web::WebView2::Win32::*;
        use webview2_com::{string_from_pcwstr, PermissionRequestedEventHandler};
        use windows_strings::{PCWSTR, PWSTR};
        let controller = webview.controller();
        let core = match unsafe { controller.CoreWebView2() } {
            Ok(c) => c,
            Err(e) => {
                eprintln!("permission hook: CoreWebView2 unavailable: {e}");
                return;
            }
        };
        let handler = PermissionRequestedEventHandler::create(Box::new(move |_sender, args| {
            if let Some(args) = args {
                // 0.39 的 getter 是 out-param 风格（unsafe fn Uri(&self, out: *mut PWSTR)）
                let mut uri = PWSTR::null();
                let uri_ok = unsafe { args.Uri(&mut uri) }.is_ok() && !uri.is_null();
                let origin_ok = if uri_ok {
                    let s = string_from_pcwstr(&PCWSTR(uri.as_ptr()));
                    is_local_ui_origin(&s)
                } else {
                    false
                };
                if origin_ok {
                    let mut kind = COREWEBVIEW2_PERMISSION_KIND_UNKNOWN_PERMISSION;
                    let _ = unsafe { args.PermissionKind(&mut kind) };
                    if kind == COREWEBVIEW2_PERMISSION_KIND_CAMERA
                        || kind == COREWEBVIEW2_PERMISSION_KIND_MICROPHONE
                    {
                        let _ = unsafe { args.SetState(COREWEBVIEW2_PERMISSION_STATE_ALLOW) };
                    }
                }
            }
            Ok(())
        }));
        let mut token = 0;
        if let Err(e) = unsafe { core.add_PermissionRequested(&handler, &mut token) } {
            eprintln!("permission hook: add_PermissionRequested failed: {e}");
            return;
        }
        // COM 回调须存活到进程结束（单窗口、一次性注册，泄漏可接受）
        std::mem::forget(handler);
    });
}

#[cfg(not(target_os = "windows"))]
fn attach_media_permissions(_app: &tauri::AppHandle) {}

/// 外链打开命令（2026-11-22）。
///
/// 前端在桌面壳里统一通过 `window.__TAURI__.core.invoke("open_external")`
/// 调这里，用系统默认浏览器打开 http(s) 外链。原因：WebView2 的
/// target=_blank / window.open 新窗口事件在真机上不可靠，用户点了没反应。
/// 只放行 http(s)，避免被页面骗去执行本地协议（file:/ms-…:）。
#[tauri::command]
fn open_external(app: tauri::AppHandle, url: String) -> Result<(), String> {
    let trimmed = url.trim();
    if !(trimmed.starts_with("https://") || trimmed.starts_with("http://")) {
        return Err("只允许打开 http(s) 链接".into());
    }
    app.opener()
        .open_url(trimmed.to_string(), None::<&str>)
        .map_err(|e| e.to_string())
}

// A spawn error can precede registration of the splash event handler.
// Only expose its summary to the bundled page, never the child process logs.
#[tauri::command]
fn startup_error(window: tauri::WebviewWindow, state: tauri::State<'_, AppState>) -> Option<String> {
    let url = window.url().ok()?;
    if window.label() != "main"
        || !(url.scheme() == "tauri" || url.host_str() == Some("tauri.localhost"))
    {
        return None;
    }
    state.startup_error.lock().ok()?.clone()
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![open_external, startup_error])
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.set_focus();
            }
        }))
        .setup(|app| {
            app.manage(AppState {
                children: Mutex::new(Children::new()),
                startup_error: Mutex::new(None),
            });
            let handle = app.handle().clone();
            let open_handle = handle.clone();
            let product = app
                .config()
                .product_name
                .clone()
                .unwrap_or_else(|| "LinKey".to_string());
            tauri::WebviewWindowBuilder::new(
                app,
                "main",
                tauri::WebviewUrl::App("index.html".into()),
            )
            .title(&product)
            .inner_size(1360.0, 900.0)
            .min_inner_size(960.0, 640.0)
            .on_new_window(move |url, _features| {
                if is_external_browser_url(&url) {
                    let url = url.to_string();
                    let open_handle = open_handle.clone();
                    std::thread::spawn(move || {
                        if let Err(e) = open_handle.opener().open_url(url, None::<&str>) {
                            eprintln!("failed to open url in browser: {e}");
                        }
                    });
                }
                tauri::webview::NewWindowResponse::Deny
            })
            .build()?;
            attach_media_permissions(app.handle());
            std::thread::spawn(move || sidecar::orchestrate(&handle));
            updater::spawn_check(app.handle().clone());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|app, event| match event {
            RunEvent::ExitRequested { .. } | RunEvent::Exit => {
                sidecar::kill_children(&app.state::<AppState>());
            }
            _ => {}
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(s: &str) -> tauri::Url {
        s.parse::<tauri::Url>().unwrap()
    }

    #[test]
    fn external_browser_url_only_remote_http() {
        // 远程 http(s)：放行给系统浏览器。
        assert!(is_external_browser_url(&url("https://example.com/x")));
        assert!(is_external_browser_url(&url("http://example.com")));
        // 本机 UI（随机端口承载的本地界面）：一律拒绝，防止新窗口逃逸到浏览器。
        assert!(!is_external_browser_url(&url("http://127.0.0.1:54321/tutor")));
        assert!(!is_external_browser_url(&url("http://localhost:3000/x")));
        assert!(!is_external_browser_url(&url("http://[::1]:8080")));
        // 非 http(s) 协议（file/ms-…/自定义协议）：拒绝，防本地协议劫持。
        assert!(!is_external_browser_url(&url("file:///C:/Windows/system32/calc.exe")));
        assert!(!is_external_browser_url(&url("ms-settings://bluetooth")));
        assert!(!is_external_browser_url(&url("javascript:alert(1)")));
    }

    #[test]
    fn external_url_with_port_or_userinfo_still_classified() {
        // 带端口/路径/query 的远程地址仍是外链；本地端口仍拒绝。
        assert!(is_external_browser_url(&url("https://example.com:8443/a?b=c")));
        assert!(!is_external_browser_url(&url("http://127.0.0.1:1/")));
    }

    #[test]
    fn local_ui_origin_requires_exact_loopback_host() {
        assert!(is_local_ui_origin("http://127.0.0.1:54321/tutor"));
        assert!(is_local_ui_origin("http://localhost:3000/"));
        assert!(is_local_ui_origin("http://[::1]:8080/x"));
        // 这些前缀/用户信息形式绝不能获得相机麦克风自动授权。
        assert!(!is_local_ui_origin("http://localhost.evil.com/"));
        assert!(!is_local_ui_origin("http://127.0.0.1.evil.com/"));
        assert!(!is_local_ui_origin("http://127.0.0.1@evil.com/"));
        assert!(!is_local_ui_origin("https://127.0.0.1/"));
        assert!(!is_local_ui_origin("file:///C:/Windows/system32/calc.exe"));
    }
}

