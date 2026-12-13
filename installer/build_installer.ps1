<#
.SYNOPSIS
    Builds the full release bundle locally:
      - dist\MSI-Mystic-Light-Bridge.exe (standalone EXE)
      - release\MSI-Mystic-Light-Bridge-Setup-v<Version>.exe (Inno Setup Windows installer, if ISCC is installed)
      - release\MSI-Mystic-Light-Bridge-Portable-v<Version>.zip
      - release\SHA256SUMS.txt
#>
[CmdletBinding()]
param(
    [string]$Version = "1.0.0"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
Push-Location $RepoRoot

try {
    & (Join-Path $RepoRoot "bridge\build_exe.ps1")

    $ReleaseDir = Join-Path $RepoRoot "release"
    New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

    $DistExe = Join-Path $RepoRoot "dist\MSI-Mystic-Light-Bridge.exe"
    $StandaloneOut = Join-Path $ReleaseDir "MSI-Mystic-Light-Bridge.exe"
    Copy-Item $DistExe $StandaloneOut -Force

    # Build Portable ZIP
    $PortableStage = Join-Path $env:TEMP "msi_portable_stage_$Version"
    Remove-Item $PortableStage -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path (Join-Path $PortableStage "dist") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $PortableStage "bridge") | Out-Null
    Copy-Item $DistExe (Join-Path $PortableStage "dist\MSI-Mystic-Light-Bridge.exe") -Force
    Copy-Item (Join-Path $RepoRoot "bridge\install_windows_service.ps1") (Join-Path $PortableStage "bridge\") -Force
    Copy-Item (Join-Path $RepoRoot "bridge\install_windows_service.bat") (Join-Path $PortableStage "bridge\") -Force
    Copy-Item (Join-Path $RepoRoot "README.md") $PortableStage -Force
    Copy-Item (Join-Path $RepoRoot "LICENSE") $PortableStage -Force

    $PortableZip = Join-Path $ReleaseDir "MSI-Mystic-Light-Bridge-Portable-v$Version.zip"
    Remove-Item $PortableZip -Force -ErrorAction SilentlyContinue
    Compress-Archive -Path (Join-Path $PortableStage "*") -DestinationPath $PortableZip
    Remove-Item $PortableStage -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "Created portable ZIP: $PortableZip" -ForegroundColor Green

    # Build Inno Setup Windows Installer if ISCC is available
    $Iscc = Get-Command iscc.exe -ErrorAction SilentlyContinue
    if (-not $Iscc) {
        $IsccPath = @(
            "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
            "C:\Program Files\Inno Setup 6\ISCC.exe"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    } else {
        $IsccPath = $Iscc.Source
    }

    if ($IsccPath) {
        Write-Host "Compiling Inno Setup installer with $IsccPath..." -ForegroundColor Cyan
        & $IsccPath "/DMyAppVersion=$Version" (Join-Path $RepoRoot "installer\MSI-Mystic-Light-Bridge.iss")
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed" }
    } else {
        Write-Warning "Inno Setup 6 (ISCC.exe) not found locally; skipping Setup EXE (GitHub Actions release.yml builds it automatically on tag push)."
    }

    # Generate SHA256SUMS.txt
    $SumsFile = Join-Path $ReleaseDir "SHA256SUMS.txt"
    $lines = Get-ChildItem $ReleaseDir -File | Where-Object { $_.Name -ne "SHA256SUMS.txt" } | Sort-Object Name | ForEach-Object {
        $h = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        "$h  $($_.Name)"
    }
    $lines | Set-Content -Path $SumsFile -Encoding ASCII
    Write-Host "Wrote checksums: $SumsFile" -ForegroundColor Green
} finally {
    Pop-Location
}
