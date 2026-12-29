# 7×24 课件工厂守护脚本（Windows PowerShell）
#
# 作用：常驻运行生成队列；进程崩溃/退出后 60 秒自动拉起。
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\run_lesson_factory.ps1
#
# 开机自启（管理员或当前用户）：
#   schtasks /Create /TN "LinKey Lesson Factory" /SC ONSTART /RU %USERNAME% `
#     /TR "powershell -ExecutionPolicy Bypass -File D:\linktutor\scripts\run_lesson_factory.ps1"

$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

while ($true) {
    Write-Host "[factory] start $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
    python scripts/generate_lesson_queue.py --daemon --limit 3 --interval 5 --idle-sleep 300
    $code = $LASTEXITCODE
    Write-Host "[factory] exited code=$code; restart in 60s"
    Start-Sleep -Seconds 60
}
