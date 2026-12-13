<#
.SYNOPSIS
    Installs or updates MSI-Mystic-Light-Bridge as a native Windows Service
    (LocalSystem) and optionally installs PawnIO 2.x for direct ENE DDR5 RAM RGB.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\bridge\install_windows_service.ps1
    powershell -ExecutionPolicy Bypass -File .\bridge\install_windows_service.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [int]$Port = 7420,
    [switch]$SkipPawnIO,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$ServiceName = "MSIMysticLightBridge"
$DisplayName = "MSI Mystic Light Home Assistant Bridge"
$Description = "Local Home Assistant bridge for MSI Mystic Light motherboards, DDR5 RGB RAM (PawnIO), and built-in Mystic Light settings."
$FirewallRuleName = "MSI Mystic Light HA Bridge (TCP $Port)"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Host "Requesting one-time Administrator approval to configure the Windows Service..." -ForegroundColor Yellow
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-Port", $Port)
    if ($SkipPawnIO) { $argList += "-SkipPawnIO" }
    if ($Uninstall) { $argList += "-Uninstall" }
    Start-Process powershell.exe -Verb RunAs -ArgumentList $argList
    exit 0
}

try {
    $RepoRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
    $DistExe = Join-Path $RepoRoot "dist\MSI-Mystic-Light-Bridge.exe"
    $ProgramDataDir = Join-Path $env:ProgramData "MSI-Mystic-Light-Bridge"
    $ServiceExe = Join-Path $ProgramDataDir "MSI-Mystic-Light-Bridge-Service.exe"
    $ServiceConfig = Join-Path $ProgramDataDir "config.json"
    $ServiceSdkDir = Join-Path $ProgramDataDir "sdk"

    if ($Uninstall) {
        Write-Host "Stopping and removing Windows Service '$ServiceName'..." -ForegroundColor Yellow
        Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & sc.exe delete $ServiceName | Out-Null
        $ErrorActionPreference = $prev
        Remove-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
        Write-Host "Windows Service uninstalled." -ForegroundColor Green
        Read-Host "Press Enter to close"
        exit 0
    }

    # 1. Stop existing service and tray instances cleanly so no EXE file is locked
    Write-Host "Stopping existing bridge service & tray processes..." -ForegroundColor Cyan
    $existingSvc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($existingSvc) {
        # Disable failure auto-restart temporarily so SCM doesn't relaunch mid-update
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & sc.exe failure $ServiceName reset= 0 actions= "" | Out-Null
        $ErrorActionPreference = $prev
        Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
        for ($i = 0; $i -lt 15; $i++) {
            $cur = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
            if (-not $cur -or $cur.Status -eq "Stopped") { break }
            Start-Sleep -Milliseconds 500
        }
    }
    Stop-Process -Name "MSI-Mystic-Light-Bridge" -Force -ErrorAction SilentlyContinue
    Stop-Process -Name "MSI-Mystic-Light-Bridge-Service" -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1

    # 2. Verify dist\MSI-Mystic-Light-Bridge.exe exists
    if (-not (Test-Path $DistExe)) {
        throw "EXE not found at $DistExe. Run .\bridge\build_exe.ps1 first."
    }

    # 3. Prepare ProgramData directory and copy dedicated Service EXE
    New-Item -ItemType Directory -Force -Path $ProgramDataDir | Out-Null
    New-Item -ItemType Directory -Force -Path $ServiceSdkDir | Out-Null
    Copy-Item $DistExe $ServiceExe -Force

    $LocalSdkDir = Join-Path $RepoRoot "bridge\sdk"
    if (Test-Path $LocalSdkDir) {
        Copy-Item (Join-Path $LocalSdkDir "*.dll") $ServiceSdkDir -Force -ErrorAction SilentlyContinue
    }

    # 4. Migrate existing per-user config so your API key stays identical
    $UserConfig = Join-Path $env:APPDATA "MSI-Mystic-Light-Bridge\config.json"
    if (-not (Test-Path $ServiceConfig) -and (Test-Path $UserConfig)) {
        Copy-Item $UserConfig $ServiceConfig -Force
        Write-Host "Migrated existing config & API key from $UserConfig" -ForegroundColor Cyan
    }

    & $ServiceExe --config $ServiceConfig --self-test | Out-Null
    & icacls $ProgramDataDir /grant "*S-1-5-32-545:(OI)(CI)R" /T /Q | Out-Null

    # 5. Install official signed PawnIO 2.x driver (for direct ENE DDR5 RAM RGB control)
    $PawnIoDll = "C:\Program Files\PawnIO\PawnIOLib.dll"
    if (-not $SkipPawnIO -and -not (Test-Path $PawnIoDll)) {
        Write-Host "Installing signed PawnIO 2.x driver for direct DDR5 RAM RGB control..." -ForegroundColor Cyan
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if ($winget) {
            $prev = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & winget.exe install --id namazso.PawnIO --exact --silent --accept-package-agreements --accept-source-agreements
            $ErrorActionPreference = $prev
            if (Test-Path $PawnIoDll) {
                Write-Host "PawnIO 2.x installed successfully!" -ForegroundColor Green
            } else {
                Write-Warning "winget did not finish installing PawnIO. You can install it manually from https://pawnio.eu and then restart the service."
            }
        } else {
            Write-Warning "winget not found. Install PawnIO 2.x manually from https://pawnio.eu for DDR5 RAM control."
        }
    } elseif (Test-Path $PawnIoDll) {
        Write-Host "PawnIO 2.x already installed." -ForegroundColor Green
    }

    # 6. Configure Windows Firewall for Home Assistant on LAN (Private/Domain)
    Remove-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
    New-NetFirewallRule `
        -DisplayName $FirewallRuleName `
        -Direction Inbound `
        -Protocol TCP `
        -LocalPort $Port `
        -Profile Private,Domain `
        -Action Allow | Out-Null

    # 7. Create/recreate native Windows Service pointing to ProgramData\MSI-Mystic-Light-Bridge-Service.exe
    if ($existingSvc) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & sc.exe delete $ServiceName | Out-Null
        $ErrorActionPreference = $prev
        Start-Sleep -Seconds 1
    }

    $BinPath = "`"$ServiceExe`" --service --config `"$ServiceConfig`""
    Write-Host "Registering Windows Service '$ServiceName'..." -ForegroundColor Cyan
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

    Write-Host "Starting Windows Service '$ServiceName'..." -ForegroundColor Cyan
    Start-Service -Name $ServiceName
    Start-Sleep -Seconds 3

    $cfg = Get-Content $ServiceConfig -Raw | ConvertFrom-Json
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:$($cfg.port)/api/health" -TimeoutSec 6
    $state = Invoke-RestMethod -Uri "http://127.0.0.1:$($cfg.port)/api/state" -Headers @{ Authorization = "Bearer $($cfg.api_keys[0].key)" } -TimeoutSec 6

    Write-Host ""
    Write-Host "SUCCESS: Windows Service '$ServiceName' is RUNNING!" -ForegroundColor Green
    Write-Host "  Backend:     $($health.backend)"
    Write-Host "  Motherboard: $($health.board_model)"
    Write-Host "  Port:        $($cfg.port) (Auth required: $($health.auth_required))"
    Write-Host "  Devices:"
    foreach ($d in $state.devices) {
        Write-Host "    - $($d.id): $($d.name) ($($d.led_count) zones)" -ForegroundColor Green
    }
    Write-Host ""
    Write-Host "Now double-click dist\MSI-Mystic-Light-Bridge.exe (no admin needed) to open the tray icon!" -ForegroundColor Cyan
} catch {
    Write-Host ""
    Write-Host "INSTALLER ERROR: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace -ForegroundColor DarkGray
}

Write-Host ""
Read-Host "Press Enter to close"
