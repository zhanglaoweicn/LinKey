# 导出 LinKey 移交包（2026-11-27）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\export_handoff.ps1 -Target E:\LinKey-handoff
#   powershell -ExecutionPolicy Bypass -File scripts\export_handoff.ps1 -Target E:\LinKey-handoff -WithRuntime
#
# 只复制源码与文档；data-home（孩子数据 + API Key）永远不进包。
# 目标目录里出现密钥形状的字符串会报错并停止。

param(
    [Parameter(Mandatory = $true)][string]$Target,
    [switch]$WithRuntime,
    [switch]$WithHistory,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$src = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$targetFull = [System.IO.Path]::GetFullPath($Target)
$srcRoot = $src.TrimEnd('\').ToLower()
$targetRoot = $targetFull.TrimEnd('\').ToLower()
if ($targetRoot -eq $srcRoot -or $targetRoot.StartsWith($srcRoot + '\')) {
    throw "目标目录不能在源码目录里：$targetFull"
}

function Invoke-Robocopy {
    param([string[]]$Arguments)
    $line = 'robocopy ' + ($Arguments -join ' ')
    Write-Host "`n>> $line" -ForegroundColor DarkGray
    if ($DryRun) { return }
    & robocopy @Arguments | Out-Null
    # robocopy: 0-7 成功（有差异也算成功），>=8 才是失败
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy 失败，退出码 $LASTEXITCODE"
    }
    $global:LASTEXITCODE = 0
}

$sourceDest = Join-Path $targetFull "source"
New-Item -ItemType Directory -Force -Path $sourceDest | Out-Null

# ---- 1. 源码包 -------------------------------------------------------------
# 固定排除：体积大、可重建、或含私有数据
$excludeDirs = @(
    (Join-Path $src ".venv"),
    (Join-Path $src "out"),
    (Join-Path $src "data-home"),
    (Join-Path $src "data"),                 # 根目录 data/ 曾装过 auth.json
    (Join-Path $src "vendor\out"),           # 便携版构建，里面带 data/ 与 API Key
    (Join-Path $src "vendor\DeepTutor\data"), # 内核自带的样本数据目录（不走 dev 流程）
    (Join-Path $src "src-tauri\target"),
    (Join-Path $src "src-tauri\runtime"),
    (Join-Path $src ".build-cache"),
    (Join-Path $src ".zcode"),
    (Join-Path $src ".workbuddy"),
    (Join-Path $src "rustrustup"),
    (Join-Path $src "device-drawing")        # 测试用的试卷照片（学生作答）
)
if (-not $WithHistory) {
    $excludeDirs += (Join-Path $src ".git")
    $excludeDirs += (Join-Path $src "vendor\DeepTutor\.git")
}

# 按目录名排除（任意层级）
$excludeNames = @(
    "node_modules",
    ".next",
    ".next-deeptutor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".turbo",
    ".cache"
)

$sourceArgs = @(
    $src, $sourceDest, "/MIR", "/NFL", "/NDL", "/NJH", "/NJS", "/NC", "/NS",
    "/XF", ".tmp-*", "*.log", "composer-spacing.png"
)
foreach ($dir in $excludeDirs) { $sourceArgs += @("/XD", $dir) }
foreach ($name in $excludeNames) { $sourceArgs += @("/XD", $name) }
Invoke-Robocopy -Arguments $sourceArgs

# 移交说明放到包根目录，打开就能看到
if (-not $DryRun) {
    $guide = Join-Path $sourceDest "docs\handoff-2026-11-27-transfer.md"
    if (Test-Path $guide) {
        Copy-Item $guide (Join-Path $targetFull "先读我-移交说明.md") -Force
    }
}

# ---- 2. 可运行包（可选）----------------------------------------------------
if ($WithRuntime) {
    $factory = Join-Path $src "out\LinkTutor-0.1.0-factory"
    if (-not (Test-Path $factory)) { throw "找不到可运行包：$factory" }
    if (Test-Path (Join-Path $factory "data")) {
        throw "可运行包里出现 data/（可能含用户数据与密钥），拒绝复制：$factory\data"
    }
    $runtimeDest = Join-Path $targetFull "runtime\LinkTutor-0.1.0-factory"
    New-Item -ItemType Directory -Force -Path $runtimeDest | Out-Null
    Invoke-Robocopy -Arguments @(
        $factory, $runtimeDest, "/MIR", "/NFL", "/NDL", "/NJH", "/NJS", "/NC", "/NS"
    )
}

# ---- 3. 密钥检查 -----------------------------------------------------------
if (-not $DryRun) {
    Write-Host "`n检查拷贝里有没有密钥…" -ForegroundColor Cyan
    $pattern = '(ark-[0-9a-fA-F-]{16,})|(sk-[A-Za-z0-9]{16,})|(AIza[0-9A-Za-z_\-]{20,})'
    $suspects = @()
    $checkRoots = @($sourceDest)
    foreach ($root in $checkRoots) {
        $files = Get-ChildItem -Path $root -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -match '(?i)(model_catalog|auth|secret|credential|\.env)' -or
                $_.Extension -in @('.json', '.yaml', '.yml', '.toml', '.ini')
            }
        foreach ($file in $files) {
            $hit = Select-String -Path $file.FullName -Pattern $pattern -List -ErrorAction SilentlyContinue
            if ($hit) { $suspects += $file.FullName }
        }
    }
    if ($suspects.Count -gt 0) {
        Write-Host "发现可能的密钥，已停止：" -ForegroundColor Red
        $suspects | ForEach-Object { Write-Host "  $_" }
        throw "移交包里有密钥，请先清理再重新导出。"
    }
    Write-Host "未发现密钥。" -ForegroundColor Green
}

# ---- 4. 汇总 ---------------------------------------------------------------
if (-not $DryRun) {
    $size = (Get-ChildItem $targetFull -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object -Property Length -Sum).Sum
    Write-Host ("`n导出完成：{0}（约 {1:N1} GB）" -f $targetFull, ($size / 1GB)) -ForegroundColor Green
    Write-Host "包含：source\ 源码与文档；docs\handoff-settings\ 无密钥的调优配置"
    if ($WithRuntime) { Write-Host "       runtime\LinkTutor-0.1.0-factory\ 可运行包" }
    Write-Host "`n下一步："
    Write-Host "  1) 把盘交给新同事，让他先读「先读我-移交说明.md」"
    Write-Host "  2) 移交后轮换 API Key（data-home 里的旧 key 作废）"
    Write-Host "  3) data-home 仍在本机，未随包导出；如必须移交，单独加密后另行传递"
}
