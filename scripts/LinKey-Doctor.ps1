<# Read-only Windows diagnostics, for use even if the desktop interface cannot start. #>
[CmdletBinding()]
param([string]$InstallDirectory)
$ErrorActionPreference='Stop'
if(-not $InstallDirectory) {
    $record = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\app.linkey.desktop' -ErrorAction SilentlyContinue
    $InstallDirectory = $record.InstallLocation
    if(-not $InstallDirectory){ $InstallDirectory=Join-Path $env:ProgramFiles 'LinKey' }
}
if(-not [IO.Path]::IsPathRooted($InstallDirectory) -or $InstallDirectory.StartsWith('\\')){throw '请指定本机安装目录的完整路径。'}
$issues=0
foreach($file in @('LinKey.exe','WebView2Loader.dll','runtime\python\python.exe','runtime\node\node.exe','runtime\web\server.js','knowledge\index.json','runtime\framehost\LinKeyFrameHost.exe','runtime\ffmpeg\ffmpeg.exe','runtime\ffmpeg\ffprobe.exe','runtime\remotion\node_modules\esbuild\package.json')){
    $p=Join-Path $InstallDirectory $file
    if((Test-Path -LiteralPath $p -PathType Leaf) -and (Get-Item -LiteralPath $p).Length -gt 0){
        Write-Output "通过  $file"
    }else{
        Write-Output "缺失或为空  $file"
        $issues++
    }
}
foreach($dir in @('.lk-txn','runtime\.lk-prev','runtime\.lk-new')){
    if(Test-Path -LiteralPath (Join-Path $InstallDirectory $dir)){
        Write-Output "发现更新中间目录 $dir。若更新已停止，请保留目录并联系维护人员。"
        $issues++
    }
}
try {
    $layer=(Get-Content -LiteralPath (Join-Path $InstallDirectory 'runtime\base.json') -Raw | ConvertFrom-Json).layer
    if($layer -notmatch '^(?:[a-f0-9]{12}|[a-f0-9]{64})$'){throw 'Invalid layer'}
    Write-Output "基础层  $layer"
}catch{Write-Output '基础层清单缺失或格式异常。'; $issues++}
$keys=@(
 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
 'HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
)
$webview=$keys | ForEach-Object {(Get-ItemProperty -LiteralPath $_ -ErrorAction SilentlyContinue).pv} | Where-Object {$_ -match '^[1-9]\d*(\.\d+){3}$'} | Select-Object -First 1
if($webview){Write-Output "WebView2 注册版本  $webview。此项仅检查注册信息。"}
else{Write-Output '未发现 WebView2 注册版本，请检查运行环境。固定版本运行时可能不注册。'}
$drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($InstallDirectory))
if($drive.IsReady -and $drive.AvailableFreeSpace -lt 3900MB){Write-Output '安装盘剩余空间低于完整安装器的 3900 MiB 检查值。'}
function Get-LegacyStatus([string]$name) {
    $path = [IO.Path]::GetFullPath($InstallDirectory)
    try {
        foreach($part in (".\runtime\remotion\node_modules\$name\package.json" -split '\\')){
            $path = Join-Path $path $part
            if(-not (Test-Path -LiteralPath $path)){
                if($part -eq 'package.json'){return '缺少包清单'}
                return
            }
            $item=Get-Item -Force -LiteralPath $path
            if($item.Attributes -band [IO.FileAttributes]::ReparsePoint){return '链接，已跳过'}
        }
        if($item.PSIsContainer -or $item.Length -gt 1MB){return '包清单异常'}
        if($item.IsReadOnly){return '包清单只读'}
        $stream=[IO.File]::Open($path,'Open','Read','Read')
        try {
            $reader=[IO.StreamReader]::new($stream)
            try {$pkg=$reader.ReadToEnd() | ConvertFrom-Json} finally {$reader.Dispose()}
        } finally {$stream.Dispose()}
        if($pkg.version -ne '4.0.537' -or $pkg.name -ne $name.Replace('\','/')){return '未知版本或包名'}
        return '旧版包清单仍在，可重试'
    } catch {
        $reason=$_.Exception.GetBaseException()
        if($reason -is [UnauthorizedAccessException]){return '读取权限不足'}
        if(($reason.HResult -band 65535) -in 32,33){return '包清单被占用'}
        return '无法读取包清单'
    }
}
foreach($name in 'remotion','@remotion\player'){
    $status=Get-LegacyStatus $name
    if($status){
        Write-Output "发现旧版组件路径 $name。$status。关闭应用后可重试安装。请勿手动删除整个运行时。"
        $issues++
    }
}
foreach($dir in @($env:TEMP,$env:SystemRoot)){
    $volume=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($dir))
    if($volume.IsReady -and $volume.AvailableFreeSpace -lt 3900MB){Write-Output '系统盘或临时目录空间偏低，安装 WebView2 前建议至少预留 5 GB。';break}
}
if($issues){Write-Output "共 $issues 项需处理。先备份资料，再用可信的完整安装包修复。";exit 1}
Write-Output '基础文件检查通过。若无法进入应用，请检查 WebView2、目录权限和本机安全软件。'
exit 0
