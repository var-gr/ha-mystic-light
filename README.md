# MSI Mystic Light for Home Assistant

[![Validate](https://github.com/var-gr/ha-mystic-light/actions/workflows/validate.yml/badge.svg)](https://github.com/var-gr/ha-mystic-light/actions/workflows/validate.yml)
[![Release](https://img.shields.io/github/v/release/var-gr/ha-mystic-light)](https://github.com/var-gr/ha-mystic-light/releases/latest)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Control your **MSI motherboard RGB headers, DDR5/DDR4 RGB RAM, and built-in MSI Center lighting settings** directly from **Home Assistant** — with a one-click Windows installer, native background service, system tray app, API key authentication, and instant **MSI Center Only** toggle.

Verified live on **MSI PRO X870E-P WIFI (`MS-7E70`)** + **ADATA XPG Lancer Blade DDR5 (`ENE_DRAM_DDR5` `0x71`/`0x73`)**.

---

## Features

- **Native Home Assistant Integration (HACS-ready, zero pip dependencies):**
  - Full UI Config Flow, Zeroconf/mDNS auto-discovery, Reconfigure, Re-auth, and Options flows.
  - **Light entities** for every header and RAM stick (On/Off with state restoration, RGB wheel, brightness, native effects).
  - **Number entities** for hardware animation speed.
  - **Switch entities** for built-in MSI Center toggles (`LED Power Saving Mode`, `Overwrite Third-Party RGB`, `Mystic Light Master Switch`, `Disable Windows Dynamic Lighting`, `Razer Game Sync`, `SignalRGB Sync`, `Festival Mode`) plus `Sync RAM with Motherboard` and `Re-apply HA Lights on Wake`.
  - **Button & Sensor entities** for hardware rescan and bridge diagnostics.
  - **Custom HA Actions:** `msi_mystic_light.set_all_color` and `msi_mystic_light.set_style`.
- **Easy Windows Setup Installer + Background Service + System Tray App:**
  - Single-click Windows installer (`MSI-Mystic-Light-Bridge-Setup-vX.Y.Z.exe`) installs the `MSIMysticLightBridge` Windows Service (`LocalSystem`), Firewall rule (TCP `7420`), optional signed **PawnIO 2.x** driver for direct DDR5 RAM sync, and System Tray app.
  - **Zero UAC / Admin prompts** after installation — the tray icon runs as a normal user and talks to the background service over a loopback-only control API.
  - **Customizable Home Assistant Entities** — choose **All Sync Only (Single Light)**, **Group Controls Only**, **All Devices & Zones**, or a **Custom Selection** checklist; optionally hide Speed sliders, MSI Center switches, or Diagnostics, and set a custom `All Sync` display name.
  - **Lighting & Hardware Controls** — automatic **RAM ↔ Motherboard Sync**, **DDR5 RAM Brightness Scale (10–100%)**, **Startup Lighting Action** (`keep` / `off` / custom color), **Turn Off on Windows Shutdown**, live color picker, and configurable OpenRGB SDK settings.
  - **Disable / MSI Center Only Mode** — uncheck **Enable Bridge** from the tray anytime to stop the LAN server, release all hardware handles, and hand exclusive control back to MSI Center.
  - **Secure by Default** — auto-generates a 256-bit API key (`mlk_...`) on first launch; create, copy, rotate, or revoke multiple named API keys from the tray UI.
  - **Built-in Web Dashboard** at `http://<pc-ip>:7420/` for quick browser testing.

---

## Hardware Compatibility

| Hardware | Backend | Notes |
| --- | --- | --- |
| **MSI 800-series motherboards** (AMD X870 / X870E / B850 / B840, Intel Z890 / B860 — USB `0DB0:0076`) | `hid` *(auto)* | Direct USB HID Report `0x50` (volatile writes only — no NVRAM wear). Works on Windows & Linux with no MSI Center required. |
| **ENE DDR5 / DDR4 RGB RAM** (ADATA XPG, G.Skill, etc. on AMD AM5/AM4 SMBus `0x70–0x77`) | `pawnio_ram` *(auto)* | Uses the official signed [PawnIO 2.x](https://pawnio.eu/) driver + SHA-256-verified `SmbusPIIX4.bin`. Automatically paired with `hid` and synced with `All Sync`. |
| **Older MSI motherboards, GPUs & synced peripherals** | `sdk` *(auto fallback)* | Official `MysticLight_SDK_x64.dll` via MSI Center's `Mystic_Light_Service`. |
| **Any OpenRGB-supported device** (Windows or Linux) | `openrgb` *(auto if running)* | Pure-Python OpenRGB SDK TCP client (`127.0.0.1:6742`). |

---

## Quick Start

### Part 1 — Install the Bridge on Your PC (2 Minutes)

1. Go to [**Releases**](https://github.com/var-gr/ha-mystic-light/releases/latest) and download **`MSI-Mystic-Light-Bridge-Setup-v*.exe`**.
2. Run the installer and keep the default checked options:
   - **Install Windows Background Service** *(no admin prompts needed later)*
   - **Allow TCP port 7420 in Windows Firewall** *(Private/Domain LAN only)*
   - **Install signed PawnIO 2.x driver** *(for direct DDR5/DDR4 RGB RAM sync)*
   - **Start System Tray App with Windows**
3. On the last screen, leave **Launch MSI Mystic Light Bridge** checked. The rainbow-ring **M** icon appears in your system tray and the **Settings & API Keys** window opens.
4. Note your **Home Assistant Host** (your PC's LAN IP) and **Port (`7420`)** on the **General** tab, then click **Copy Key** on the **API Keys & Security** tab (or right-click the tray icon → **Copy Primary API Key**).

> **Tip:** Reserve your PC's LAN IP as a static DHCP lease on your router so Home Assistant always reaches it at the same address.

---

### Part 2 — Install the Integration in Home Assistant

#### Option A — Via HACS (Recommended)

1. Open **HACS → Integrations → `⋮` (top right) → Custom repositories**.
2. Add **`https://github.com/var-gr/ha-mystic-light`** with category **Integration**.
3. Search for **MSI Mystic Light**, click **Download**, and **restart Home Assistant**.

#### Option B — Manual Installation

1. Copy [`custom_components/msi_mystic_light/`](custom_components/msi_mystic_light/) into `/config/custom_components/msi_mystic_light/` on your Home Assistant server.
2. **Restart Home Assistant**.

#### Connect Home Assistant to Your PC

1. Go to **Settings → Devices & Services → + Add Integration → MSI Mystic Light**.
2. Enter:
   - **PC IP Address or Hostname:** *(shown in the tray app's General tab)*
   - **Bridge Port:** `7420`
   - **API Token:** *(paste the `mlk_...` key you copied from the tray)*
   - **Polling Interval:** `10` seconds (default)
3. Click **Submit**. All motherboard headers, DDR5 RAM sticks, speed sliders, and MSI Center / power toggles appear immediately.

---

## Architecture

```text
Home Assistant (HAOS / Docker / Core)
  └── custom_components/msi_mystic_light      (aiohttp local polling + Zeroconf)
          │  HTTP REST API · TCP 7420 (Bearer / X-API-Key auth)
          ▼
Windows PC — MSIMysticLightBridge Service (LocalSystem, auto-start)
  ├── hid         → MSI 800-series USB HID (0DB0:0076)
  ├── pawnio_ram  → ENE DDR5/DDR4 RGB RAM via signed PawnIO 2.x (0x70–0x77)
  ├── openrgb     → OpenRGB SDK Server (127.0.0.1:6742, if running)
  ├── sdk         → Official MysticLight_SDK_x64.dll (fallback for older boards)
  └── 127.0.0.1:7421 (loopback-only control API)
          ▲
          │  Zero-admin local control
Windows System Tray App (MSI-Mystic-Light-Bridge.exe, normal user)
  └── Enable/Disable (MSI Center Mode), API Keys, MSI Center Settings, Quick Colors
```

---

## Home Assistant Automations & Services

### Set all lights (Motherboard + RAM) in one action

```yaml
action: msi_mystic_light.set_all_color
data:
  state: "on"
  rgb_color: [0, 255, 128]
  style: "Steady"
  brightness_pct: 80
```

### Switch a specific zone or all zones to a native style

```yaml
action: msi_mystic_light.set_style
data:
  device_id: MSI_MB
  style: "Breathing"
  speed: 1
```

---

## Bridge REST API

All routes except `GET /` and `GET /api/health` require `Authorization: Bearer <api_key>` or `X-API-Key: <api_key>` when authentication is enabled.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Built-in web control dashboard |
| `GET` | `/api/health` | Health, active backend, motherboard model, auth status |
| `GET` | `/api/state` | Full bridge metadata, devices, LED zones, and settings |
| `GET` | `/api/devices` | List all discovered devices and LED zones |
| `GET` | `/api/settings` | List built-in MSI Center & bridge toggles |
| `POST` | `/api/settings/{key}` | Toggle a setting (`{"value": true\|false, "reload_service": false}`) |
| `POST` | `/api/devices/{device_id}/leds/{led_index}` | Update `state`, `rgb`, `style`, `brightness`, `brightness_pct`, `speed` |
| `POST` | `/api/devices/{device_id}/all` | Update all LEDs on a device (syncs RAM when targeting `MSI_MB`) |
| `POST` | `/api/all` | Update all LEDs across every device (Motherboard + RAM) |
| `POST` | `/api/refresh` | Re-enumerate hardware devices |

---

## Running from Source / Linux

The bridge uses **Python's standard library only** (zero required `pip` packages):

```bash
# Headless CLI (Windows or Linux — uses /dev/hidraw* on Linux):
python bridge/msi_bridge.py

# Windows System Tray UI from source:
python bridge/tray_app.py

# Dry-run without hardware:
python bridge/msi_bridge.py --backend mock
```

To build the standalone `.exe` and Inno Setup installer yourself, see [CONTRIBUTING.md](CONTRIBUTING.md).

---

## Troubleshooting

- **Home Assistant cannot connect:** Confirm the `MSIMysticLightBridge` service is running (`services.msc`) and test `http://<pc-ip>:7420/api/health` from another device on your LAN. Ensure Windows Firewall allows TCP `7420` on your Private network.
- **DDR5 RAM not showing up:** Confirm **PawnIO 2.x** is installed (`C:\Program Files\PawnIO\PawnIOLib.dll` — install via `winget install namazso.PawnIO` or [pawnio.eu](https://pawnio.eu/)) and restart the `MSIMysticLightBridge` service.
- **Want to use MSI Center instead temporarily:** Right-click the tray icon and uncheck **Enable Bridge (uncheck for MSI Center only)**. The bridge stops its LAN server and releases all hardware handles until you re-enable it.
- **Logs:** Service logs are at `C:\ProgramData\MSI-Mystic-Light-Bridge\service.log`; tray logs are at `%APPDATA%\MSI-Mystic-Light-Bridge\bridge.log`.

---

## License

MIT License — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
