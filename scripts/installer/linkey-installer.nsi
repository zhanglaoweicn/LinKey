; LinKey 安装器（2026-12-09）
;
; 两种产物共用这一份模板，靠编译期宏 EMBED_RUNTIME 区分：
;
;   LinKey-Setup.exe  —— 完整包：运行时(973MB) + 业务层(62MB) 全部内嵌。
;                        用户只下一个文件，双击装完即用。
;   LinKey-Update.exe —— 更新包：只含业务层，约 66MB。给应用内自动更新用，
;                        用户在 Release 页看不到它，也不需要手动下载。
;
; 运行时 = python/latex/ffmpeg/node（解压后约 2.6GB，几乎不变）
; 业务层 = web/deeptutor（每次发版都变）—— 分开是为了让日常更新只下 66MB。
; 解压统一用系统自带 tar.exe（Windows 10 1803+ bsdtar），零外部依赖。
;
; 由 scripts/make_installer.py 渲染 {{SHELL_EXE}}/{{APP_ZIP}}/{{VERSION}} 等后编译。

Unicode true
ManifestDPIAware true

!define APPNAME "LinKey"
!define VERSION "{{VERSION}}"
!define COMPANY "LinKey Community"
!define EXE "LinKey.exe"
!define RUNTIME_ZIP "LinKey-runtime.zip"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\app.linkey.desktop"

; 品牌资源（scripts/make_installer_assets.py 生成）。
; 不指定的话 NSIS 用的是自家 modern-install.ico——那个蓝黄地球+盾牌图标，
; 下载下来跟应用图标毫无关系，用户第一眼就当成来路不明的东西。
!define INSTALLER_ICON "{{INSTALLER_ICON}}"
!define WELCOME_BMP "{{WELCOME_BMP}}"
!define HEADER_BMP "{{HEADER_BMP}}"

{{EMBED_DEFINE}}

Name "${APPNAME} ${VERSION} 安装向导"
OutFile "{{OUT_DIR}}\{{OUT_FILE}}"
VIProductVersion "{{VERSION}}.0"
VIAddVersionKey "ProductName" "${APPNAME}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "LinKey 桌面端安装程序"
VIAddVersionKey "CompanyName" "${COMPANY}"
VIAddVersionKey "LegalCopyright" "Copyright (c) 2026 LinKey Community"
InstallDir "$PROGRAMFILES64\${APPNAME}"
RequestExecutionLevel admin

; 内嵌的运行时本身就是 zip（DEFLATE 过了），再 lzma 压一遍既压不动又要多烧
; 十几分钟编译时间 —— 对它单独关掉压缩（见下面的 SetCompress off）。
; 完整包整体用 zlib：比 lzma 快一个量级，剩下的知识库文本还能压一压。
!ifdef EMBED_RUNTIME
  SetCompressor zlib
!else
  SetCompressor /SOLID lzma
!endif

!define APP_ZIP "LinKey-app.zip"

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
Var TarPath
!include "FileFunc.nsh"
!insertmacro DriveSpace
!define MUI_ABORTWARNING
; 安装器本体图标 = 应用图标；卸载器同图标（MUI_UNICON 不设的话卸载窗口还是地球）。
!define MUI_ICON "${INSTALLER_ICON}"
!define MUI_UNICON "${INSTALLER_ICON}"
!define MUI_HEADERIMAGE
!define MUI_HEADERIMAGE_BITMAP "${HEADER_BMP}"
!define MUI_WELCOMEFINISHPAGE_BITMAP "${WELCOME_BMP}"
!ifdef EMBED_RUNTIME
!define MUI_WELCOMEPAGE_TITLE "欢迎安装 LinKey"
!define MUI_WELCOMEPAGE_TEXT "只需这一个安装包，内置 Python、Node.js 和视频工具。如缺少 Microsoft WebView2，将按微软许可安装该运行时。$\r$\n$\r$\n请选择空文件夹，建议预留 5 GB 空间。$\r$\n$\r$\n安装后，在设置中选择模型服务并填写自己的密钥。在线解题、语音和插图可能消耗套餐额度。"
!define MUI_FINISHPAGE_TEXT "启动后，请在设置中配置模型服务。使用 Agent Plan 时，可在快速配置中填写密钥。$\r$\n$\r$\n建议先用一道不含姓名和学校信息的示例题试用。"
!endif
!insertmacro MUI_PAGE_WELCOME
!ifdef EMBED_RUNTIME
!insertmacro MUI_PAGE_DIRECTORY
!endif
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\${EXE}"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Function .onInit
  ${Unless} ${RunningX64}
    MessageBox MB_ICONSTOP "LinKey 需要 64 位 Windows。" /SD IDOK
    Abort
  ${EndUnless}
  StrCpy $TarPath "$WINDIR\Sysnative\tar.exe"
  IfFileExists "$TarPath" tar_ready
  StrCpy $TarPath "$SYSDIR\tar.exe"
  IfFileExists "$TarPath" tar_ready
  MessageBox MB_ICONSTOP "未找到 Windows 系统解压工具 tar.exe。请更新或修复 Windows 后重试。" /SD IDOK
  Abort
tar_ready:
  SetRegView 32
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "{{SHELL_DIR}}\WebView2Loader.dll"
  File "{{OUT_DIR}}\LinKeyWebViewCheck.exe"
  File "{{OUT_DIR}}\LinKeyLegacyMedia.exe"
  nsExec::ExecToStack '"$PLUGINSDIR\LinKeyWebViewCheck.exe"'
  Pop $0
  Pop $1
!ifdef EMBED_RUNTIME
  Goto WVReady
!else
  StrCmp $0 "0" WVReady
  MessageBox MB_ICONEXCLAMATION|MB_YESNO "需要 Microsoft Edge WebView2 Runtime 才能启动 LinKey。现在打开微软下载页吗？安装后请重新运行本安装包。" /SD IDNO IDNO WVExit
  ExecShell "open" "https://developer.microsoft.com/microsoft-edge/webview2/"
WVExit:
  SetErrorLevel 23
  Abort
!endif
WVReady:
  ; 认回上一次的安装位置——但只在「确实装过、而且还需要装回原处」时。
  ;
  ; 2026-12 踩过：本机测试时把 LinKey 装进过 D:\...\.build-cache\installer-real，
  ; 卸载项 InstallLocation 留了这条路径；之后每次双击安装向导，目录页都默认
  ; 显示那个 D 盘缓存目录。用户看到的是"安装包把默认路径写死到了 D 盘"，
  ; 实际是这段无条件的路径继承。三个约束：
  ;   1) 注册表里有值；
  ;   2) 那个目录里真的躺着 ${EXE}（路径没被删/没被挪走，不是条脏记录）；
  ;   3) 还在装同一件事——完整包只有静默安装（应用内更新 / 无人值守）才沿用，
  ;      用户手动点向导时一律回到 $PROGRAMFILES64\LinKey。
  ReadRegStr $0 HKLM "${UNINST_KEY}" "InstallLocation"
  ${If} $0 != ""
  ${AndIf} ${FileExists} "$0\${EXE}"
!ifdef EMBED_RUNTIME
    ${If} ${Silent}
      StrCpy $INSTDIR $0
    ${EndIf}
!else
    ; 更新包只含业务层，必须写回原位，否则业务层落进空目录、旧版没动。
    StrCpy $INSTDIR $0
!endif
  ${EndIf}

!ifndef EMBED_RUNTIME
  ; An update must remain in the existing installation directory.
  IfFileExists "$INSTDIR\${EXE}" 0 need_setup
  IfFileExists "$INSTDIR\Uninstall LinKey.exe" 0 need_setup
  IfFileExists "$EXEDIR\${RUNTIME_ZIP}" runtime_ok
  IfFileExists "$INSTDIR\runtime\framehost\LinKeyFrameHost.exe" runtime_ok
need_setup:
  MessageBox MB_ICONEXCLAMATION|MB_YESNO "这是更新包。首次安装只需下载 LinKey-Setup.exe。$\r$\n$\r$\n现在打开 LinKey 下载页吗？" /SD IDNO IDNO no_setup
  ExecShell "open" "https://github.com/zhanglaoweicn/linkey-release/releases/latest"
no_setup:
  Abort
runtime_ok:
!endif

FunctionEnd

; 装之前把 LinKey 关掉。
;
; 这里**不做「在不在跑」的探测**：试过两种都不靠谱——tasklist + find 在
; nsExec 里会因为命令行引号被吃掉而漏判（实测 explorer.exe 都判成「没在跑」），
; 用 CreateFile 试探又受共享模式语义影响，同样会假绿。既然 taskkill 对
; 「没这个进程」只是返回 128、无副作用，那就别猜了：一律先关，再让改名兜底。
Function CloseRunningApp
  ${IfNot} ${FileExists} "$INSTDIR\${EXE}"
    Return
  ${EndIf}
  ; /T 连子进程一起结束：sidecar 的 python/node 也在 $INSTDIR 里，留着会锁住
  ; runtime 下的文件，业务层替换就会失败。没在跑时返回 128，忽略即可。
  ;
  ; 不弹确认框：应用内自动更新本来就是静默关掉的，两边行为保持一致；对话记录
  ; 逐轮落盘，重启后接着看得到。只在「确实装过」时才动手，全新安装不该碰同名进程。
  nsExec::ExecToLog '"$SYSDIR\taskkill.exe" /F /T /IM ${EXE}'
  Sleep 800
FunctionEnd

Section "Install"
  ; 在用户确认安装位置后才关闭旧版。新安装不能占用已有文件的目录。
  IfFileExists "$INSTDIR\*.*" 0 install_ready
  IfFileExists "$INSTDIR\${EXE}" 0 inspect_folder
  IfFileExists "$INSTDIR\Uninstall LinKey.exe" install_ready
inspect_folder:
  FindFirst $R0 $R1 "$INSTDIR\*.*"
inspect_next:
  StrCmp $R1 "" inspect_done
  StrCmp $R1 "." inspect_skip
  StrCmp $R1 ".." inspect_skip
  FindClose $R0
  MessageBox MB_ICONSTOP "目标文件夹已有其他文件，请为 LinKey 选择一个空文件夹。" /SD IDOK
  Abort
inspect_skip:
  FindNext $R0 $R1
  Goto inspect_next
inspect_done:
  FindClose $R0
install_ready:
  ${GetRoot} "$INSTDIR" $R0
  ${DriveSpace} "$R0\" "/D=F /S=M" $R1
  StrCpy $R2 512
!ifdef EMBED_RUNTIME
  StrCpy $R2 3900
!else
  ${If} ${FileExists} "$EXEDIR\${RUNTIME_ZIP}"
    StrCpy $R2 3900
  ${EndIf}
!endif
  ${If} $R1 != ""
  ${AndIf} $R1 < $R2
    MessageBox MB_ICONSTOP "目标盘可用空间为 $R1 MB，至少需要 $R2 MB。请清理空间或改选其他位置。" /SD IDOK
    Abort
  ${EndIf}
  ; Refuse interrupted state before touching the old installation.
  IfFileExists "$INSTDIR\runtime\.lk-prev" interrupted
  IfFileExists "$INSTDIR\runtime\.lk-new" interrupted
!ifdef EMBED_RUNTIME
  nsExec::ExecToStack '"$PLUGINSDIR\LinKeyWebViewCheck.exe"'
  Pop $0
  Pop $1
  StrCmp $0 "0" HaveWebView
  DetailPrint "正在安装 Microsoft Edge WebView2 Runtime…"
  SetOutPath "$PLUGINSDIR"
  SetCompress off
  File "{{OUT_DIR}}\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
  SetCompress auto
  ExecWait '"$PLUGINSDIR\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" /silent /install' $0
  Delete "$PLUGINSDIR\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
  nsExec::ExecToStack '"$PLUGINSDIR\LinKeyWebViewCheck.exe"'
  Pop $0
  Pop $1
  StrCmp $0 "0" HaveWebView
  MessageBox MB_ICONSTOP "WebView2 安装后仍不可用。请检查系统策略和系统盘空间。" /SD IDOK
  SetErrorLevel 23
  Abort
HaveWebView:
!endif
  Call CloseRunningApp
  SetOutPath "$INSTDIR"
  ; 上一轮改名兜底留下的旧壳：那时它还在跑，现在应该已经退了。
  Delete "$INSTDIR\${EXE}.old"

  ; ── 1a. 运行时（python/latex/ffmpeg/node）──
  ; zip 内是 runtime/ 的内容（无 runtime/ 前缀）——sidecar 按 resource_dir()
  ; 下的 runtime 子目录找 python/node/web，必须解进 $INSTDIR\runtime
  ; （注释行尾不能留反斜杠：makensis 当作续行，会把下一行 DetailPrint 吞掉）
  CreateDirectory "$INSTDIR\runtime"

!ifdef EMBED_RUNTIME
  ; 完整包：运行时就在安装包里。先释放到安装目录而不是 $PLUGINSDIR，
  ; 这样临时 zip 占的是用户选的盘，不会把系统盘塞满；解压完立刻删掉。
  ; 峰值 = 973MB(zip) + 2.6GB(解压结果) ≈ 3.6GB。
  DetailPrint "正在释放内置运行环境…"
  Delete "$INSTDIR\linkey-runtime.tmp.zip"
  SetOutPath "$INSTDIR"
  ; 这个 zip 已经 DEFLATE 过，再压一遍是纯浪费时间（1GB 大约多 10 分钟）。
  SetCompress off
  File "/oname=linkey-runtime.tmp.zip" "{{RUNTIME_ZIP}}"
  SetCompress auto
  DetailPrint "正在解压运行时（需要几分钟，请勿关闭窗口）…"
  SetOutPath "$INSTDIR\runtime"
  nsExec::ExecToLog '"$TarPath" -xf "$INSTDIR\linkey-runtime.tmp.zip" -C "$INSTDIR\runtime"'
  Pop $0
  Delete "$INSTDIR\linkey-runtime.tmp.zip"
  StrCmp $0 0 skip_base base_fail
!else
  ; 无同目录 runtime zip 时直接跳过基础层解压：onInit 已保证本机装过
  ; （更新场景），全新安装无 runtime 的情况已在 onInit 拦截。
  StrCpy $R2 "$EXEDIR\${RUNTIME_ZIP}"
  IfFileExists "$R2" base_extract skip_base

base_extract:
  DetailPrint "正在解压运行时（需要几分钟）…"
  nsExec::ExecToLog '"$TarPath" -xf "$R2" -C "$INSTDIR\runtime"'
  Pop $0
  StrCmp $0 0 skip_base base_fail
!endif

base_fail:
  MessageBox MB_ICONSTOP "运行时解压失败（tar.exe 退出码 $0）。$\n磁盘空间不足或安装包损坏都可能导致。清理后重试。"
  Abort
skip_base:
  IfFileExists "$INSTDIR\runtime\python\python.exe" 0 missing_runtime
  IfFileExists "$INSTDIR\runtime\ffmpeg\ffmpeg.exe" 0 missing_runtime
  IfFileExists "$INSTDIR\runtime\ffmpeg\ffprobe.exe" 0 missing_runtime
  IfFileExists "$INSTDIR\runtime\framehost\LinKeyFrameHost.exe" 0 missing_runtime
  IfFileExists "$INSTDIR\runtime\remotion\node_modules\esbuild\package.json" 0 missing_runtime
  IfFileExists "$INSTDIR\runtime\node\node.exe" runtime_ready missing_runtime
missing_runtime:
  MessageBox MB_ICONSTOP "运行环境不完整。请使用完整安装包 LinKey-Setup.exe 重新安装。" /SD IDOK
  Abort
runtime_ready:
  ; ── 1b. 业务层（内置于安装包，每次安装都整体刷新）──
  ; 暂存、替换并在失败时恢复上一版。
  DetailPrint "正在更新业务层（前端与内核）…"
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "/oname=${APP_ZIP}" "{{APP_ZIP}}"
  IfFileExists "$INSTDIR\runtime\.lk-prev" interrupted
  IfFileExists "$INSTDIR\runtime\.lk-new" interrupted
  ClearErrors
  CreateDirectory "$INSTDIR\runtime\.lk-new"
  IfErrors interrupted
  nsExec::ExecToLog '"$TarPath" -xf "$PLUGINSDIR\${APP_ZIP}" -C "$INSTDIR\runtime\.lk-new"'
  Pop $0
  SetOutPath "$INSTDIR"
  StrCmp $0 0 0 app_fail
  IfFileExists "$INSTDIR\runtime\.lk-new\web\server.js" 0 app_fail
  IfFileExists "$INSTDIR\runtime\.lk-new\python\Lib\site-packages\deeptutor\__init__.py" 0 app_fail
  IfFileExists "$INSTDIR\runtime\.lk-new\base.json" 0 app_fail
  ; Stage all application files before switching any live component.
  ClearErrors
  SetOutPath "$INSTDIR\runtime\.lk-new"
  File "/oname=${EXE}" "{{SHELL_EXE}}"
  File "/oname=WebView2Loader.dll" "{{SHELL_DIR}}\WebView2Loader.dll"
  File "/oname=README.txt" "{{README}}"
  SetOutPath "$INSTDIR\runtime\.lk-new\knowledge"
  File /r "{{KNOWLEDGE_DIR}}\*.*"
  SetOutPath "$INSTDIR\runtime\.lk-new\licenses"
  File /r "{{SHELL_DIR}}\licenses\*.*"
  SetOutPath "$INSTDIR"
  IfErrors app_fail
  IfFileExists "$INSTDIR\runtime\.lk-new\knowledge\index.json" 0 app_fail
  IfFileExists "$INSTDIR\runtime\.lk-new\${EXE}" 0 app_fail
  ClearErrors
  CreateDirectory "$INSTDIR\runtime\.lk-prev"
  IfErrors app_fail
  ; RC92 swap begin
  IfFileExists "$INSTDIR\runtime\web" 0 saved0
  ClearErrors
  Rename "$INSTDIR\runtime\web" "$INSTDIR\runtime\.lk-prev\0"
  IfErrors rollback
saved0:
  IfFileExists "$INSTDIR\runtime\python\Lib\site-packages\deeptutor" 0 saved1
  ClearErrors
  Rename "$INSTDIR\runtime\python\Lib\site-packages\deeptutor" "$INSTDIR\runtime\.lk-prev\1"
  IfErrors rollback
saved1:
  IfFileExists "$INSTDIR\runtime\base.json" 0 saved2
  ClearErrors
  Rename "$INSTDIR\runtime\base.json" "$INSTDIR\runtime\.lk-prev\2"
  IfErrors rollback
saved2:
  IfFileExists "$INSTDIR\${EXE}" 0 saved3
  ClearErrors
  Rename "$INSTDIR\${EXE}" "$INSTDIR\runtime\.lk-prev\3"
  IfErrors rollback
saved3:
  IfFileExists "$INSTDIR\WebView2Loader.dll" 0 saved4
  ClearErrors
  Rename "$INSTDIR\WebView2Loader.dll" "$INSTDIR\runtime\.lk-prev\4"
  IfErrors rollback
saved4:
  IfFileExists "$INSTDIR\README.txt" 0 saved5
  ClearErrors
  Rename "$INSTDIR\README.txt" "$INSTDIR\runtime\.lk-prev\5"
  IfErrors rollback
saved5:
  IfFileExists "$INSTDIR\knowledge" 0 saved6
  ClearErrors
  Rename "$INSTDIR\knowledge" "$INSTDIR\runtime\.lk-prev\6"
  IfErrors rollback
saved6:
  IfFileExists "$INSTDIR\licenses" 0 saved7
  ClearErrors
  Rename "$INSTDIR\licenses" "$INSTDIR\runtime\.lk-prev\7"
  IfErrors rollback
saved7:
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\web" "$INSTDIR\runtime\web"
  IfErrors undo0
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\python\Lib\site-packages\deeptutor" "$INSTDIR\runtime\python\Lib\site-packages\deeptutor"
  IfErrors undo1
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\base.json" "$INSTDIR\runtime\base.json"
  IfErrors undo2
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\${EXE}" "$INSTDIR\${EXE}"
  IfErrors undo3
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\WebView2Loader.dll" "$INSTDIR\WebView2Loader.dll"
  IfErrors undo4
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\README.txt" "$INSTDIR\README.txt"
  IfErrors undo5
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\knowledge" "$INSTDIR\knowledge"
  IfErrors undo6
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-new\licenses" "$INSTDIR\licenses"
  IfErrors undo7
  RMDir /r "$INSTDIR\runtime\.lk-prev"
  RMDir /r "$INSTDIR\runtime\.lk-new"
  Goto app_ok
undo7:
  ClearErrors
  Rename "$INSTDIR\knowledge" "$INSTDIR\runtime\.lk-new\knowledge"
  IfErrors interrupted
undo6:
  ClearErrors
  Rename "$INSTDIR\README.txt" "$INSTDIR\runtime\.lk-new\README.txt"
  IfErrors interrupted
undo5:
  ClearErrors
  Rename "$INSTDIR\WebView2Loader.dll" "$INSTDIR\runtime\.lk-new\WebView2Loader.dll"
  IfErrors interrupted
undo4:
  ClearErrors
  Rename "$INSTDIR\${EXE}" "$INSTDIR\runtime\.lk-new\${EXE}"
  IfErrors interrupted
undo3:
  ClearErrors
  Rename "$INSTDIR\runtime\base.json" "$INSTDIR\runtime\.lk-new\base.json"
  IfErrors interrupted
undo2:
  ClearErrors
  Rename "$INSTDIR\runtime\python\Lib\site-packages\deeptutor" "$INSTDIR\runtime\.lk-new\python\Lib\site-packages\deeptutor"
  IfErrors interrupted
undo1:
  ClearErrors
  Rename "$INSTDIR\runtime\web" "$INSTDIR\runtime\.lk-new\web"
  IfErrors interrupted
undo0:
rollback:
  IfFileExists "$INSTDIR\runtime\.lk-prev\0" 0 restored0
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\0" "$INSTDIR\runtime\web"
  IfErrors interrupted
restored0:
  IfFileExists "$INSTDIR\runtime\.lk-prev\1" 0 restored1
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\1" "$INSTDIR\runtime\python\Lib\site-packages\deeptutor"
  IfErrors interrupted
restored1:
  IfFileExists "$INSTDIR\runtime\.lk-prev\2" 0 restored2
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\2" "$INSTDIR\runtime\base.json"
  IfErrors interrupted
restored2:
  IfFileExists "$INSTDIR\runtime\.lk-prev\3" 0 restored3
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\3" "$INSTDIR\${EXE}"
  IfErrors interrupted
restored3:
  IfFileExists "$INSTDIR\runtime\.lk-prev\4" 0 restored4
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\4" "$INSTDIR\WebView2Loader.dll"
  IfErrors interrupted
restored4:
  IfFileExists "$INSTDIR\runtime\.lk-prev\5" 0 restored5
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\5" "$INSTDIR\README.txt"
  IfErrors interrupted
restored5:
  IfFileExists "$INSTDIR\runtime\.lk-prev\6" 0 restored6
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\6" "$INSTDIR\knowledge"
  IfErrors interrupted
restored6:
  IfFileExists "$INSTDIR\runtime\.lk-prev\7" 0 restored7
  ClearErrors
  Rename "$INSTDIR\runtime\.lk-prev\7" "$INSTDIR\licenses"
  IfErrors interrupted
restored7:
  RMDir "$INSTDIR\runtime\.lk-prev"
  Goto app_fail
interrupted:
  MessageBox MB_ICONSTOP "更新未完成，请保留安装目录中的 .lk-prev 与 .lk-new，关闭程序后联系维护人员检查。" /SD IDOK
  Abort
app_fail:
  RMDir /r "$INSTDIR\runtime\.lk-new"
  MessageBox MB_ICONSTOP "未能完成文件替换。请退出 LinKey、确认磁盘空间后重试。" /SD IDOK
  Abort
app_ok:

  ; ── 4. 快捷方式 + 卸载登记 ──
  CreateDirectory "$SMPROGRAMS\${APPNAME}"
  CreateShortCut "$SMPROGRAMS\${APPNAME}\${APPNAME}.lnk" "$INSTDIR\${EXE}"
  CreateShortCut "$DESKTOP\${APPNAME}.lnk" "$INSTDIR\${EXE}"
  WriteUninstaller "$INSTDIR\Uninstall LinKey.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayName" "${APPNAME} ${VERSION}"
  WriteRegStr HKLM "${UNINST_KEY}" "UninstallString" "$INSTDIR\Uninstall LinKey.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\${EXE}"
  WriteRegStr HKLM "${UNINST_KEY}" "Publisher" "${COMPANY}"
  WriteRegDWORD HKLM "${UNINST_KEY}" "EstimatedSize" 3000000
  ; Post-commit only. Never remove the shared compiler or roll back a working app.
  nsExec::ExecToLog '"$PLUGINSDIR\LinKeyLegacyMedia.exe" "$INSTDIR"'
  Pop $0
  StrCmp $0 "0" legacy_done
  DetailPrint "旧版媒体组件清理未完成。已跳过异常或占用的文件，下次安装可重试。"
legacy_done:
SectionEnd

Section "Uninstall"
  ; 卸载同样要先结束进程，否则 RMDir /r 会因为文件被占用而删不干净，
  ; 留下一堆残骸和一个「装不上也卸不掉」的状态。
  nsExec::ExecToLog '"$SYSDIR\taskkill.exe" /F /T /IM ${EXE}'
  Sleep 600
  ; 删安装目录（含 runtime）——用户数据在 %APPDATA%\app.linkey.desktop，保留
  ; 仅卸载应用管理的目录和文件，保留安装目录中其他文件。
  RMDir /r "$INSTDIR\runtime"
  RMDir /r "$INSTDIR\knowledge"
  RMDir /r "$INSTDIR\licenses"
  Delete "$INSTDIR\${EXE}"
  Delete "$INSTDIR\WebView2Loader.dll"
  Delete "$INSTDIR\README.txt"
  Delete "$INSTDIR\Uninstall LinKey.exe"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\${APPNAME}\${APPNAME}.lnk"
  Delete "$DESKTOP\${APPNAME}.lnk"
  RMDir "$SMPROGRAMS\${APPNAME}"
  DeleteRegKey HKLM "${UNINST_KEY}"
SectionEnd
