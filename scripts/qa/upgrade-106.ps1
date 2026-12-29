# SPDX-License-Identifier: AGPL-3.0-only
# Run only inside a fresh, disconnected Windows Sandbox. See docs/iteration-106.md.
param([Parameter(Mandatory)][ValidateSet('same','cross','full')] [string]$Scenario)
$env:WEBVIEW2_BROWSER_EXECUTABLE_FOLDER='C:\LKWebView'
$env:PYTHONUTF8='1'
$log='C:\LinKeyReports\run.log'
$ErrorActionPreference='Stop'
function Require-Check($condition,$label){
 if(!$condition){throw "FAILED $label"}
 "PASS $label"|Add-Content $log -Encoding UTF8
}
function Run-Checked($exe,$arguments){
 $process=Start-Process -FilePath $exe -ArgumentList $arguments -WindowStyle Hidden -Wait -PassThru
 if($process.ExitCode -ne 0){throw "$exe failed: $($process.ExitCode)"}
}
try{
 if($env:USERNAME -ne 'WDAGUtilityAccount' -or !(Test-Path 'C:\LinKeyGuest\guest-only.txt') -or $PSScriptRoot -ne 'C:\LinKeyGuest'){throw 'Windows Sandbox only'}
 $root='C:\Volume\LinKey 验收'
 $name='LinKey'
 $key='HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\app.linkey.desktop'
 $new='C:\LinKeyGuest\new\LinKey-Setup.exe'
 $old='C:\LinKeyGuest\old\LinKey-Setup.exe'
 $data="$env:APPDATA\app.linkey.desktop"
$target="$root\LinKey"
$desk=Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) "$name.lnk"
$start=Join-Path ([Environment]::GetFolderPath('Programs')) "$name\$name.lnk"
$ws=New-Object -ComObject WScript.Shell
foreach($item in @($root,$key,$desk,$start,$data)){if(Test-Path -LiteralPath $item){throw "Pre-existing path: $item"}}
if(Get-Process LinKey -ErrorAction SilentlyContinue){throw 'Existing application'}
# Recheck release inputs before starting any executable, including the negative case.
$inputs = switch($Scenario){
 'same' { 'v105\LinKey-Setup.exe','new\LinKey-Update.exe','bad\LinKey-Update.exe' }
 'cross' { 'old\LinKey-Setup.exe','cross\LinKey-Update.exe','cross\LinKey-runtime.zip' }
 'full' { 'new\LinKey-Setup.exe','old\LinKey-Setup.exe','v105\LinKey-Setup.exe' }
}
$hashes = @{}
@'
bd08c1966eba5557aaf88b49b93dabb790573e1d061d9c0bb0512c2e695a0a2f  v105\LinKey-Setup.exe
1b763e693d5e8c1f65b4cd5ff2cdf6bf0ef2fbd64b12a0fa5b81d583df9e9866  new\LinKey-Update.exe
1b763e693d5e8c1f65b4cd5ff2cdf6bf0ef2fbd64b12a0fa5b81d583df9e9866  bad\LinKey-Update.exe
5e14fc730bda2d8da7e62f27ec27739ab622a5a94a6e69abb4ac4396c801672d  old\LinKey-Setup.exe
1b763e693d5e8c1f65b4cd5ff2cdf6bf0ef2fbd64b12a0fa5b81d583df9e9866  cross\LinKey-Update.exe
5b1d68b955eb52085dcf4197942cdea375802ee70f31cc41087caad5467407c0  cross\LinKey-runtime.zip
7f1c27970e38beef493ae7fa32fb4cae7951a381f10adf57b00bd7593fab453a  new\LinKey-Setup.exe
'@ -split '\r?\n' | ForEach-Object {
 $hash,$file = $_ -split '  ',2
 $hashes[$file]=$hash
}
foreach($file in $inputs){
 Require-Check ((Get-FileHash -LiteralPath (Join-Path $PSScriptRoot $file)).Hash -eq $hashes[$file]) "hash $file"
}
New-Item -ItemType Directory -Path $root | Out-Null
function Check-Registration($version){
 $state=Get-ItemProperty -LiteralPath $key
 Require-Check ($state.InstallLocation -eq $target -and $state.DisplayName.EndsWith($version)) "registration $version"
 Require-Check ($state.UninstallString -eq "$target\Uninstall LinKey.exe" -and (Test-Path -LiteralPath $state.UninstallString)) 'uninstall entry'
 foreach($link in @($desk,$start)){
  Require-Check ((Test-Path $link) -and $ws.CreateShortcut($link).TargetPath -eq "$target\LinKey.exe") "shortcut $link"
 }
 Require-Check ((Get-Item "$target\LinKey.exe").VersionInfo.FileVersion -eq $version) "shell version $version"
}
function Uninstall-Test{
 if((Get-ItemProperty -LiteralPath $key).InstallLocation -ne $target -or (Get-Item $target).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Unexpected target'}
 if(Get-Process LinKey -ErrorAction SilentlyContinue){throw 'App running'}
 Run-Checked "$target\Uninstall LinKey.exe" "/S"
 foreach($path in @($key,$desk,$start,"$target\Uninstall LinKey.exe","$target\LinKey.exe","$target\runtime","$target\knowledge","$target\licenses")){
  Require-Check (!(Test-Path -LiteralPath $path)) "removed $path"
 }
}

$env:DEEPTUTOR_HOME=$data
$py="$target\runtime\python\python.exe"
$update="$PSScriptRoot\new\LinKey-Update.exe"
$legacy="$PSScriptRoot\v105\LinKey-Setup.exe"
$cross="$PSScriptRoot\cross\LinKey-Update.exe"
function Step($phase){ "$([DateTime]::Now.ToString('HH:mm:ss')) $phase"|Add-Content $log -Encoding UTF8 }
function Test-Install {
 Check-Registration '0.3.106'
 Require-Check (!(Test-Path "$target\.lk-txn")) 'no transaction residue'
 Require-Check (((Get-Content "$target\runtime\base.json" -Raw|ConvertFrom-Json).layer) -eq '1eaa5d65a473') 'expected runtime layer'
 Require-Check ((Get-FileHash "$target\LinKey.exe").Hash -eq '9280fb40b4bbf7f3870115cadc78bf84b0549e7b2bbe523f68834b517aadaa3b') 'current shell digest'
 Require-Check ((Get-FileHash "$target\licenses\THIRD-PARTY-NOTICES.md").Hash -eq '68898afccbb01e57629dd26f7b0a49c5b94bceaae240aca6b1dceae735d940f3') 'notices digest'
 Require-Check (!(Test-Path "$target\runtime\remotion\node_modules\remotion") -and !(Test-Path "$target\runtime\remotion\node_modules\@remotion\player")) 'legacy removed'
 Require-Check ((Get-Content "$target\student-note.txt") -eq 'keep') 'unrelated note'
 & $py -B "$PSScriptRoot\seed.py" check
 Require-Check ($LASTEXITCODE -eq 0) 'learning records and database integrity'
}
function Seed-Data {
 Set-Content "$target\student-note.txt" 'keep'
 if(!(Test-Path "$data\data\user\settings\profiles.json")){
  & $py -B "$PSScriptRoot\seed.py"
  Require-Check ($LASTEXITCODE -eq 0) 'student seed'
 }
}
function Smoke-Media {
 $process=Start-Process $py -ArgumentList "-I -B C:\LinKeyGuest\test_offline_media.py `"$target`"" -RedirectStandardOutput 'C:\LinKeyReports\media.log' -RedirectStandardError 'C:\LinKeyReports\media.err' -PassThru -WindowStyle Hidden -Wait
 Require-Check ($process.ExitCode -eq 0 -and (Select-String -Path 'C:\LinKeyReports\media.log' -Pattern 'MEDIA PASSED' -Quiet)) 'offline H264 AAC MP3'
}
function Launch-Desktop {
 $app=Start-Process -FilePath "$target\LinKey.exe" -WindowStyle Hidden -PassThru
 for($i=0;$i -lt 180;$i++){if((Test-Path "$data\startup.log") -and (Select-String -Path "$data\startup.log" -Pattern 'ready' -Quiet)){break};Start-Sleep -Seconds 1}
 Require-Check (!$app.HasExited -and (Test-Path "$data\startup.log") -and (Select-String -Path "$data\startup.log" -Pattern 'ready' -Quiet)) 'desktop ready'
 $null=$app.CloseMainWindow()
 if(!$app.WaitForExit(15000)){Stop-Process -InputObject $app -Force}
 Start-Sleep -Seconds 4
}
function Remove-Test {
 Uninstall-Test
 Require-Check ((Get-Content "$target\student-note.txt") -eq 'keep') 'retained unrelated note'
 Require-Check (Test-Path "$data\data\user\settings\profiles.json") 'retained profile'
 Remove-Item -LiteralPath "$target\student-note.txt"
}

switch($Scenario){
 'same' {
  Step 'install official 105'
  Run-Checked $legacy "/S /D=$target"
  Check-Registration '0.3.105'
  Seed-Data
  $before=(Get-Item "$target\runtime\python\python.exe").CreationTimeUtc
  Step 'corrupt zip'
  $bad=Start-Process "$PSScriptRoot\bad\LinKey-Update.exe" -ArgumentList '/S' -Wait -WindowStyle Hidden -PassThru
  Require-Check ($bad.ExitCode -ne 0) 'bad runtime rejected'
  Check-Registration '0.3.105'
  Require-Check (!(Test-Path "$target\.lk-txn")) 'bad zip cleaned'
  Step 'same layer update'
  Run-Checked $update '/S'
  Test-Install
  Require-Check ((Get-Item "$target\runtime\python\python.exe").CreationTimeUtc -eq $before) 'base not rewritten'
  Smoke-Media
  Step 'retry with legacy packages'
  Copy-Item "$PSScriptRoot\legacy\*" "$target\runtime\remotion\node_modules" -Recurse -Force
  Run-Checked $update '/S'
  Test-Install
  Launch-Desktop
  Remove-Test
 }
 'full' {
  Step 'fresh setup'
  Run-Checked $new "/S /D=$target"
  Seed-Data
  Test-Install
  Smoke-Media
  Launch-Desktop
  Remove-Test
  Step 'install 100'
  Run-Checked $old "/S /D=$target"
  Check-Registration '0.3.100'
  Seed-Data
  Step 'full upgrade 100'
  Run-Checked $new '/S'
  Test-Install
  Remove-Test
  Step 'install 105 for full upgrade'
  Run-Checked $legacy "/S /D=$target"
  Check-Registration '0.3.105'
  Seed-Data
  Copy-Item "$PSScriptRoot\legacy\*" "$target\runtime\remotion\node_modules" -Recurse -Force
  Require-Check (Test-Path "$target\runtime\remotion\node_modules\remotion\package.json") 'seed legacy'
  Step 'full upgrade 105'
  Run-Checked $new '/S'
  Test-Install
  Remove-Test
 }
 'cross' {
  Step 'install 100'
  Run-Checked $old "/S /D=$target"
  Check-Registration '0.3.100'
  Seed-Data
  Step 'interrupt cross-layer extraction'
  $prior=(Get-FileHash "$target\runtime\python\python.exe").Hash
  $beforeLayer=(Get-FileHash "$target\runtime\base.json").Hash
  $proc=Start-Process -FilePath $cross -ArgumentList '/S' -PassThru -WindowStyle Hidden
  $cut=$false
  for($i=0;$i -lt 240;$i++){
   if($proc.HasExited){break}
   if((Test-Path "$target\.lk-txn\new\runtime\python") -and (Test-Path "$target\.lk-txn\new\linkey-runtime.tmp.zip") -and !(Test-Path "$target\.lk-txn\switch-base")){
    if($proc.Path -ne $cross){throw 'unexpected process'}
    Stop-Process -InputObject $proc -Force
    $cut=$true
    break
   }
   Start-Sleep -Seconds 1
  }
  Require-Check $cut 'interrupted real installer during extraction'
  for($i=0;$i -lt 360;$i++){
   if(!(Get-Process tar -ErrorAction SilentlyContinue)){break}
   Start-Sleep -Seconds 1
  }
  Require-Check (!(Get-Process tar -ErrorAction SilentlyContinue)) 'extraction stopped'
  Require-Check ((Get-FileHash "$target\runtime\base.json").Hash -eq $beforeLayer -and (Get-FileHash "$target\runtime\python\python.exe").Hash -eq $prior) 'old layer and python unchanged'
  Check-Registration '0.3.100'
  & $py -B "$PSScriptRoot\seed.py" check
  Require-Check ($LASTEXITCODE -eq 0) 'old kernel and database usable'
  Require-Check (Test-Path "$target\.lk-txn\LinKey-install-v1") 'retry journal exists'
  Step 'recover and retry 100'
  Run-Checked $cross '/S'
  Test-Install
  Smoke-Media
  Launch-Desktop
  Remove-Test
 }
}
Step 'ALL PASSED'
}catch{ $_.Exception.Message|Add-Content $log -Encoding UTF8; $_.ScriptStackTrace|Add-Content $log -Encoding UTF8; 'FAILED'|Add-Content $log; exit 1 }
