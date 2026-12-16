# Builds dist\RULiveVoice-Setup.exe and dist\RULiveVoice-Installer-Files.zip
# from this repository (Windows, .NET Framework 4.8 csc.exe).
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = Split-Path -Parent $root
$stage = Join-Path $root 'build\stage'
$outDir = Join-Path $repo 'dist'
if (-not (Test-Path -LiteralPath $outDir)) { New-Item -ItemType Directory -Path $outDir -Force | Out-Null }

if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
New-Item -ItemType Directory -Path (Join-Path $stage 'payload') -Force | Out-Null
$payload = Join-Path $stage 'payload'

Copy-Item -LiteralPath (Join-Path $repo 'extension') -Destination (Join-Path $payload 'extension') -Recurse
Copy-Item -LiteralPath (Join-Path $repo 'backend') -Destination (Join-Path $payload 'backend') -Recurse
Get-ChildItem -LiteralPath (Join-Path $payload 'backend') -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
Get-ChildItem -LiteralPath (Join-Path $payload 'backend') -Recurse -File -Filter '*.pyc' | Remove-Item -Force
$cfg = '{}'
[IO.File]::WriteAllText((Join-Path $payload 'backend\config.json'), ($cfg + "`r`n"), (New-Object System.Text.UTF8Encoding($false)))

Copy-Item -LiteralPath (Join-Path $root 'install.cmd') -Destination (Join-Path $stage 'install.cmd') -Force
Copy-Item -LiteralPath (Join-Path $root 'enable_extension.html') -Destination (Join-Path $stage 'enable_extension.html') -Force
$ps1 = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $root 'install.ps1')
[IO.File]::WriteAllText((Join-Path $stage 'install.ps1'), $ps1, (New-Object System.Text.UTF8Encoding($true)))

$bundle = Join-Path $outDir 'RULiveVoice-Installer-Files.zip'
if (Test-Path -LiteralPath $bundle) { Remove-Item -LiteralPath $bundle -Force }
Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $bundle -CompressionLevel Optimal

$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$source = Join-Path $root 'SetupBootstrapper.cs'
$exe = Join-Path $outDir 'RULiveVoice-Setup.exe'
if (Test-Path -LiteralPath $exe) { Remove-Item -LiteralPath $exe -Force }
& $csc /nologo /target:exe /optimize+ ("/out:" + $exe) ("/resource:" + $bundle + ",payload.zip") /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll $source
if ($LASTEXITCODE -ne 0) { throw 'C# bootstrapper compilation failed' }
Write-Output ('Built: ' + $exe)
Write-Output ('Size: ' + (Get-Item -LiteralPath $exe).Length)
