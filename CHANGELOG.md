# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.2.0] - 2026-12-14

### Added
- **Native Windows Screen-Off & Sleep Power Handling (`win_service.py`, `msi_settings.py`, `server.py`):**
  - Windows Service now accepts `SERVICE_ACCEPT_POWEREVENT` and registers `RegisterPowerSettingNotification` for `GUID_CONSOLE_DISPLAY_STATE` and `GUID_MONITOR_POWER_ON` directly on its native SCM handle (works reliably in Session 0 where hidden windows cannot receive monitor events).
  - Standalone tray mode also registers `GUID_CONSOLE_DISPLAY_STATE` / `GUID_MONITOR_POWER_ON`.
  - New **Turn Off LEDs on Screen Off** setting (`turn_off_on_screen_off`, enabled by default in both the Tray **Lighting** tab and Home Assistant switches): cleanly blanks both Motherboard **and** DDR5 RAM when your display turns off, preserves manually-off state (never wakes lights you deliberately turned off), guards against `LEDKeeper2` racing monitor-off/wake, and restores exact lighting immediately on display wake (+2.5s safety re-sync).
- **Persisted Last Lighting State (`restore_last` startup action):**
  - Automatically saves the last Home Assistant / Tray lighting state to `last_state.json`, enabling a new `restore_last` option under **Lighting → On Bridge Startup**.

### Fixed
- **DDR5 RAM mismatch on Windows startup:**
  - `CompositeBackend.sync_secondary_from_motherboard()` now automatically mirrors the motherboard's `All Sync` lighting to DDR5 RAM immediately on startup (even when `startup_action` is `keep`), followed by delayed boot-settle sync passes (`+5s` and `+15s`, auto-canceled if Home Assistant or the user sends a command) so late-starting `Mystic_Light_Service` / `LEDKeeper2` cannot leave RAM out of sync after boot.
  - Added early-boot SMBus retry backoff in `PawnIoRamBackend.initialize()` so cold-boot SMBus contention never skips RAM detection.

## [1.1.0] - 2026-12-13

### Added
- **Home Assistant Entity Exposure Customization** (new **Home Assistant** tab in Windows Tray Settings):
  - **All Sync Only (Single Light)** mode — exposes only the single motherboard `All Sync` light entity to Home Assistant while still automatically syncing DDR5 RGB RAM behind the scenes.
  - **Group Controls Only** mode (`All Sync` + `All RAM`) and **Custom Selection** checklist to hide individual unused motherboard headers or RAM sticks.
  - Optional toggles to hide/show **Effect Speed sliders**, **MSI Center & Bridge Settings switches**, and **Diagnostic entities**, plus a one-click **Single-Entity Preset** and custom **All Sync** display name.
  - Automatic stale entity & empty device cleanup in Home Assistant on integration reload.
- **Expanded Lighting & Hardware Settings** (new **Lighting** tab in Windows Tray Settings):
  - **DDR5 RAM Brightness Scale (10–100%)** slider to balance bright RAM modules against motherboard ARGB headers.
  - **On Bridge Startup** lighting action (`keep`, `off`, or `color` with color picker & brightness).
  - **Turn Off LEDs on Windows Shutdown** toggle for the Windows Service.
  - Live **Pick Live Color** & **Turn Lights Off** controls, configurable **OpenRGB SDK** host/port/filter, configurable **Log Level**, and **Open Config / Logs Folder** button.

### Fixed
- **Instant Home Assistant status updates on `All Sync` & `All RAM`:** Fixed a multi-second UI lag when toggling `All Sync` off or on in Home Assistant (previously caused by skipping immediate cache updates and triggering HA's 10-second `DataUpdateCoordinator` refresh debouncer). Group `POST` requests now return the updated device snapshot in one round-trip, and fallback refreshes bypass the debouncer via `async_refresh()`.
- **Faster DDR5 RAM SMBus writes:** Batched per-stick ENE SMBus writes under a single `Global\Access_SMBUS.HTP.Method` lock and PIIX4 port switch instead of acquiring/releasing the bus lock on every individual LED register write.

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

[1.2.0]: https://github.com/var-gr/ha-mystic-light/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/var-gr/ha-mystic-light/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/var-gr/ha-mystic-light/releases/tag/v1.0.0
