# SPDX-License-Identifier: AGPL-3.0-only
# Only run in a disposable GitHub-hosted Windows CI machine.
$ErrorActionPreference='Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows') {throw 'Hosted Windows runner required'}

# Exchange a read-only token for a short-lived URL. Never pass the token to the app.
$handler=[System.Net.Http.HttpClientHandler]::new()
$handler.AllowAutoRedirect=$false
$http=[System.Net.Http.HttpClient]::new($handler)
try {
 $http.DefaultRequestHeaders.UserAgent.ParseAdd('LinKey-QA/1.0')
 $http.DefaultRequestHeaders.Authorization=[System.Net.Http.Headers.AuthenticationHeaderValue]::new('Bearer',$env:QA_TOKEN)
 $http.DefaultRequestHeaders.Accept.ParseAdd('application/octet-stream')
 $response=$http.GetAsync('https://api.github.com/repos/zhanglaoweicn/LinKey/releases/assets/970048307',[System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
 if([int]$response.StatusCode -ne 302){throw "Staging URL unavailable: $([int]$response.StatusCode)"}
 $cdn=$response.Headers.Location
 if($cdn.Scheme -ne 'https' -or $cdn.Host -ne 'release-assets.githubusercontent.com'){throw 'Unexpected CDN'}
 Write-Output "::add-mask::$($cdn.AbsoluteUri)"
}finally{$env:QA_TOKEN=$null;$http.Dispose()}
$base='https://github.com/zhanglaoweicn/linkey-release/releases'
$root=Join-Path $env:RUNNER_TEMP 'LinKey 验收'
if(Test-Path $root){throw 'Use a fresh machine'}
$target=Join-Path $root 'LinKey.exe'
$old=Join-Path $env:RUNNER_TEMP 'baseline.exe'
$manifest=Invoke-RestMethod "$base/latest/download/latest.json" -TimeoutSec 90
if($manifest.version -ne '0.3.105'){throw 'Stable channel changed'}
$platform=$manifest.platforms.'windows-x86_64'
if($platform.url -ne "$base/download/updates/LinKey-Update-0.3.105.exe" -or $platform.layer -ne '1eaa5d65a473'){throw 'Check stable update assets'}
Write-Output "Public stable manifest $($manifest.version) on $env:ImageOS"
curl.exe --fail --silent --show-error --location --retry 2 -o $old "$base/download/v0.3.105/LinKey-Setup.exe"
if($LASTEXITCODE -or (Get-FileHash $old).Hash -ne 'bd08c1966eba5557aaf88b49b93dabb790573e1d061d9c0bb0512c2e695a0a2f'){throw 'Unexpected baseline'}
$proc=Start-Process $old -ArgumentList "/S /D=$root" -Wait -WindowStyle Hidden -PassThru
if($proc.ExitCode -or (Get-Item $target).VersionInfo.FileVersion -ne '0.3.105'){throw 'Baseline installation failed'}
Write-Output 'Verified and installed the public 0.3.105 installer'

$platform.url=$cdn.AbsoluteUri
$platform.signature='dW50cnVzdGVkIGNvbW1lbnQ6IHNpZ25hdHVyZSBmcm9tIHRhdXJpIHNlY3JldCBrZXkKUlVSdTdkU3FiV1NuZFIxNHZGdUgzbkMrYzI5RjB0NVRJUVhJUEc5OXp3UldYOUFpdWZVemZtYjlsSDFMeHU1T3NoMGY2YVpzdVNkWStoYUFXdkV5TFJGb2ozUEc4VW1jVmcwPQp0cnVzdGVkIGNvbW1lbnQ6IHRpbWVzdGFtcDoxNzk4NjE0MDA1CWZpbGU6TGluS2V5LVVwZGF0ZS5leGUKUERldHRUU2h2dExPMVlDYXh5a0IzOGpiR25nbEFRVGNsUU5HakUxZTFxOG41SEN3OGNBRjliVEpRcTBhdGh5VmFRdGJHeWhMREpCTjhHSkJOUE5mQXc9PQo='
$manifest.version='0.3.106'
$manifest.notes='RC5 staging acceptance'
$listener=[System.Net.HttpListener]::new()
$env:LINKEY_UPDATE_URL='http://127.0.0.1:38791/latest.json'
$listener.Prefixes.Add('http://127.0.0.1:38791/')
$listener.Start()
$env:LINKEY_UPDATE_AUTO='1'
$env:LINKEY_MIRRORS=','
$note=Join-Path $root 'student-note.txt'
Set-Content $note 'keep'
$bytes=[Text.Encoding]::UTF8.GetBytes(($manifest|ConvertTo-Json -Depth 10 -Compress))
$app=Start-Process $target -PassThru -WindowStyle Hidden
$restart=$null
try{
 $pending=$listener.GetContextAsync()
 for($i=0;$i -lt 420;$i++){
  if($pending.Wait(1000)){
   $ctx=$pending.Result
   $ctx.Response.ContentType='application/json'
   $ctx.Response.ContentLength64=$bytes.Length
   $ctx.Response.OutputStream.Write($bytes,0,$bytes.Length)
   $ctx.Response.Close()
   $pending=$listener.GetContextAsync()
  }
  $restart=Get-Process LinKey -ErrorAction SilentlyContinue|Where-Object {$_.Id -ne $app.Id -and $_.Path -eq $target}
  if($restart -and (Get-Item $target).VersionInfo.FileVersion -eq '0.3.106'){break}
 }
}finally{$listener.Close()}
if(!$restart -or (Get-Item $target).VersionInfo.FileVersion -ne '0.3.106'){throw 'No automatic restart into RC5'}
if((Get-FileHash $target).Hash -ne '3553001b493bde8dac11e5864db22af7f5b0ac585cf66e747664ba3fd09fb529'){throw 'Wrong RC5 shell'}
if((Get-Content "$root\runtime\web\.next-closure105b\BUILD_ID" -Raw).Trim() -ne 'P-iwBBS3KvBMMKbeF9tfb'){throw 'Unexpected frontend'}
if((Get-Content $note) -ne 'keep' -or (Test-Path "$root\.lk-txn")){throw 'Data or journal mismatch'}
Write-Output 'PASS GitHub CDN update 0.3.105 to RC5, Chinese path, automatic restart and data retention'
