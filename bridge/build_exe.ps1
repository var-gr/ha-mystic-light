<#
.SYNOPSIS
    Builds dist\MSI-Mystic-Light-Bridge.exe — a standalone Windows system-tray
    and native Windows Service executable with bundled icons and signed
    SmbusPIIX4.bin for PawnIO ENE DDR5 RAM control.
#>
[CmdletBinding()]
param(
    [string]$OutputName = "MSI-Mystic-Light-Bridge"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
Push-Location $RepoRoot

try {
    # Ensure signed SmbusPIIX4.bin is present and SHA-256 verified before bundling
    $SmbusModule = Join-Path $RepoRoot "bridge\assets\SmbusPIIX4.bin"
    $ExpectedSha = "91f9b4b1c39e3d399ce48477a89d8f6bd3e58a2241064a4daec3a1513dff56e5"
    if (-not (Test-Path $SmbusModule)) {
        Write-Host "Downloading official signed SmbusPIIX4.bin from namazso/PawnIO.Modules..." -ForegroundColor Yellow
        $TmpZip = Join-Path $env:TEMP "pawnio_modules_0_2_12.zip"
        Invoke-WebRequest -Uri "https://github.com/namazso/PawnIO.Modules/releases/download/0.2.12/release_0_2_12.zip" -OutFile $TmpZip
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [System.IO.Compression.ZipFile]::OpenRead($TmpZip)
        try {
            $entry = $zip.Entries | Where-Object { $_.Name -ieq "SmbusPIIX4.bin" } | Select-Object -First 1
            if (-not $entry) { throw "SmbusPIIX4.bin not found in PawnIO.Modules archive" }
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $SmbusModule, $true)
        } finally {
            $zip.Dispose()
            Remove-Item $TmpZip -Force -ErrorAction SilentlyContinue
        }
    }
    $ActualSha = (Get-FileHash -Path $SmbusModule -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualSha -ne $ExpectedSha) {
        throw "SmbusPIIX4.bin SHA-256 verification failed (got $ActualSha, expected $ExpectedSha)"
    }

    python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Installing PyInstaller..." -ForegroundColor Yellow
        python -m pip install pyinstaller
    }

    Write-Host "Building $OutputName.exe..." -ForegroundColor Cyan
    python -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --windowed `
        --name $OutputName `
        --icon "bridge\assets\icon_active.ico" `
        --paths "bridge" `
        --add-data "bridge\assets;assets" `
        --hidden-import "composite_backend" `
        --hidden-import "config" `
        --hidden-import "hid_backend" `
        --hidden-import "mock_backend" `
        --hidden-import "models" `
        --hidden-import "msi_sdk" `
        --hidden-import "msi_settings" `
        --hidden-import "openrgb_backend" `
        --hidden-import "ram_pawnio" `
        --hidden-import "server" `
        --hidden-import "win_service" `
        "bridge\tray_app.py"

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE"
    }

    $ExePath = Join-Path $RepoRoot "dist\$OutputName.exe"
    Write-Host ""
    Write-Host "Built successfully: $ExePath" -ForegroundColor Green
} finally {
    Pop-Location
}
