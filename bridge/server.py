"""Zero-dependency HTTP REST API & Web UI server for the MSI Mystic Light Bridge."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import secrets
from typing import Any
from urllib.parse import unquote, urlparse

from models import BackendError, MysticLightBackend, normalize_rgb
from msi_settings import (
    BaseSettingsManager,
    InMemorySettingsManager,
    SettingsPermissionError,
    WindowsMsiSettingsManager,
)

_LOGGER = logging.getLogger(__name__)

BRIDGE_VERSION = "1.1.0"

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>MSI Mystic Light Bridge</title>
<style>
  :root {
    --bg: #0f1117; --card: #181c26; --border: #282e3d;
    --fg: #eef1f7; --muted: #9aa3b2; --accent: #ff2e4c;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
         background: var(--bg); color: var(--fg); padding: 24px; }
  .wrap { max-width: 960px; margin: 0 auto; }
  header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
           gap: 12px; margin-bottom: 20px; border-bottom: 1px solid var(--border); padding-bottom: 14px; }
  h1 { margin: 0; font-size: 1.35rem; letter-spacing: 0.02em; }
  .badge { background: #232838; border: 1px solid var(--border); border-radius: 999px;
           padding: 4px 10px; font-size: 0.8rem; color: var(--muted); }
  .controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  button, select, input[type="text"], input[type="password"] {
    background: #222736; color: var(--fg); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 12px; font-size: 0.88rem; cursor: pointer;
  }
  button.primary { background: var(--accent); border-color: var(--accent); font-weight: 600; }
  button:hover { filter: brightness(1.1); }
  .device { background: var(--card); border: 1px solid var(--border); border-radius: 12px;
            padding: 16px; margin-bottom: 18px; }
  .device-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .device-title { font-weight: 700; font-size: 1.05rem; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 12px; }
  .led { background: #131722; border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
  .led-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
  .led-name { font-weight: 600; }
  .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 8px; }
  .row label { font-size: 0.82rem; color: var(--muted); }
  input[type="color"] { width: 44px; height: 28px; border: none; background: transparent; cursor: pointer; }
  input[type="range"] { flex: 1; accent-color: var(--accent); }
  .status { font-size: 0.85rem; color: var(--muted); margin-bottom: 12px; }
  .err { color: #ff6b7a; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>MSI Mystic Light Bridge</h1>
      <div id="meta" class="status">Loading hardware status...</div>
    </div>
    <div class="controls">
      <input id="token" type="password" placeholder="API token (if set)" style="width:165px" />
      <button onclick="refreshHardware()">Rescan</button>
      <button class="primary" onclick="loadState()">Reload</button>
    </div>
  </header>
  <div id="error" class="status err"></div>
  <div id="devices"></div>
  <div id="settings"></div>
</div>
<script>
const tokenInput = document.getElementById('token');
tokenInput.value = localStorage.getItem('msi_bridge_token') || '';
tokenInput.addEventListener('change', () => localStorage.setItem('msi_bridge_token', tokenInput.value));

function headers() {
  const h = { 'Content-Type': 'application/json' };
  const t = tokenInput.value.trim();
  if (t) h['Authorization'] = 'Bearer ' + t;
  return h;
}
function rgbToHex(rgb) {
  return '#' + rgb.map(v => Math.max(0, Math.min(255, v)).toString(16).padStart(2, '0')).join('');
}
function hexToRgb(hex) {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { ...headers(), ...(opts.headers || {}) } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}
async function updateLed(devId, idx, body) {
  document.getElementById('error').textContent = '';
  try {
    await api(`/api/devices/${encodeURIComponent(devId)}/leds/${idx}`, {
      method: 'POST', body: JSON.stringify(body)
    });
    await loadState();
  } catch (e) {
    document.getElementById('error').textContent = e.message;
  }
}
async function setAll(devId, body) {
  document.getElementById('error').textContent = '';
  try {
    await api(`/api/devices/${encodeURIComponent(devId)}/all`, {
      method: 'POST', body: JSON.stringify(body)
    });
    await loadState();
  } catch (e) {
    document.getElementById('error').textContent = e.message;
  }
}
async function toggleSetting(key, value) {
  document.getElementById('error').textContent = '';
  try {
    await api(`/api/settings/${encodeURIComponent(key)}`, {
      method: 'POST', body: JSON.stringify({ value })
    });
    await loadState();
  } catch (e) {
    document.getElementById('error').textContent = e.message;
  }
}
async function refreshHardware() {
  document.getElementById('error').textContent = '';
  try {
    const state = await api('/api/refresh', { method: 'POST' });
    render(state);
  } catch (e) {
    document.getElementById('error').textContent = e.message;
  }
}
async function loadState() {
  document.getElementById('error').textContent = '';
  try {
    const state = await api('/api/state');
    render(state);
  } catch (e) {
    document.getElementById('error').textContent = e.message;
  }
}
function render(state) {
  document.getElementById('meta').textContent =
    `Host: ${state.hostname} | Board: ${state.board_model} | Backend: ${state.backend} | Bridge v${state.bridge_version}`;
  const container = document.getElementById('devices');
  container.innerHTML = '';
  for (const dev of state.devices || []) {
    const el = document.createElement('div');
    el.className = 'device';
    el.innerHTML = `
      <div class="device-head">
        <div>
          <span class="device-title">${dev.name}</span>
          <span class="badge">${dev.id} · ${dev.led_count} zones</span>
        </div>
        <div class="controls">
          <button onclick="setAll('${dev.id}', {state:'on'})">All On</button>
          <button onclick="setAll('${dev.id}', {state:'off'})">All Off</button>
        </div>
      </div>
      <div class="grid"></div>
    `;
    const grid = el.querySelector('.grid');
    for (const led of dev.leds) {
      const card = document.createElement('div');
      card.className = 'led';
      const styleOptions = (led.styles || []).map(
        s => `<option value="${s}" ${s === led.style ? 'selected' : ''}>${s}</option>`
      ).join('');
      const brightRow = led.max_brightness > 0 ? `
        <div class="row">
          <label>Brightness (${led.brightness ?? 0}/${led.max_brightness})</label>
          <input type="range" min="0" max="${led.max_brightness}" value="${led.brightness ?? led.max_brightness}"
                 onchange="updateLed('${dev.id}', ${led.index}, {brightness: Number(this.value)})" />
        </div>` : '';
      const speedRow = led.max_speed > 0 ? `
        <div class="row">
          <label>Speed (${led.speed ?? 0}/${led.max_speed})</label>
          <input type="range" min="0" max="${led.max_speed}" value="${led.speed ?? 0}"
                 onchange="updateLed('${dev.id}', ${led.index}, {speed: Number(this.value)})" />
        </div>` : '';
      card.innerHTML = `
        <div class="led-head">
          <span class="led-name">${led.name}</span>
          <button class="${led.is_on ? 'primary' : ''}"
                  onclick="updateLed('${dev.id}', ${led.index}, {state: '${led.is_on ? 'off' : 'on'}'})">
            ${led.is_on ? 'ON' : 'OFF'}
          </button>
        </div>
        <div class="row">
          <label>Color</label>
          <input type="color" value="${rgbToHex(led.rgb)}"
                 onchange="updateLed('${dev.id}', ${led.index}, {state:'on', rgb: hexToRgb(this.value)})" />
        </div>
        <div class="row">
          <label>Style</label>
          <select onchange="updateLed('${dev.id}', ${led.index}, {style: this.value})">
            ${styleOptions || `<option>${led.style}</option>`}
          </select>
        </div>
        ${brightRow}
        ${speedRow}
      `;
      grid.appendChild(card);
    }
    container.appendChild(el);
  }

  const settingsWrap = document.getElementById('settings');
  const settings = state.settings || [];
  settingsWrap.innerHTML = '';
  if (settings.length > 0) {
    const box = document.createElement('div');
    box.className = 'device';
    box.innerHTML = `
      <div class="device-head">
        <div>
          <span class="device-title">Mystic Light &amp; Power Settings</span>
          <span class="badge">${settings.length} toggles</span>
        </div>
      </div>
      <div class="grid"></div>
    `;
    const sgrid = box.querySelector('.grid');
    for (const s of settings) {
      const card = document.createElement('div');
      card.className = 'led';
      const roNote = s.writable ? '' : ' <span class="badge">Admin required to change</span>';
      card.innerHTML = `
        <div class="led-head">
          <span class="led-name">${s.name}</span>
          <button class="${s.value ? 'primary' : ''}" ${s.writable ? '' : 'disabled'}
                  onclick="toggleSetting('${s.key}', ${!s.value})">
            ${s.value ? 'ON' : 'OFF'}
          </button>
        </div>
        <div class="status" style="margin:0">${s.description}${roNote}</div>
      `;
      sgrid.appendChild(card);
    }
    settingsWrap.appendChild(box);
  }
}
loadState();
</script>
</body>
</html>
"""


class MysticLightHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server holding the active backend, settings, and API key list."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        backend: MysticLightBackend,
        token: str | None = None,
        tokens: list[str] | None = None,
        settings_manager: BaseSettingsManager | None = None,
        exposure_options: dict[str, Any] | None = None,
    ) -> None:
        self.backend = backend
        merged_tokens: list[str] = []
        if tokens:
            merged_tokens.extend(t for t in tokens if t)
        if token and token not in merged_tokens:
            merged_tokens.append(token)
        self.tokens: list[str] = merged_tokens
        if settings_manager is not None:
            self.settings_manager = settings_manager
        elif backend.backend_name == "mock":
            self.settings_manager = InMemorySettingsManager()
        else:
            self.settings_manager = WindowsMsiSettingsManager()
        self._exposure: dict[str, Any] = self._normalize_exposure(exposure_options)
        self._last_commands: dict[tuple[str, int], dict[str, Any]] = {}
        self._last_all_command: tuple[str | None, dict[str, Any]] | None = None
        super().__init__(server_address, MysticLightRequestHandler)

    @staticmethod
    def _normalize_exposure(opts: dict[str, Any] | None) -> dict[str, Any]:
        raw = opts or {}
        mode = str(raw.get("ha_exposure_mode", "all")).strip().lower()
        if mode not in ("all", "all_sync_only", "group_only", "custom"):
            mode = "all"
        hidden = {str(z).strip() for z in (raw.get("hidden_zones") or []) if str(z).strip()}
        return {
            "ha_exposure_mode": mode,
            "hidden_zones": hidden,
            "expose_speed_controls": bool(raw.get("expose_speed_controls", True)),
            "expose_msi_settings": bool(raw.get("expose_msi_settings", True)),
            "expose_diagnostics": bool(raw.get("expose_diagnostics", True)),
            "all_sync_name": str(raw.get("all_sync_name") or "All Sync").strip() or "All Sync",
        }

    def set_exposure_options(self, opts: dict[str, Any] | None) -> None:
        """Hot-update Home Assistant entity filtering options without restarting HTTP server."""
        self._exposure = self._normalize_exposure(opts)

    @staticmethod
    def is_all_sync_led(device_id: str, led: dict[str, Any]) -> bool:
        name = str(led.get("name") or "").strip().lower()
        idx = int(led.get("index", -1))
        if device_id == "MSI_MB":
            return idx == 17 or name in ("all sync", "select all")
        return False

    @staticmethod
    def is_group_led(device_id: str, led: dict[str, Any]) -> bool:
        name = str(led.get("name") or "").strip().lower()
        idx = int(led.get("index", -1))
        if device_id == "MSI_MB":
            return idx == 17 or name in ("all sync", "select all")
        if device_id == "ENE_DRAM":
            return idx == 0 or name == "all ram"
        return idx == 0 or "all" in name

    def format_led_dict(self, device_id: str, led_dict: dict[str, Any]) -> dict[str, Any]:
        """Apply custom All Sync name and speed-control exposure settings to one LED dict."""
        out = dict(led_dict)
        if self.is_all_sync_led(device_id, out):
            custom_name = self._exposure.get("all_sync_name")
            if custom_name:
                out["name"] = custom_name
        if not self._exposure.get("expose_speed_controls", True):
            out["max_speed"] = 0
        return out

    def filter_devices(self, devices: list[Any]) -> list[dict[str, Any]]:
        """Filter and format device/LED list according to active Home Assistant exposure settings."""
        mode = self._exposure.get("ha_exposure_mode", "all")
        hidden: set[str] = self._exposure.get("hidden_zones", set())

        raw_devs = [dev.to_dict() for dev in devices]

        if mode == "all_sync_only":
            # Prefer MSI_MB All Sync; fallback to first device's primary/all LED
            mb_dev = next((d for d in raw_devs if d.get("id") == "MSI_MB"), None)
            if mb_dev is not None:
                leds = mb_dev.get("leds") or []
                picked = [l for l in leds if self.is_all_sync_led("MSI_MB", l)]
                if not picked and leds:
                    picked = [leds[0]]
                if picked:
                    out_dev = dict(mb_dev)
                    out_dev["leds"] = [self.format_led_dict("MSI_MB", picked[0])]
                    return [out_dev]
            if raw_devs:
                first = dict(raw_devs[0])
                leds = first.get("leds") or []
                if leds:
                    dev_id = str(first.get("id") or "")
                    first["leds"] = [self.format_led_dict(dev_id, leds[0])]
                    return [first]
            return []

        result: list[dict[str, Any]] = []
        for dev in raw_devs:
            dev_id = str(dev.get("id") or "")
            leds = dev.get("leds") or []
            if mode == "group_only":
                kept = [l for l in leds if self.is_group_led(dev_id, l)]
                if not kept and leds:
                    kept = [leds[0]]
            elif mode == "custom":
                kept = [l for l in leds if f"{dev_id}:{l.get('index')}" not in hidden]
            else:
                kept = list(leds)

            if not kept:
                continue
            out_dev = dict(dev)
            out_dev["leds"] = [self.format_led_dict(dev_id, l) for l in kept]
            result.append(out_dev)
        return result

    @property
    def token(self) -> str | None:
        """Primary token (backwards-compatible property)."""
        return self.tokens[0] if self.tokens else None

    def set_tokens(self, tokens: list[str]) -> None:
        """Hot-update accepted API keys without restarting the HTTP server."""
        self.tokens = [t for t in tokens if t]

    def record_led_command(self, device_id: str, led_index: int, kwargs: dict[str, Any]) -> None:
        self._last_all_command = None
        existing = self._last_commands.get((device_id, led_index), {})
        merged = dict(existing)
        merged.update(kwargs)
        self._last_commands[(device_id, led_index)] = merged
        if "rgb" in kwargs and led_index in (0, 17):
            self.settings_manager.sync_all_sync_color(kwargs["rgb"])

    def record_all_command(self, device_id: str | None, kwargs: dict[str, Any]) -> None:
        self._last_commands.clear()
        self._last_all_command = (device_id, dict(kwargs))
        if "rgb" in kwargs:
            self.settings_manager.sync_all_sync_color(kwargs["rgb"])

    def reapply_last_state(self) -> None:
        """Re-apply the last Home Assistant lighting command (called on Windows wake)."""
        if not self.settings_manager.get_bridge_flag("restore_on_wake", True):
            return
        try:
            if self._last_all_command is not None:
                dev_id, kwargs = self._last_all_command
                _LOGGER.info("Re-applying last All-Sync state after wake: %s", kwargs)
                self.backend.set_all(dev_id, **kwargs)
            elif self._last_commands:
                _LOGGER.info(
                    "Re-applying %d zone command(s) after wake", len(self._last_commands)
                )
                for (dev_id, led_idx), kwargs in list(self._last_commands.items()):
                    self.backend.set_led(dev_id, led_idx, **kwargs)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not re-apply lighting state after wake: %s", err)


class MysticLightRequestHandler(BaseHTTPRequestHandler):
    """REST API and web dashboard handler."""

    server: MysticLightHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _LOGGER.debug("%s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected_tokens = list(self.server.tokens)
        if not expected_tokens:
            return True
        auth_header = self.headers.get("Authorization", "")
        api_key = self.headers.get("X-API-Key", "")
        candidate = ""
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip()
        elif api_key:
            candidate = api_key.strip()
        if candidate and any(secrets.compare_digest(candidate, tok) for tok in expected_tokens):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid or missing API token"})
        return False

    def _read_json_body(self) -> dict[str, Any]:
        length_str = self.headers.get("Content-Length", "0")
        try:
            length = int(length_str)
        except ValueError as err:
            raise ValueError("Invalid Content-Length") from err
        if length == 0:
            return {}
        if length > 1024 * 64:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _state_payload(self, devices: list[Any]) -> dict[str, Any]:
        backend = self.server.backend
        exp = self.server._exposure
        settings = (
            self.server.settings_manager.get_settings()
            if exp.get("expose_msi_settings", True)
            else []
        )
        return {
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "backend": backend.backend_name,
            "hostname": backend.hostname,
            "board_model": backend.board_model,
            "unique_id": backend.unique_id,
            "exposure_mode": exp.get("ha_exposure_mode", "all"),
            "expose_diagnostics": bool(exp.get("expose_diagnostics", True)),
            "devices": self.server.filter_devices(devices),
            "settings": settings,
        }

    def _parse_update_kwargs(self, body: dict[str, Any]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if "state" in body and body["state"] is not None:
            st = str(body["state"]).strip().lower()
            if st not in ("on", "off"):
                raise ValueError("state must be 'on' or 'off'")
            kwargs["state"] = st
        if "rgb" in body and body["rgb"] is not None:
            kwargs["rgb"] = normalize_rgb(body["rgb"])
        if "style" in body and body["style"] is not None:
            kwargs["style"] = str(body["style"])
        if "brightness" in body and body["brightness"] is not None:
            kwargs["brightness"] = int(body["brightness"])
        if "brightness_pct" in body and body["brightness_pct"] is not None:
            kwargs["brightness_pct"] = float(body["brightness_pct"])
        if "speed" in body and body["speed"] is not None:
            kwargs["speed"] = int(body["speed"])
        return kwargs

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        backend = self.server.backend

        if path == "/":
            self._send_html(DASHBOARD_HTML)
            return

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": BRIDGE_VERSION,
                    "backend": backend.backend_name,
                    "hostname": backend.hostname,
                    "board_model": backend.board_model,
                    "unique_id": backend.unique_id,
                    "auth_required": bool(self.server.tokens),
                },
            )
            return

        if not self._check_auth():
            return

        try:
            if path == "/api/state":
                devices = backend.get_devices()
                self._send_json(HTTPStatus.OK, self._state_payload(devices))
                return

            if path == "/api/devices":
                devices = backend.get_devices()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "devices": self.server.filter_devices(devices)},
                )
                return

            if path == "/api/settings":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "msi_center_available": self.server.settings_manager.is_msi_center_available(),
                        "msi_center_writable": self.server.settings_manager.is_msi_center_writable(),
                        "settings": self.server.settings_manager.get_settings(),
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})
        except BackendError as err:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(err)})
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Unhandled error in GET %s", path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(err)})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_auth():
            return

        path = urlparse(self.path).path.rstrip("/")
        parts = [unquote(p) for p in path.split("/") if p]
        backend = self.server.backend

        try:
            body = self._read_json_body()

            # POST /api/refresh
            if parts == ["api", "refresh"]:
                devices = backend.refresh()
                self._send_json(HTTPStatus.OK, self._state_payload(devices))
                return

            # POST /api/settings/<key>
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "settings":
                setting_key = parts[2]
                if "value" not in body or not isinstance(body["value"], bool):
                    raise ValueError("Body must contain boolean 'value' (true or false)")
                reload_service = bool(body.get("reload_service", False))
                updated = self.server.settings_manager.set_setting(
                    setting_key, body["value"], reload_service=reload_service
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "setting": updated})
                return

            # POST /api/all
            if parts == ["api", "all"]:
                kwargs = self._parse_update_kwargs(body)
                devices = backend.set_all(None, **kwargs)
                self.server.record_all_command(None, kwargs)
                self._send_json(HTTPStatus.OK, self._state_payload(devices))
                return

            # POST /api/devices/<device_id>/all
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "devices" and parts[3] == "all":
                device_id = parts[2]
                kwargs = self._parse_update_kwargs(body)
                devices = backend.set_all(device_id, **kwargs)
                self.server.record_all_command(device_id, kwargs)
                self._send_json(HTTPStatus.OK, self._state_payload(devices))
                return

            # POST /api/devices/<device_id>/leds/<led_index>
            if (
                len(parts) == 5
                and parts[0] == "api"
                and parts[1] == "devices"
                and parts[3] == "leds"
            ):
                device_id = parts[2]
                try:
                    led_index = int(parts[4])
                except ValueError as err:
                    raise ValueError("led_index must be an integer") from err
                kwargs = self._parse_update_kwargs(body)
                led = backend.set_led(device_id, led_index, **kwargs)
                self.server.record_led_command(device_id, led_index, kwargs)
                raw_led = led.to_dict()
                formatted_led = self.server.format_led_dict(device_id, raw_led)
                resp_payload: dict[str, Any] = {"ok": True, "led": formatted_led}
                # Return the full filtered device list on group/sync zones (All Sync, All RAM)
                # so Home Assistant updates every synced entity in one instant round-trip.
                if self.server.is_group_led(device_id, raw_led):
                    resp_payload["devices"] = self.server.filter_devices(backend.get_devices())
                self._send_json(HTTPStatus.OK, resp_payload)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})
        except SettingsPermissionError as err:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(err)})
        except ValueError as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
        except KeyError as err:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(err)})
        except BackendError as err:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(err)})
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Unhandled error in POST %s", path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(err)})
