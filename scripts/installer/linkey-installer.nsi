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
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Global\LinKeyInstaller106") p .r0 ?e'
  Pop $1
  StrCmp $0 0 busy
  StrCmp $1 183 busy ready
busy:
  SetErrorLevel 26
  Abort
ready:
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
  File "{{OUT_DIR}}\LinKeyTxn.exe"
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

  ${If} $0 != ""
    IfFileExists "$0\.lk-txn\LinKey-install-v1" 0 +2
      StrCpy $INSTDIR "$0"
  ${EndIf}
!ifndef EMBED_RUNTIME
  IfFileExists "$INSTDIR\.lk-txn\LinKey-install-v1" runtime_ok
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
  IfFileExists "$INSTDIR\.lk-txn" 0 recovered
  Call CloseRunningApp
  nsExec::ExecToLog '"$PLUGINSDIR\LinKeyTxn.exe" recover "$INSTDIR"'
  Pop $0
  StrCmp $0 0 0 interrupted
recovered:
!ifndef EMBED_RUNTIME
  IfFileExists "$INSTDIR\${EXE}" 0 interrupted
  IfFileExists "$INSTDIR\Uninstall LinKey.exe" 0 interrupted
!endif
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
  ${GetRoot} "$TEMP" $R5
  ${DriveSpace} "$R5\" "/D=F /S=M" $R6
  StrCpy $R7 400
!ifdef EMBED_RUNTIME
  nsExec::ExecToStack '"$PLUGINSDIR\LinKeyWebViewCheck.exe"'
  Pop $0
  Pop $1
  StrCmp $0 "0" +2
    StrCpy $R7 3900
!endif
  ${If} $R6 != ""
  ${AndIf} $R6 < $R7
    MessageBox MB_ICONSTOP "临时目录可用空间不足，请至少预留 $R7 MB。" /SD IDOK
    SetErrorLevel 27
    Abort
  ${EndIf}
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
  SetOutPath "$PLUGINSDIR"
  nsExec::ExecToLog '"$PLUGINSDIR\LinKeyTxn.exe" begin "$INSTDIR"'
  Pop $0
  StrCmp $0 0 0 interrupted
  StrCpy $R4 "app"
  SetOutPath "$INSTDIR\.lk-txn\new"
  ClearErrors
!ifdef EMBED_RUNTIME
  DetailPrint "正在暂存内置运行环境…"
  SetCompress off
  File "/oname=linkey-runtime.tmp.zip" "{{RUNTIME_ZIP}}"
  SetCompress auto
!else
  IfFileExists "$EXEDIR\${RUNTIME_ZIP}" 0 stage_app
  CopyFiles /SILENT /FILESONLY "$EXEDIR\${RUNTIME_ZIP}" "$INSTDIR\.lk-txn\new"
  IfErrors stage_fail
  Rename "$INSTDIR\.lk-txn\new\${RUNTIME_ZIP}" "$INSTDIR\.lk-txn\new\linkey-runtime.tmp.zip"
!endif
  IfErrors stage_fail
  StrCpy $R4 "base"
  DetailPrint "正在校验并解压运行环境，原版本将保留至提交成功…"
  nsExec::ExecToLog '"$PLUGINSDIR\LinKeyTxn.exe" verify "$INSTDIR" "{{BASE_SHA}}"'
  Pop $0
  StrCmp $0 0 0 stage_fail
  nsExec::ExecToLog '"$TarPath" -xf "$INSTDIR\.lk-txn\new\linkey-runtime.tmp.zip" -C "$INSTDIR\.lk-txn\new\runtime"'
  Pop $0
  StrCmp $0 0 0 stage_fail
  Delete "$INSTDIR\.lk-txn\new\linkey-runtime.tmp.zip"
!ifndef EMBED_RUNTIME
stage_app:
!endif
  DetailPrint "正在暂存应用、课程和许可文件…"
  SetOutPath "$PLUGINSDIR"
  File "/oname=${APP_ZIP}" "{{APP_ZIP}}"
  nsExec::ExecToLog '"$TarPath" -xf "$PLUGINSDIR\${APP_ZIP}" -C "$INSTDIR\.lk-txn\new\runtime"'
  Pop $0
  StrCmp $0 0 0 stage_fail
  ClearErrors
  SetOutPath "$INSTDIR\.lk-txn\new"
  File "/oname=${EXE}" "{{SHELL_EXE}}"
  File "/oname=WebView2Loader.dll" "{{SHELL_DIR}}\WebView2Loader.dll"
  File "/oname=README.txt" "{{README}}"
  WriteUninstaller "$INSTDIR\.lk-txn\new\Uninstall LinKey.exe"
  SetOutPath "$INSTDIR\.lk-txn\new\knowledge"
  File /r "{{KNOWLEDGE_DIR}}\*.*"
  SetOutPath "$INSTDIR\.lk-txn\new\licenses"
  File /r "{{SHELL_DIR}}\licenses\*.*"
  IfErrors stage_fail
  SetOutPath "$PLUGINSDIR"
  nsExec::ExecToLog '"$PLUGINSDIR\LinKeyTxn.exe" $R4 "$INSTDIR" "{{LAYER}}"'
  Pop $0
  StrCmp $0 0 app_ok
stage_fail:
  SetOutPath "$PLUGINSDIR"
  nsExec::ExecToLog '"$PLUGINSDIR\LinKeyTxn.exe" recover "$INSTDIR"'
  Pop $0
  StrCmp $0 0 0 interrupted
  MessageBox MB_ICONSTOP "安装失败，未切换至新版本。请检查文件占用、运行包版本和磁盘空间后重试。" /SD IDOK
  SetErrorLevel 24
  Abort
interrupted:
  MessageBox MB_ICONSTOP "安装中断，请关闭应用后重新运行安装器。请勿手动删除安装目录中的事务文件。" /SD IDOK
  SetErrorLevel 25
  Abort
app_ok:

  ; ── 4. 快捷方式 + 卸载登记 ──
  CreateDirectory "$SMPROGRAMS\${APPNAME}"
  CreateShortCut "$SMPROGRAMS\${APPNAME}\${APPNAME}.lnk" "$INSTDIR\${EXE}"
  CreateShortCut "$DESKTOP\${APPNAME}.lnk" "$INSTDIR\${EXE}"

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
  ; 0.3.105 writes UTF-8 restart paths into a private elevated cmd batch.
  ; Only its silent auto-update copy needs the console page synchronized.
  ; Do not launch the app here or change any persistent system settings.
  IfSilent 0 restart_done
  StrCmp $EXEFILE "LinKey_{{VERSION}}_x64-setup.exe" 0 restart_done
  IfFileExists "$EXEDIR\linkey-install.bat" 0 restart_done
  System::Call 'kernel32::AttachConsole(i -1) i .r0'
  StrCmp $0 0 restart_done
  System::Call 'kernel32::SetConsoleCP(i 65001)'
  System::Call 'kernel32::SetConsoleOutputCP(i 65001)'
  System::Call 'kernel32::FreeConsole()'
  restart_done:
SectionEnd

Section "Uninstall"
  ; 卸载同样要先结束进程，否则 RMDir /r 会因为文件被占用而删不干净，
  ; 留下一堆残骸和一个「装不上也卸不掉」的状态。
  nsExec::ExecToLog '"$SYSDIR\taskkill.exe" /F /T /IM ${EXE}'
  Sleep 600
  ; 删安装目录（含 runtime）——用户数据在 %APPDATA%\app.linkey.desktop，保留
  ; 仅卸载应用管理的目录和文件，保留安装目录中其他文件。
  ; A just-finished export or scanner may still hold FFmpeg. Try this file
  ; before removing anything else, without killing unrelated media processes.
  SetOutPath "$TEMP"
  StrCpy $R0 20
un_media_retry:
  IfFileExists "$INSTDIR\runtime\ffmpeg\ffmpeg.exe" 0 un_media_ready
  Delete "$INSTDIR\runtime\ffmpeg\ffmpeg.exe"
  IfFileExists "$INSTDIR\runtime\ffmpeg\ffmpeg.exe" 0 un_media_ready
  IntOp $R0 $R0 - 1
  StrCmp $R0 0 un_busy
  Sleep 500
  Goto un_media_retry
un_media_ready:
  StrCpy $R0 12
un_files_retry:
  RMDir /r "$INSTDIR\runtime"
  RMDir /r "$INSTDIR\knowledge"
  RMDir /r "$INSTDIR\licenses"
  Delete "$INSTDIR\${EXE}"
  Delete "$INSTDIR\WebView2Loader.dll"
  Delete "$INSTDIR\README.txt"
  IfFileExists "$INSTDIR\runtime" un_files_pending
  IfFileExists "$INSTDIR\knowledge" un_files_pending
  IfFileExists "$INSTDIR\licenses" un_files_pending
  IfFileExists "$INSTDIR\${EXE}" un_files_pending
  IfFileExists "$INSTDIR\WebView2Loader.dll" un_files_pending
  IfFileExists "$INSTDIR\README.txt" un_files_pending
  Goto un_files_done
un_files_pending:
  IntOp $R0 $R0 - 1
  StrCmp $R0 0 un_busy
  Sleep 500
  Goto un_files_retry
un_busy:
  MessageBox MB_ICONSTOP "部分程序文件仍在使用或无法删除。请等待导出结束，关闭应用后重新运行卸载程序。已保留卸载入口。" /SD IDOK
  SetErrorLevel 32
  Abort
un_files_done:
  ClearErrors
  Delete "$INSTDIR\Uninstall LinKey.exe"
  IfFileExists "$INSTDIR\Uninstall LinKey.exe" un_busy
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\${APPNAME}\${APPNAME}.lnk"
  Delete "$DESKTOP\${APPNAME}.lnk"
  RMDir "$SMPROGRAMS\${APPNAME}"
  DeleteRegKey HKLM "${UNINST_KEY}"
SectionEnd
