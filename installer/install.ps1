# RU Live Voice - Windows installer (Chrome + Yandex Browser)
# Copies the unpacked extension + portable local engine, installs a private
# Python runtime with uv, downloads models, creates shortcuts and opens the
# browser extension pages for the final "Load unpacked" step.

[CmdletBinding()]
param(
    [string]$InstallDir = '',
    [switch]$NoLaunch,
    [switch]$NoOpen,
    [switch]$NoShortcuts,
    [switch]$SkipBackend,
    [string]$UvPath = ''
)

if ($env:RULIVE_NO_LAUNCH -eq '1') { $NoLaunch = $true }
if ($env:RULIVE_NO_OPEN -eq '1') { $NoOpen = $true }
if ($env:RULIVE_NO_SHORTCUTS -eq '1') { $NoShortcuts = $true }
if ($env:RULIVE_SKIP_BACKEND -eq '1') { $SkipBackend = $true }
if ($UvPath -eq '' -and $env:RULIVE_UV_PATH) { $UvPath = $env:RULIVE_UV_PATH }

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PayloadDir = Join-Path $ScriptDir 'payload'
$env:RULIVE_HOME = ''

function Say {
    param([string]$Text, [string]$Color = 'Gray')
    Write-Host $Text -ForegroundColor $Color
}

function Section {
    param([string]$Text)
    Write-Host ''
    Write-Host ('=== ' + $Text + ' ===') -ForegroundColor Cyan
}

function Fail {
    param([string]$Text)
    Write-Host ''
    Write-Host ('ОШИБКА: ' + $Text) -ForegroundColor Red
    if ($env:RULIVE_NONINTERACTIVE -ne '1') { [void](Read-Host 'Нажмите Enter для выхода') }
    exit 1
}

function Invoke-Native {
    param([string]$File, [string[]]$Arguments, [switch]$AllowFailure)
    $quoted = @()
    foreach ($a in $Arguments) {
        if ($a -match '[\s"]') {
            $quoted += ('"' + ($a -replace '"', '\"') + '"')
        } else {
            $quoted += $a
        }
    }
    $proc = Start-Process -FilePath $File -ArgumentList ($quoted -join ' ') -NoNewWindow -PassThru -Wait
    if ($proc.ExitCode -ne 0 -and -not $AllowFailure) {
        Fail ('Команда ' + [System.IO.Path]::GetFileName($File) + ' завершилась с кодом ' + $proc.ExitCode)
    }
    return $proc.ExitCode
}

function Get-RemoteFile {
    param(
        [string]$Url,
        [string]$Target,
        [long]$ExpectedSize,
        [string]$ExpectedSha256 = '',
        [string]$Label = ''
    )
    if (Test-Path -LiteralPath $Target) {
        $len = (Get-Item -LiteralPath $Target).Length
        if ($ExpectedSize -gt 0 -and $len -eq $ExpectedSize) {
            if ($ExpectedSha256 -ne '') {
                $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Target).Hash.ToLowerInvariant()
                if ($hash -ne $ExpectedSha256.ToLowerInvariant()) {
                    Say ('  хеш не совпал, перекачиваю: ' + $Label) 'Yellow'
                    Remove-Item -LiteralPath $Target -Force
                } else {
                    Say ('  уже скачано и проверено: ' + $Label) 'DarkGray'
                    return
                }
            } else {
                Say ('  уже скачано: ' + $Label) 'DarkGray'
                return
            }
        } elseif ($len -gt $ExpectedSize -and $ExpectedSize -gt 0) {
            Remove-Item -LiteralPath $Target -Force
        }
    }
    $parent = Split-Path -Parent $Target
    if (-not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    if (-not (Test-Path -LiteralPath $curl)) { Fail 'Не найден curl.exe (нужна Windows 10/11).' }
    $mb = [math]::Round($ExpectedSize / 1MB, 0)
    Say ('  скачиваю ' + $Label + ' (~' + $mb + ' МБ, можно продолжить при обрыве)…') 'Yellow'
    $curlArgs = @('-L', '--fail', '--retry', '6', '--retry-delay', '3', '--connect-timeout', '30', '--progress-bar', '--output', $Target)
    if ((Test-Path -LiteralPath $Target) -and ((Get-Item -LiteralPath $Target).Length -gt 0)) { $curlArgs += @('--continue-at', '-') }
    $curlArgs += $Url
    [void](Invoke-Native $curl $curlArgs -AllowFailure)
    if (-not (Test-Path -LiteralPath $Target)) { Fail ('Не удалось скачать ' + $Label + '. Запустите установщик ещё раз.') }
    $len = (Get-Item -LiteralPath $Target).Length
    if ($ExpectedSize -gt 0 -and $len -ne $ExpectedSize) {
        Fail ('Скачано ' + $len + ' байт вместо ' + $ExpectedSize + ' для ' + $Label + '. Запустите установщик ещё раз — загрузка продолжится с места обрыва.')
    }
    if ($ExpectedSha256 -ne '') {
        Say '  проверяю SHA-256…' 'DarkGray'
        $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Target).Hash.ToLowerInvariant()
        if ($hash -ne $ExpectedSha256.ToLowerInvariant()) { Fail ('Контрольная сумма не совпала: ' + $Label) }
    }
}

function New-Shortcut {
    param([string]$Path, [string]$Target, [string]$WorkingDir, [string]$Description)
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($Path)
    $sc.TargetPath = $Target
    $sc.WorkingDirectory = $WorkingDir
    $sc.Description = $Description
    $sc.Save()
}

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch { }

if ($InstallDir -eq '') {
    if ($env:RULIVE_INSTALL_DIR) { $InstallDir = $env:RULIVE_INSTALL_DIR }
    else { $InstallDir = Join-Path $env:LOCALAPPDATA 'RULiveVoice' }
}
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)

Write-Host ''
Write-Host '===============================================================' -ForegroundColor Magenta
Write-Host '  RU Live Voice - установка для Chrome и Яндекс Браузера' -ForegroundColor White
Write-Host '  Локальный перевод + нейроголос Silero. Без сервера.' -ForegroundColor DarkGray
Write-Host '===============================================================' -ForegroundColor Magenta
Say ('Папка установки: ' + $InstallDir) 'DarkGray'
if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir 'extension\manifest.json'))) {
    Fail 'Установочные файлы повреждены: в этой папке нет payload\extension.'
}
if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir 'backend\live_translate.py'))) {
    Fail 'Установочные файлы повреждены: в этой папке нет payload\backend.'
}

if (-not (Test-Path -LiteralPath $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }

# ---------------------------------------------------------------- extension
Section '1/5. Копирую расширение для Chrome и Яндекс Браузера'
$destExt = Join-Path $InstallDir 'extension'
if (Test-Path -LiteralPath $destExt) { Remove-Item -LiteralPath $destExt -Recurse -Force }
Copy-Item -LiteralPath (Join-Path $PayloadDir 'extension') -Destination $destExt -Recurse
Say ('  расширение: ' + $destExt) 'Green'

# ---------------------------------------------------------------- backend
Section '2/5. Копирую локальный движок перевода'
$appDir = Join-Path $InstallDir 'app'
$oldConfig = $null
$configPath = Join-Path $appDir 'config.json'
if (Test-Path -LiteralPath $configPath) { $oldConfig = Get-Content -Raw -Encoding UTF8 -LiteralPath $configPath }
# 0.3.1 and older pinned one demo stream; 0.3.2+ follows the browser tab instead.
if ($oldConfig -and $oldConfig -match '38f14vHSCFo') { $oldConfig = $null }
if (Test-Path -LiteralPath $appDir) { Remove-Item -LiteralPath $appDir -Recurse -Force }
Copy-Item -LiteralPath (Join-Path $PayloadDir 'backend') -Destination $appDir -Recurse
if ($oldConfig) {
    [System.IO.File]::WriteAllText($configPath, $oldConfig, (New-Object System.Text.UTF8Encoding($false)))
} elseif (-not (Test-Path -LiteralPath $configPath)) {
    $defaultConfig = "{}`r`n"
    [System.IO.File]::WriteAllText($configPath, $defaultConfig, (New-Object System.Text.UTF8Encoding($false)))
}
Say ('  движок: ' + $appDir) 'Green'
Say '  переводчик сам подключается к прямому эфиру, открытому в активной вкладке YouTube.' 'DarkGray'

if (-not $SkipBackend) {
    # Python runtime
    Section '3/5. Ставлю изолированный Python и зависимости (только для этого приложения)'
    $binDir = Join-Path $InstallDir 'bin'
    New-Item -ItemType Directory -Path $binDir -Force | Out-Null

    $uv = ''
    if ($UvPath -ne '' -and (Test-Path -LiteralPath $UvPath)) {
        $uv = $UvPath
    } else {
        $uv = Join-Path $binDir 'uv.exe'
        if (-not (Test-Path -LiteralPath $uv)) {
            $uvZip = Join-Path $InstallDir 'uv.zip'
            Get-RemoteFile -Url 'https://github.com/astral-sh/uv/releases/download/0.12.17/uv-x86_64-pc-windows-msvc.zip' -Target $uvZip -ExpectedSize 17906210 -Label 'uv (загрузчик Python)'
            Say '  распаковываю uv…' 'DarkGray'
            $uvExtract = Join-Path $binDir 'uv_extract'
            if (Test-Path -LiteralPath $uvExtract) { Remove-Item -LiteralPath $uvExtract -Recurse -Force }
            Expand-Archive -LiteralPath $uvZip -DestinationPath $uvExtract -Force
            $foundUv = Get-ChildItem -LiteralPath $uvExtract -Recurse -Filter 'uv.exe' | Select-Object -First 1
            if ($foundUv -eq $null) { Fail 'В архиве uv не найден uv.exe' }
            Copy-Item -LiteralPath $foundUv.FullName -Destination $uv -Force
            Remove-Item -LiteralPath $uvExtract -Recurse -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $uvZip -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path -LiteralPath $uv)) { Fail 'uv.exe не найден.' }

    # Deno is the JS runtime used by yt-dlp to solve YouTube's JS challenges.
    $deno = Join-Path $binDir 'deno.exe'
    if (-not (Test-Path -LiteralPath $deno)) {
        $denoZip = Join-Path $binDir 'deno.zip'
        Get-RemoteFile -Url 'https://github.com/denoland/deno/releases/download/v2.9.9/deno-x86_64-pc-windows-msvc.zip' -Target $denoZip -ExpectedSize 44360302 -ExpectedSha256 'efdeb5d780faba02b4af2dddaaae6b360c188f97f0e43774df56e0240b7aeade' -Label 'Deno 2.9.9 (JS-runtime для YouTube)'
        $denoExtract = Join-Path $binDir 'deno_extract'
        if (Test-Path -LiteralPath $denoExtract) { Remove-Item -LiteralPath $denoExtract -Recurse -Force }
        Expand-Archive -LiteralPath $denoZip -DestinationPath $denoExtract -Force
        $foundDeno = Get-ChildItem -LiteralPath $denoExtract -Recurse -Filter 'deno.exe' | Select-Object -First 1
        if ($foundDeno -eq $null) { Fail 'В архиве Deno не найден deno.exe' }
        Copy-Item -LiteralPath $foundDeno.FullName -Destination $deno -Force
        Remove-Item -LiteralPath $denoExtract -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $denoZip -Force -ErrorAction SilentlyContinue
    }

    # Put both the managed Python and the virtualenv under our own directory.
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $InstallDir 'runtime\python'
    $env:UV_LINK_MODE = 'copy'
    $venvDir = Join-Path $InstallDir 'venv'
    $venvPy = Join-Path $venvDir 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Say '  ставлю Python 3.11 (локально для приложения)…' 'Yellow'
        $code = Invoke-Native $uv @('python', 'install', '3.11', '--no-bin')
        Say '  создаю виртуальное окружение…' 'Yellow'
        $code = Invoke-Native $uv @('venv', '--python', '3.11', '--python-preference', 'only-managed', $venvDir)
    }
    if (-not (Test-Path -LiteralPath $venvPy)) { Fail 'Не удалось создать Python-окружение (venv).' }

    $req = Join-Path $appDir 'requirements.txt'
    Say '  устанавливаю зависимости (sherpa-onnx, onnxruntime, numpy, soundfile, yt-dlp, yt-dlp-ejs, ffmpeg)…' 'Yellow'
    Say '  это может занять 2–6 минут в зависимости от интернета.' 'DarkGray'
    $code = Invoke-Native $uv @('pip', 'install', '--python', $venvPy, '--link-mode', 'copy', '-r', $req)
    Say '  зависимости установлены.' 'Green'

    # Models
    Section '4/5. Скачиваю модели распознавания речи и нейроголоса'
    $modelRoot = Join-Path $InstallDir 'models'
    $sileroDir = Join-Path $modelRoot 'silero\v5_6_ru'
    $sileroZip = Join-Path $modelRoot 'silero\v5_6_ru.zip'
    $needSilero = -not (Test-Path -LiteralPath (Join-Path $sileroDir 'bundle-v5_6_ru.json'))
    if ($needSilero) {
        Get-RemoteFile -Url 'https://github.com/some1-in-here/silero-tts-onnx/releases/download/v0.10.0/silero-v5_6_ru-onnx-48000.zip' -Target $sileroZip -ExpectedSize 162739605 -ExpectedSha256 '8f483047e0744022e7bd30a5955f66260710aadee055c7c7f1da02ecf930ab2d' -Label 'Silero v5.6 RU (нейроголос, 155 МБ)'
        Say '  распаковываю Silero…' 'DarkGray'
        if (Test-Path -LiteralPath $sileroDir) { Remove-Item -LiteralPath $sileroDir -Recurse -Force }
        Expand-Archive -LiteralPath $sileroZip -DestinationPath $sileroDir -Force
        Remove-Item -LiteralPath $sileroZip -Force -ErrorAction SilentlyContinue
    } else {
        Say '  Silero уже установлен.' 'DarkGray'
    }

    $svDir = Join-Path $modelRoot 'sensevoice'
    New-Item -ItemType Directory -Path $svDir -Force | Out-Null
    Get-RemoteFile -Url 'https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/2365baeacb507f821a0c8120fcee3d484dba7a07/model.int8.onnx' -Target (Join-Path $svDir 'model.int8.onnx') -ExpectedSize 239233841 -ExpectedSha256 'c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51' -Label 'SenseVoice int8 (распознавание английской речи, 228 МБ)'
    Get-RemoteFile -Url 'https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/2365baeacb507f821a0c8120fcee3d484dba7a07/tokens.txt' -Target (Join-Path $svDir 'tokens.txt') -ExpectedSize 315894 -ExpectedSha256 'f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc' -Label 'SenseVoice tokens'
    Say '  модели на месте.' 'Green'
} else {
    Section '3/5 и 4/5. Движок и модели пропущены (-SkipBackend)'
}

# ---------------------------------------------------------------- launcher
Section '5/5. Создаю ярлыки и открываю страницы расширений'
$startCmd = Join-Path $InstallDir 'start_backend.cmd'
$startLines = @(
    '@echo off',
    'chcp 65001 >nul',
    'set "RULIVE_HOME=%~dp0"',
    '"%~dp0venv\Scripts\python.exe" -u "%~dp0app\run_ru_live_voice.py"',
    'if errorlevel 1 pause'
)
[System.IO.File]::WriteAllText($startCmd, ($startLines -join "`r`n") + "`r`n", (New-Object System.Text.ASCIIEncoding))

$stopCmd = Join-Path $InstallDir 'stop_backend.cmd'
$stopLines = @(
    '@echo off',
    'chcp 65001 >nul',
    'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_backend.ps1"'
)
[System.IO.File]::WriteAllText($stopCmd, ($stopLines -join "`r`n") + "`r`n", (New-Object System.Text.ASCIIEncoding))
$stopPs = @(
    '$root = Split-Path -Parent $MyInvocation.MyCommand.Path',
    '$pidFile = Join-Path $root ''run_pids.json''',
    'if (Test-Path -LiteralPath $pidFile) {',
    '  $ids = Get-Content -Raw -Encoding UTF8 -LiteralPath $pidFile | ConvertFrom-Json',
    '  foreach ($name in @(''live'',''tts'',''parent'')) {',
    '    $v = $ids.$name',
    '    if ($v) { try { Stop-Process -Id ([int]$v) -Force -ErrorAction SilentlyContinue } catch {} }',
    '  }',
    '}',
    'Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue',
    'Write-Host ''RU Live Voice остановлен.''',
    'timeout /t 2 >nul'
)
[System.IO.File]::WriteAllText((Join-Path $InstallDir 'stop_backend.ps1'), ($stopPs -join "`r`n") + "`r`n", (New-Object System.Text.UTF8Encoding($true)))

# Native messaging: lets the extension start/stop the engine by itself.
try {
    $nativeDir = Join-Path $InstallDir 'native'
    New-Item -ItemType Directory -Path $nativeDir -Force | Out-Null
    $hostCmd = Join-Path $nativeDir 'rulv_host.cmd'
    $hostLines = @(
        '@echo off',
        '"%~dp0..\venv\Scripts\python.exe" -u "%~dp0..\app\native_host.py" %*'
    )
    [System.IO.File]::WriteAllText($hostCmd, ($hostLines -join "`r`n") + "`r`n", (New-Object System.Text.ASCIIEncoding))
    $hostManifest = Join-Path $nativeDir 'com.rulivevoice.launcher.json'
    $manifestObj = [ordered]@{
        name = 'com.rulivevoice.launcher'
        description = 'RU Live Voice engine launcher'
        path = $hostCmd
        type = 'stdio'
        allowed_origins = @('chrome-extension://lmikhbmcfkgdfnahliaahoakgfjghlhh/')
    }
    [System.IO.File]::WriteAllText($hostManifest, ($manifestObj | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))
    foreach ($key in @('HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.rulivevoice.launcher',
                       'HKCU:\Software\Chromium\NativeMessagingHosts\com.rulivevoice.launcher',
                       'HKCU:\Software\Yandex\YandexBrowser\NativeMessagingHosts\com.rulivevoice.launcher')) {
        New-Item -Path $key -Force | Out-Null
        Set-Item -Path $key -Value $hostManifest
    }
    Say '  автозапуск из браузера настроен (переводчик стартует сам при открытии эфира).' 'Green'
} catch {
    Say ('  не удалось настроить автозапуск: ' + $_.Exception.Message + '. Используйте ярлык запуска.') 'Yellow'
}

# Step-by-step page for the one manual step (loading the unpacked extension).
$guide = Join-Path $InstallDir 'enable_extension.html'
try {
    $tpl = [System.IO.File]::ReadAllText((Join-Path $ScriptDir 'enable_extension.html'), [System.Text.Encoding]::UTF8)
    [System.IO.File]::WriteAllText($guide, $tpl.Replace('__EXT_PATH__', $destExt), (New-Object System.Text.UTF8Encoding($false)))
} catch {
    Say ('  не удалось создать страницу-подсказку: ' + $_.Exception.Message) 'Yellow'
    $guide = $null
}

if (-not $NoShortcuts) {
    try {
        $desktop = [Environment]::GetFolderPath('Desktop')
        $startMenu = [Environment]::GetFolderPath('StartMenu')
        $startLnk = Join-Path $desktop 'RU Live Voice - запустить переводчик.lnk'
        New-Shortcut -Path $startLnk -Target $startCmd -WorkingDir $InstallDir -Description 'Запустить живой русский перевод и нейроголос'
        $menuDir = Join-Path $startMenu 'Programs'
        New-Shortcut -Path (Join-Path $menuDir 'RU Live Voice - запустить переводчик.lnk') -Target $startCmd -WorkingDir $InstallDir -Description 'RU Live Voice'
        $stopLnk = Join-Path $desktop 'RU Live Voice - остановить.lnk'
        New-Shortcut -Path $stopLnk -Target $stopCmd -WorkingDir $InstallDir -Description 'Остановить RU Live Voice'
        if ($guide) { New-Shortcut -Path (Join-Path $desktop 'RU Live Voice - как включить расширение.lnk') -Target $guide -WorkingDir $InstallDir -Description 'Как включить расширение RU Live Voice в браузере' }
        Say '  ярлыки на рабочем столе и в меню Пуск созданы.' 'Green'
    } catch {
        Say ('  не удалось создать ярлыки: ' + $_.Exception.Message) 'Yellow'
    }
}

# Browser detection (Chrome + Yandex). Leave the extensions pages open for
# the one-time "Developer mode -> Load unpacked" step, which browsers require
# for local unsigned extensions.
$browsers = @()
$chromePaths = @(
    (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe'),
    (Join-Path $env:LOCALAPPDATA 'Google\Chrome\Application\chrome.exe')
)
foreach ($p in $chromePaths) {
    if ($p -and (Test-Path -LiteralPath $p)) { $browsers += @{ Name = 'Google Chrome'; Path = $p; Url = 'chrome://extensions/' }; break }
}
$yandexPaths = @(
    (Join-Path $env:ProgramFiles 'Yandex\YandexBrowser\Application\browser.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Yandex\YandexBrowser\Application\browser.exe'),
    (Join-Path $env:LOCALAPPDATA 'Yandex\YandexBrowser\Application\browser.exe')
)
foreach ($p in $yandexPaths) {
    if ($p -and (Test-Path -LiteralPath $p)) { $browsers += @{ Name = 'Яндекс Браузер'; Path = $p; Url = 'browser://extensions/' }; break }
}

try { Set-Clipboard -Value $destExt } catch { }
if (-not $NoOpen) {
    if ($browsers.Count -eq 0) {
        Say '  Chrome и Яндекс Браузер не найдены в стандартных папках.' 'Yellow'
        Say '  Установите браузер, затем вручную откройте chrome://extensions или browser://extensions.' 'Yellow'
    }
    foreach ($b in $browsers) {
        try {
            Say ('  открываю ' + $b.Name + ' → ' + $b.Url) 'Gray'
            $openArgs = @($b.Url)
            if ($guide) { $openArgs += ('"' + $guide + '"') }
            Start-Process -FilePath $b.Path -ArgumentList $openArgs | Out-Null
        } catch { Say ('  не удалось открыть ' + $b.Name + ': ' + $_.Exception.Message) 'Yellow' }
    }
    if ($browsers.Count -eq 0 -and $guide) { try { Start-Process -FilePath $guide | Out-Null } catch { } }
}

Write-Host ''
Write-Host 'ГОТОВО: файлы установлены.' -ForegroundColor Green
Write-Host ''
Write-Host '###############################################################' -ForegroundColor Yellow
Write-Host '#  ОСТАЛСЯ 1 ШАГ: ВКЛЮЧИТЕ РАСШИРЕНИЕ В БРАУЗЕРЕ ВРУЧНУЮ       #' -ForegroundColor Yellow
Write-Host '#  Сам браузер ставить расширения не даёт — это его защита.   #' -ForegroundColor Yellow
Write-Host '###############################################################' -ForegroundColor Yellow
if ($guide) { Write-Host ('Пошаговая страница открыта в браузере. Если нет — откройте: ' + $guide) -ForegroundColor White }
Write-Host 'Коротко:' -ForegroundColor Yellow
Write-Host '  1. В открытой вкладке Chrome / Яндекс Браузера включите «Режим разработчика».' -ForegroundColor White
Write-Host '     - Chrome: переключатель в правом верхнем углу chrome://extensions/.'
Write-Host '     - Яндекс: browser://extensions/ → включите режим разработчика.'
Write-Host '  2. Нажмите «Загрузить распакованное расширение» (Chrome) или' -ForegroundColor White
Write-Host '     «Загрузить распакованное расширение» (Яндекс).'
Write-Host '  3. Вставьте путь в поле папки (Ctrl+V — он уже в буфере обмена) и нажмите «Выбрать папку»:'
Write-Host ('     ' + $destExt) -ForegroundColor White
Write-Host '  4. Если рядом в списке осталась старая версия RU Live Voice — удалите её.'
Write-Host ''
Write-Host 'Дальше ничего запускать не нужно: откройте прямой эфир YouTube — переводчик стартует сам.' -ForegroundColor White
Write-Host 'Запасной вариант: ярлык «RU Live Voice - запустить переводчик» на рабочем столе.'
Write-Host 'Он запускает локальный движок (окно с логами нельзя закрывать во время просмотра).'
Write-Host 'Остановка: ярлык «RU Live Voice - остановить» или Ctrl+C в окне движка.'
Write-Host 'Эфир выбирать не нужно: переводчик берёт прямой эфир из активной вкладки YouTube.'
Write-Host ''
Write-Host 'Важно: расширение работает с локальным движком на этом ПК.' -ForegroundColor DarkYellow
Write-Host 'Звук эфира идёт в Speech Recognition на этом же ПК, текст перевода уходит в публичный переводчик (clients5.google.com / MyMemory).'
Write-Host ''

if (-not $SkipBackend -and -not $NoLaunch) {
    if ($env:RULIVE_NONINTERACTIVE -ne '1') {
        [void](Read-Host 'Когда расширение включено, нажмите Enter — запущу локальный движок')
    }
    Start-Process -FilePath $startCmd -WorkingDirectory $InstallDir
    Say 'Локальный движок запускается в отдельном окне. Откройте эфир в браузере — голос пойдёт сам.' 'Green'
}
