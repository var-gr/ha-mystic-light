# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-13

### Added
- **Home Assistant Custom Integration (`custom_components/msi_mystic_light`)**:
  - HACS-ready repository with zero PyPI dependencies (`aiohttp` built-in).
  - UI Config Flow, Zeroconf/mDNS discovery (`_msi-mystic-light._tcp.local.`), Reconfigure flow, Re-auth flow, and Options flow.
  - Native `light` entities (RGB, brightness, effects, On/Off with state restoration), `number` (effect speed), `switch` (built-in MSI Center & bridge toggles), `button` (Refresh Devices), and `sensor` (Bridge Backend diagnostics).
  - Custom Home Assistant actions: `msi_mystic_light.set_all_color` and `msi_mystic_light.set_style`.
- **Windows Bridge, Native Service & System Tray App (`bridge/`)**:
  - Direct USB HID backend (`0DB0:0076`) for MSI 800-series motherboards (X870/X870E/B850/Z890/B860) with zero admin privileges and volatile-only writes (no NVRAM wear).
  - Direct ENE DDR5/DDR4 RGB RAM backend (`0x70–0x77`) via signed PawnIO 2.x + SHA-256-verified `SmbusPIIX4.bin`.
  - Automatic `CompositeBackend` pairing Motherboard + DDR5 RAM with automatic **All Sync** mirroring (`Sync RAM with Motherboard` toggle).
  - Fallback backends for OpenRGB SDK (`127.0.0.1:6742`), official MSI Mystic Light SDK (`MysticLight_SDK_x64.dll`), and Mock simulator.
  - Built-in MSI Center registry toggles (`LED Power Saving Mode`, `Overwrite Third-Party RGB`, `Mystic Light Master Switch`, `Disable Windows Dynamic Lighting`, `Razer Game Sync`, `SignalRGB Sync`, `Festival Mode`) plus automatic Windows wake re-sync (`WM_POWERBROADCAST`).
  - Native `LocalSystem` Windows Service (`--service`) paired with a non-admin System Tray UI (`MSI-Mystic-Light-Bridge.exe`) supporting one-click **Disable / MSI Center Only Mode**, multi-API-key management (`mlk_...`, required by default), quick color presets, and built-in web dashboard.
- **Windows Setup Installer & Automated Releases (`installer/`, `.github/workflows/release.yml`)**:
  - Inno Setup installer (`MSI-Mystic-Light-Bridge-Setup-v1.0.0.exe`) with Windows Service registration, Firewall rule, optional PawnIO driver installation, and clean Windows Apps uninstaller.
