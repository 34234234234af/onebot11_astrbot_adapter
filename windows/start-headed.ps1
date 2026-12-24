<#
.SYNOPSIS
    Starts the headed QQ + NapCat + adapter gateway stack on Windows 10/11.

.DESCRIPTION
    "Headed" on Windows means the real official QQ desktop window. This script
    launches QQ through NapCat's launcher, then runs the gateway under a simple
    exponential-backoff supervisor. Readiness is reported from the gateway's own
    status file (logs\status.json), never by probing the gateway's listening port
    (the gateway is the one that listens on it — NapCat is a client).

    Gateway file logging is handled by its own RotatingFileHandler, so this
    script does not duplicate logs.

.PARAMETER NapCatDir
    Directory containing NapCat.Shell files (napcat.mjs / launcher.bat).
#>
param(
    [Parameter(Mandatory = $true)][string]$NapCatDir,
    [string]$ConfigPath = (Join-Path (Split-Path -Parent $PSScriptRoot) 'config\adapter.json')
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$AdapterDir = Join-Path $Root 'adapter'
$LogDir = Join-Path $Root 'logs'
$StatusPath = Join-Path $LogDir 'status.json'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Get-GatewayLinkState {
    if (-not (Test-Path $StatusPath)) { return 'no-status-yet' }
    try {
        $snapshot = Get-Content $StatusPath -Raw | ConvertFrom-Json
        $down = [bool]$snapshot.downstream.connected
        $up = [bool]$snapshot.upstream.connected
        return "downstream=$down upstream=$up"
    } catch {
        return 'status-unreadable'
    }
}

Write-Host "[1/3] starting NapCat launcher (headed QQ) from $NapCatDir"
$launcher = Join-Path $NapCatDir 'launcher.bat'
if (Test-Path $launcher) {
    try {
        Start-Process -FilePath 'cmd.exe' -ArgumentList "/c `"$launcher`"" `
            -WorkingDirectory $NapCatDir -Verb RunAs -ErrorAction Stop
    } catch {
        Write-Warning "无法以管理员权限启动 NapCat：$($_.Exception.Message)"
        Write-Warning '请手动右键“以管理员身份运行” launcher.bat；网关仍会继续启动并在 NapCat 上线后自动接入。'
    }
} else {
    Write-Warning "launcher.bat 不存在（$NapCatDir）；请手动启动 QQ + NapCat。"
}

Write-Host '[2/3] starting adapter gateway (auto restart with backoff)'
$python = (Get-Command python -ErrorAction Stop).Source
$backoff = 1
while ($true) {
    $env:PYTHONUNBUFFERED = '1'
    Push-Location $AdapterDir
    try {
        & $python -m onebot_adapter --config $ConfigPath
    } catch {
        Write-Warning "gateway 启动失败：$($_.Exception.Message)"
    } finally {
        Pop-Location
    }
    Write-Host "[3/3] gateway 退出，${backoff}s 后重启（当前链路：$(Get-GatewayLinkState)）"
    Start-Sleep -Seconds $backoff
    $backoff = [Math]::Min($backoff * 2, 60)
}
