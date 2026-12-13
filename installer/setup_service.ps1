<#
.SYNOPSIS
    Internal install/uninstall helper invoked by the Inno Setup Windows installer.
    Configures the MSIMysticLightBridge LocalSystem Windows Service, ProgramData
    config permissions, Windows Firewall rule, and optional PawnIO 2.x driver.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("install", "uninstall")]
    [string]$Action,
    [string]$InstallDir = (Split-Path -Parent $PSCommandPath),
    [int]$Port = 7420,
    [switch]$InstallService,
    [switch]$AddFirewall,
    [switch]$InstallPawnIO
)

$ErrorActionPreference = "Stop"
$ServiceName = "MSIMysticLightBridge"
$DisplayName = "MSI Mystic Light Home Assistant Bridge"
$Description = "Local Home Assistant bridge for MSI Mystic Light motherboards, DDR5 RGB RAM (PawnIO), and built-in Mystic Light settings."
$FirewallRuleName = "MSI Mystic Light HA Bridge (TCP $Port)"
$ProgramDataDir = Join-Path $env:ProgramData "MSI-Mystic-Light-Bridge"
$ServiceConfig = Join-Path $ProgramDataDir "config.json"

function Stop-BridgeProcesses {
    $svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($svc) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & sc.exe failure $ServiceName reset= 0 actions= "" 2>$null | Out-Null
        $ErrorActionPreference = $prev
        Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
        for ($i = 0; $i -lt 15; $i++) {
            $cur = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
            if (-not $cur -or $cur.Status -eq "Stopped") { break }
            Start-Sleep -Milliseconds 400
        }
    }
    Stop-Process -Name "MSI-Mystic-Light-Bridge" -Force -ErrorAction SilentlyContinue
    Stop-Process -Name "MSI-Mystic-Light-Bridge-Service" -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
}

if ($Action -eq "uninstall") {
    Stop-BridgeProcesses
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & sc.exe delete $ServiceName 2>$null | Out-Null
    $ErrorActionPreference = $prev
    Remove-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
    exit 0
}

# --- Install / Upgrade ---
Stop-BridgeProcesses

$ServiceExe = Join-Path $InstallDir "MSI-Mystic-Light-Bridge-Service.exe"
$TrayExe = Join-Path $InstallDir "MSI-Mystic-Light-Bridge.exe"
if (-not (Test-Path $ServiceExe) -and (Test-Path $TrayExe)) {
    Copy-Item $TrayExe $ServiceExe -Force
}

New-Item -ItemType Directory -Force -Path $ProgramDataDir | Out-Null

# Migrate existing per-user config if present and ProgramData config doesn't exist yet
$UserConfig = Join-Path $env:APPDATA "MSI-Mystic-Light-Bridge\config.json"
if (-not (Test-Path $ServiceConfig) -and (Test-Path $UserConfig)) {
    Copy-Item $UserConfig $ServiceConfig -Force
}

if (Test-Path $ServiceExe) {
    & $ServiceExe --config $ServiceConfig --self-test | Out-Null
}
& icacls $ProgramDataDir /grant "*S-1-5-32-545:(OI)(CI)R" /T /Q | Out-Null

if ($InstallPawnIO -and -not (Test-Path "C:\Program Files\PawnIO\PawnIOLib.dll")) {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & winget.exe install --id namazso.PawnIO --exact --silent --accept-package-agreements --accept-source-agreements | Out-Null
        $ErrorActionPreference = $prev
    }
}

if ($AddFirewall) {
    Remove-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
    New-NetFirewallRule `
        -DisplayName $FirewallRuleName `
        -Direction Inbound `
        -Protocol TCP `
        -LocalPort $Port `
        -Profile Private,Domain `
        -Action Allow | Out-Null
}

if ($InstallService -and (Test-Path $ServiceExe)) {
    $existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($existing) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & sc.exe delete $ServiceName 2>$null | Out-Null
        $ErrorActionPreference = $prev
        Start-Sleep -Seconds 1
    }

    $BinPath = "`"$ServiceExe`" --service --config `"$ServiceConfig`""
    New-Service `
        -Name $ServiceName `
        -BinaryPathName $BinPath `
        -DisplayName $DisplayName `
        -Description $Description `
        -StartupType Automatic | Out-Null

    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & sc.exe config $ServiceName start= delayed-auto | Out-Null
    & sc.exe failure $ServiceName reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
    $ErrorActionPreference = $prev

    Start-Service -Name $ServiceName
}
