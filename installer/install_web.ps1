# RU Live Voice — one-line installer for Windows 10/11 (no EXE download):
#   irm https://raw.githubusercontent.com/Sparkyst/ru-live-voice/main/installer/install_web.ps1 | iex
# Downloads RULiveVoice-Installer-Files.zip from the GitHub release, checks SHA256,
# unpacks it to a temp folder and runs install.ps1. RULIVE_* environment variables apply.
& {
    $ErrorActionPreference = 'Stop'
    $version = 'v0.4.0'
    $expected = '9b4ec3ef76ce681a231bcc49575bb0732559c022a9f9845fb6a0420a6e2454fb'
    $url = "https://github.com/Sparkyst/ru-live-voice/releases/download/$version/RULiveVoice-Installer-Files.zip"
    $tmp = Join-Path $env:TEMP ('RULiveVoiceSetup_' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $zip = Join-Path $tmp 'files.zip'
        if ($env:RULIVE_ZIP_PATH) { Copy-Item -LiteralPath $env:RULIVE_ZIP_PATH -Destination $zip }
        else {
            Write-Host "Скачиваю RU Live Voice $version…"
            Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
        }
        $hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $expected) { throw "Контрольная сумма не совпала ($hash). Скачайте установщик ещё раз." }
        Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
        & powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $tmp 'install.ps1')
        if ($LASTEXITCODE) { Write-Host "Установка завершилась с кодом $LASTEXITCODE" -ForegroundColor Yellow }
    } catch {
        Write-Host ('Ошибка: ' + $_.Exception.Message) -ForegroundColor Red
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}
