<#
.SYNOPSIS
    Installs the OneBot V11 adapter gateway on Windows 10/11.

.DESCRIPTION
    Checks prerequisites (Python, official QQ, NapCat shell), installs the
    gateway python dependency, writes adapter.json with a random downstream
    token and registers an auto-start scheduled task that runs start-headed.ps1
    at logon.

.PARAMETER NapCatDir
    Directory containing NapCat.Shell files (napcat.mjs / launcher.bat).

.PARAMETER AstrBotUrl
    AstrBot aiocqhttp reverse-WS URL, e.g. ws://1.2.3.4:6199/ws

.PARAMETER AstrBotToken
    Token configured on the AstrBot aiocqhttp platform.

.PARAMETER SelfId
    Robot QQ number (sent to AstrBot as X-Self-ID).
#>
param(
    [Parameter(Mandatory = $true)][string]$NapCatDir,
    [Parameter(Mandatory = $true)][string]$AstrBotUrl,
    [Parameter(Mandatory = $true)][string]$AstrBotToken,
    [Parameter(Mandatory = $true)][string]$SelfId,
    [int]$GatewayPort = 6700,
    [int]$RssLimitMb = 900
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$AdapterDir = Join-Path $Root 'adapter'
$ConfigDir = Join-Path $Root 'config'
$ConfigPath = Join-Path $ConfigDir 'adapter.json'

function Write-Step([string]$Text) { Write-Host "`n== $Text ==" -ForegroundColor Cyan }

Write-Step '1/5 check python'
$python = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $python) {
    throw '未找到 Python。请安装 python.org 的 Python 3.10+（不要使用 Microsoft Store 版本），安装时勾选 Add to PATH。'
}
# The Microsoft Store alias stub exists on PATH but exits with code 1, and
# PowerShell does not throw on native non-zero exit codes, so check explicitly.
$version = & python -c "import sys;print('.'.join(map(str, sys.version_info[:3])))" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $version) {
    throw "python 无法运行（可能是 Microsoft Store 占位 stub）。请安装 python.org 的 Python 3.10+ 并重新打开终端。"
}
$parts = $version.Split('.')
if ([int]$parts[0] -lt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -lt 10)) {
    throw "需要 Python >= 3.10，当前为 $version。"
}
Write-Host "python $version"

Write-Step '2/5 check NapCat / QQ'
if (-not (Test-Path (Join-Path $NapCatDir 'napcat.mjs'))) {
    throw "napcat.mjs not found under $NapCatDir; unzip the NapCat.Shell archive there first."
}
if (-not (Test-Path (Join-Path $NapCatDir 'launcher.bat'))) {
    Write-Warning 'launcher.bat missing; start-headed.ps1 will fall back to manual QQ start.'
}
$qqKey = 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\QQ'
if (Test-Path $qqKey) {
    $qqPath = (Get-ItemProperty $qqKey).UninstallString
    Write-Host "QQ install hint: $qqPath"
} else {
    Write-Warning 'Official QQ installation not detected in the registry; install QQ 9.9.x first.'
}

Write-Step '3/5 python dependency'
& python -m pip install --disable-pip-version-check -q 'websockets==10.4'
if ($LASTEXITCODE -ne 0) {
    throw "pip install websockets 失败（exit $LASTEXITCODE）。请检查网络或 Python 安装。"
}
& python -c "import websockets; print('websockets', websockets.__version__)"

Write-Step '4/5 write configuration'
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
$bytes = New-Object byte[] 16
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$downToken = ($bytes | ForEach-Object { $_.ToString('x2') }) -join ''
$config = [ordered]@{
    upstream = [ordered]@{
        url = $AstrBotUrl
        token = $AstrBotToken
        self_id = $SelfId
        reconnect_min = 1.0
        reconnect_max = 30.0
        ping_interval = 20.0
        ping_timeout = 20.0
        open_timeout = 10.0
    }
    downstream = [ordered]@{
        host = '127.0.0.1'
        port = $GatewayPort
        path = '/ws'
        token = $downToken
        heartbeat_timeout = 150.0
    }
    buffer = [ordered]@{ max_events = 256; max_age_sec = 60.0 }
    dedupe = [ordered]@{ window_sec = 8.0; max_entries = 4096 }
    supervisor = [ordered]@{
        enabled = $false
        interval = 30.0
        container = ''
        rss_limit_mb = $RssLimitMb
        rss_strikes = 3
        offline_restart_sec = 300.0
        restart_cooldown_sec = 900.0
        max_restarts_per_hour = 3
        probe_timeout = 8.0
        restart_enabled = $false
    }
    log = [ordered]@{
        level = 'INFO'
        file = (Join-Path $Root 'logs\adapter.log')
        max_bytes = 5242880
        backups = 3
        console = $true
    }
    status_file = (Join-Path $Root 'logs\status.json')
}
[IO.File]::WriteAllText($ConfigPath, ($config | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding($false)))
Write-Host "config written: $ConfigPath"
Write-Host "downstream token (put it into NapCat OneBot reverse-WS client): $downToken"

Write-Step '5/5 auto-start task'
$startScript = Join-Path $PSScriptRoot 'start-headed.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$startScript`" -NapCatDir `"$NapCatDir`""
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName 'OneBotAdapterGateway' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host 'scheduled task registered: OneBotAdapterGateway'

Write-Host "`nDone. Next:" -ForegroundColor Green
Write-Host "  1. NapCat WebUI -> OneBot V11 -> 反向 WebSocket 客户端: ws://127.0.0.1:$GatewayPort/ws , token: $downToken"
Write-Host "  2. start it: powershell -File `"$startScript`" -NapCatDir `"$NapCatDir`""
Write-Host "  3. check: python -m onebot_adapter --config `"$ConfigPath`" --status"
