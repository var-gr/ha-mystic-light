"""Persistent JSON configuration and multi-API-key management for the bridge."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import secrets
import sys
from typing import Any

_LOGGER = logging.getLogger(__name__)

APP_NAME = "MSI-Mystic-Light-Bridge"
SERVICE_NAME = "MSIMysticLightBridge"
SERVICE_DISPLAY_NAME = "MSI Mystic Light Home Assistant Bridge"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "MSIMysticLightBridge"


def service_config_path() -> Path:
    """Return the machine-wide ProgramData config path shared by the Windows Service."""
    if sys.platform == "win32":
        base = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
        return Path(base) / APP_NAME / "config.json"
    return Path("/etc/msi-mystic-light-bridge/config.json")


def user_config_path() -> Path:
    """Return the per-user configuration file path."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "msi-mystic-light-bridge" / "config.json"


def default_config_path(for_service: bool = False) -> Path:
    """Return the active config path (prefers ProgramData when the service config exists)."""
    svc_path = service_config_path()
    if for_service or svc_path.is_file():
        return svc_path
    return user_config_path()


def generate_api_key() -> str:
    """Generate a high-entropy URL-safe API key."""
    return f"mlk_{secrets.token_urlsafe(32)}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


@dataclass
class ApiKeyEntry:
    """Named API key entry."""

    id: str
    name: str
    key: str
    created_at: str = field(default_factory=_utc_now_iso)

    @classmethod
    def create(cls, name: str) -> ApiKeyEntry:
        clean = name.strip() or "API Key"
        return cls(
            id=secrets.token_hex(6),
            name=clean,
            key=generate_api_key(),
            created_at=_utc_now_iso(),
        )


@dataclass
class BridgeConfig:
    """Full persistent configuration for the MSI Mystic Light Bridge tray app."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 7420
    backend: str = "auto"
    require_auth: bool = True
    api_keys: list[ApiKeyEntry] = field(default_factory=list)
    restore_on_wake: bool = True
    sync_ram_with_motherboard: bool = True
    hid_persist_flash: bool = False
    zeroconf: bool = True
    openrgb_host: str = "127.0.0.1"
    openrgb_port: int = 6742
    openrgb_only_msi: bool = False
    start_with_windows: bool = False
    control_port: int = 7421
    control_token: str = field(default_factory=lambda: f"ctl_{secrets.token_urlsafe(24)}")
    # Home Assistant entity exposure & naming customization
    ha_exposure_mode: str = "all"  # "all", "all_sync_only", "group_only", "custom"
    hidden_zones: list[str] = field(default_factory=list)  # ["MSI_MB:9", "ENE_DRAM:1", ...]
    expose_speed_controls: bool = True
    expose_msi_settings: bool = True
    expose_diagnostics: bool = True
    all_sync_name: str = "All Sync"
    # Lighting behavior & hardware tuning
    turn_off_on_screen_off: bool = True
    turn_off_on_shutdown: bool = False
    ram_brightness_scale: int = 100  # 10..100 %
    startup_action: str = "keep"  # "keep", "restore_last", "off", "color"
    startup_color: list[int] = field(default_factory=lambda: [255, 110, 84])
    startup_brightness_pct: int = 100  # 10..100 %
    log_level: str = "INFO"  # "INFO", "DEBUG"

    def active_tokens(self) -> list[str]:
        """Return valid API keys if auth is enabled, else empty list."""
        if not self.require_auth:
            return []
        return [entry.key for entry in self.api_keys if entry.key]

    def primary_api_key(self) -> str | None:
        return self.api_keys[0].key if self.api_keys else None

    def add_api_key(self, name: str) -> ApiKeyEntry:
        entry = ApiKeyEntry.create(name)
        self.api_keys.append(entry)
        return entry

    def revoke_api_key(self, key_id: str) -> bool:
        before = len(self.api_keys)
        self.api_keys = [k for k in self.api_keys if k.id != key_id]
        return len(self.api_keys) < before

    def rotate_api_key(self, key_id: str) -> ApiKeyEntry | None:
        for entry in self.api_keys:
            if entry.id == key_id:
                entry.key = generate_api_key()
                entry.created_at = _utc_now_iso()
                return entry
        return None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["api_keys"] = [asdict(k) for k in self.api_keys]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BridgeConfig:
        raw_keys = data.get("api_keys") or []
        keys: list[ApiKeyEntry] = []
        for item in raw_keys:
            if isinstance(item, dict) and item.get("key"):
                keys.append(
                    ApiKeyEntry(
                        id=str(item.get("id") or secrets.token_hex(6)),
                        name=str(item.get("name") or "API Key"),
                        key=str(item["key"]),
                        created_at=str(item.get("created_at") or _utc_now_iso()),
                    )
                )
        raw_mode = str(data.get("ha_exposure_mode", "all")).strip().lower()
        if raw_mode not in ("all", "all_sync_only", "group_only", "custom"):
            raw_mode = "all"

        raw_hidden = data.get("hidden_zones") or []
        hidden_zones = [str(z).strip() for z in raw_hidden if str(z).strip()]

        raw_startup_action = str(data.get("startup_action", "keep")).strip().lower()
        if raw_startup_action not in ("keep", "restore_last", "off", "color"):
            raw_startup_action = "keep"

        raw_color = data.get("startup_color")
        if isinstance(raw_color, (list, tuple)) and len(raw_color) == 3:
            try:
                startup_color = [max(0, min(255, int(c))) for c in raw_color]
            except (TypeError, ValueError):
                startup_color = [255, 110, 84]
        else:
            startup_color = [255, 110, 84]

        try:
            ram_scale = max(10, min(100, int(data.get("ram_brightness_scale", 100))))
        except (TypeError, ValueError):
            ram_scale = 100

        try:
            startup_bright = max(10, min(100, int(data.get("startup_brightness_pct", 100))))
        except (TypeError, ValueError):
            startup_bright = 100

        raw_log_level = str(data.get("log_level", "INFO")).strip().upper()
        if raw_log_level not in ("INFO", "DEBUG", "WARNING"):
            raw_log_level = "INFO"

        return cls(
            enabled=bool(data.get("enabled", True)),
            host=str(data.get("host", "0.0.0.0")),
            port=int(data.get("port", 7420)),
            backend=str(data.get("backend", "auto")),
            require_auth=bool(data.get("require_auth", True)),
            api_keys=keys,
            restore_on_wake=bool(data.get("restore_on_wake", True)),
            sync_ram_with_motherboard=bool(data.get("sync_ram_with_motherboard", True)),
            hid_persist_flash=bool(data.get("hid_persist_flash", False)),
            zeroconf=bool(data.get("zeroconf", True)),
            openrgb_host=str(data.get("openrgb_host", "127.0.0.1")),
            openrgb_port=int(data.get("openrgb_port", 6742)),
            openrgb_only_msi=bool(data.get("openrgb_only_msi", False)),
            start_with_windows=bool(data.get("start_with_windows", False)),
            control_port=int(data.get("control_port", 7421)),
            control_token=str(data.get("control_token") or f"ctl_{secrets.token_urlsafe(24)}"),
            ha_exposure_mode=raw_mode,
            hidden_zones=hidden_zones,
            expose_speed_controls=bool(data.get("expose_speed_controls", True)),
            expose_msi_settings=bool(data.get("expose_msi_settings", True)),
            expose_diagnostics=bool(data.get("expose_diagnostics", True)),
            all_sync_name=str(data.get("all_sync_name") or "All Sync").strip() or "All Sync",
            turn_off_on_screen_off=bool(data.get("turn_off_on_screen_off", True)),
            turn_off_on_shutdown=bool(data.get("turn_off_on_shutdown", False)),
            ram_brightness_scale=ram_scale,
            startup_action=raw_startup_action,
            startup_color=startup_color,
            startup_brightness_pct=startup_bright,
            log_level=raw_log_level,
        )


def load_config(path: Path | None = None, *, for_service: bool = False) -> BridgeConfig:
    """Load config from disk, auto-creating a default config + API key on first run."""
    cfg_path = path or default_config_path(for_service=for_service)
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cfg = BridgeConfig.from_dict(raw)
                needs_save = False
                if cfg.require_auth and not cfg.api_keys:
                    cfg.add_api_key("Home Assistant")
                    needs_save = True
                if not raw.get("control_token"):
                    needs_save = True
                if needs_save:
                    try:
                        save_config(cfg, cfg_path)
                    except OSError:
                        pass
                return cfg
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to read %s (%s); creating fresh config", cfg_path, err)

    cfg = BridgeConfig()
    cfg.add_api_key("Home Assistant")
    try:
        save_config(cfg, cfg_path)
    except OSError as err:
        _LOGGER.warning("Could not write initial config to %s: %s", cfg_path, err)
    return cfg


def save_config(cfg: BridgeConfig, path: Path | None = None, *, for_service: bool = False) -> Path:
    """Atomically save config to disk."""
    cfg_path = path or default_config_path(for_service=for_service)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cfg.to_dict(), indent=2), encoding="utf-8")
    tmp_path.replace(cfg_path)
    return cfg_path


def get_startup_command() -> str:
    """Return the command line to register in HKCU Run for Start with Windows."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    tray_script = Path(__file__).resolve().parent / "tray_app.py"
    python_exe = Path(sys.executable)
    pythonw = python_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.is_file() else python_exe
    return f'"{exe}" "{tray_script}"'


def is_start_with_windows_enabled() -> bool:
    """Check if the per-user Windows Run entry exists."""
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as k:
            winreg.QueryValueEx(k, RUN_REG_VALUE)
            return True
    except OSError:
        return False


def set_start_with_windows(enabled: bool) -> None:
    """Add or remove the per-user Windows Run startup entry."""
    if sys.platform != "win32":
        return
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        RUN_REG_PATH,
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_READ,
    ) as k:
        if enabled:
            winreg.SetValueEx(k, RUN_REG_VALUE, 0, winreg.REG_SZ, get_startup_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_REG_VALUE)
            except FileNotFoundError:
                pass
