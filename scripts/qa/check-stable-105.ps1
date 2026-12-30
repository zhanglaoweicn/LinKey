# SPDX-License-Identifier: AGPL-3.0-only
# Only run in a disposable GitHub-hosted Windows CI machine.
$ErrorActionPreference='Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows') {throw 'Hosted Windows runner required'}
$base='https://github.com/zhanglaoweicn/linkey-release/releases'
$root=Join-Path $env:RUNNER_TEMP 'LinKey QA'
if(Test-Path $root){throw 'Use a fresh machine'}
$target=Join-Path $root 'LinKey.exe'
$old=Join-Path $env:RUNNER_TEMP 'baseline.exe'
$manifest=Invoke-RestMethod "$base/latest/download/latest.json" -TimeoutSec 90
if($manifest.version -ne '0.3.105'){throw 'Stable channel changed'}
$platform=$manifest.platforms.'windows-x86_64'
if($platform.url -ne "$base/download/updates/LinKey-Update-0.3.105.exe" -or $platform.layer -ne '1eaa5d65a473'){throw 'Check stable update assets'}
Write-Output "Public stable manifest $($manifest.version) on $env:ImageOS"
curl.exe --fail --silent --show-error --location --retry 2 -o $old "$base/download/v0.3.100/LinKey-Setup.exe"
if($LASTEXITCODE -or (Get-FileHash $old).Hash -ne '82d7e6c6165fd0ba774b8c1d0aaf05af42dc7bfa46e7fc97ea910f71edbb0b46'){throw 'Unexpected baseline'}
$proc=Start-Process $old -ArgumentList "/S /D=$root" -Wait -WindowStyle Hidden -PassThru
if($proc.ExitCode -or (Get-Item $target).VersionInfo.FileVersion -ne '0.3.100'){throw 'Baseline installation failed'}
Write-Output 'Verified and installed the public 0.3.100 installer'
$env:LINKEY_UPDATE_AUTO='1'
$env:LINKEY_MIRRORS=','
$note=Join-Path $root 'student-note.txt'
Set-Content $note 'keep'
$app=Start-Process $target -PassThru -WindowStyle Hidden
$restart=$null
for($i=0;$i -lt 100;$i++){
 Start-Sleep 5
 $restart=Get-Process LinKey -ErrorAction SilentlyContinue | Where-Object {$_.Id -ne $app.Id -and $_.Path -eq $target}
 if($restart -and (Get-Item $target).VersionInfo.FileVersion -eq '0.3.105'){break}
}
if(!$restart -or (Get-Item $target).VersionInfo.FileVersion -ne '0.3.105'){
 foreach($log in 'linkey-update.log','linkey-update-install.log'){
  $p=Join-Path $env:TEMP $log
  if(Test-Path $p){Get-Content $p -Tail 10|ForEach-Object {($_ -split '\?')[0]}}
 }
 throw 'Stable client did not restart into 0.3.105'
}
if((Get-FileHash $target).Hash -ne '00930b9a19168a4f4c42140310862312b69ce3ca0538a4c46636c5789d302c3e'){throw 'Unexpected shell'}
if((Get-Content "$root\runtime\base.json" -Raw|ConvertFrom-Json).layer -ne '1eaa5d65a473' -or (Get-Content $note) -ne 'keep'){throw 'Layer or data mismatch'}
Write-Output 'PASS public 0.3.100 to 0.3.105 automatic restart, shell, base and note'
