"""Native Windows Service host & localhost-only Service Control API.

Runs the MSI Mystic Light Bridge as a true LocalSystem Windows Service with
ZERO third-party dependencies (pure advapi32.dll ctypes), so:
  - No Administrator / UAC prompts are ever needed during daily use.
  - Official MSI Mystic Light SDK works with full Motherboard + DDR5 RAM access.
  - Built-in MSI Center HKLM settings (LED Power Saving Mode, SW_KEEP, etc.)
    are directly writable from Home Assistant AND the non-admin System Tray app.
  - The non-admin System Tray app talks to this service over a strictly
    loopback-only (127.0.0.1) control API authenticated with `control_token`.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import secrets
import sys
import threading
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import unquote, urlparse
import uuid

from config import BridgeConfig, SERVICE_NAME, load_config, save_config, service_config_path
from models import BackendError, normalize_rgb
from msi_settings import (
    DEVICE_NOTIFY_SERVICE_HANDLE,
    DisplayStateTracker,
    GUID_CONSOLE_DISPLAY_STATE_STR,
    GUID_MONITOR_POWER_ON_STR,
    PBT_APMRESUMEAUTOMATIC,
    PBT_APMRESUMESUSPEND,
    PBT_APMSUSPEND,
    PBT_POWERSETTINGCHANGE,
    SettingsPermissionError,
    parse_display_state_from_ptr,
)

_LOGGER = logging.getLogger("msi_service")


# ---------------------------------------------------------------------------
# Localhost-Only Service Control HTTP Server (127.0.0.1:<control_port>)
# ---------------------------------------------------------------------------


class ServiceControlServer(ThreadingHTTPServer):
    """Loopback-only HTTP server allowing the non-admin Tray UI to control the service."""

    allow_reuse_address = True

    def __init__(self, port: int, controller: Any) -> None:
        self.controller = controller
        super().__init__(("127.0.0.1", port), _ServiceControlHandler)


class _ServiceControlHandler(BaseHTTPRequestHandler):
    server: ServiceControlServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _LOGGER.debug("control %s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _check_control_auth(self) -> bool:
        expected = self.server.controller.config.control_token
        auth = self.headers.get("Authorization", "")
        candidate = auth[7:].strip() if auth.startswith("Bearer ") else self.headers.get("X-Control-Token", "").strip()
        if candidate and secrets.compare_digest(candidate, expected):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid service control token"})
        return False

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _status_payload(self) -> dict[str, Any]:
        ctrl = self.server.controller
        mgr = ctrl.settings_manager
        return {
            "ok": True,
            "is_service": True,
            "running": ctrl.is_running,
            "enabled": ctrl.config.enabled,
            "status_summary": ctrl.status_summary,
            "backend": ctrl.backend.backend_name if ctrl.backend else None,
            "board_model": ctrl.backend.board_model if ctrl.backend else None,
            "devices": [d.to_dict() for d in ctrl.backend.get_devices()] if ctrl.backend else [],
            "last_error": ctrl.last_error,
            "config": ctrl.config.to_dict(),
            "msi_center_available": mgr.is_msi_center_available(),
            "msi_center_writable": mgr.is_msi_center_writable(),
            "settings": mgr.get_settings(),
        }

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if path == "/control/ping":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": SERVICE_NAME})
            return
        if not self._check_control_auth():
            return
        if path == "/control/status":
            self._send_json(HTTPStatus.OK, self._status_payload())
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown control endpoint: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_control_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        parts = [unquote(p) for p in path.split("/") if p]
        ctrl = self.server.controller

        try:
            body = self._read_json()

            if parts == ["control", "enable"]:
                enabled = bool(body.get("enabled", True))
                ctrl.set_enabled(enabled)
                self._send_json(HTTPStatus.OK, self._status_payload())
                return

            if parts == ["control", "config"]:
                new_cfg = BridgeConfig.from_dict(body.get("config", body))
                # Preserve existing control_token and control_port
                new_cfg.control_token = ctrl.config.control_token
                new_cfg.control_port = ctrl.config.control_port
                restart_needed = (
                    new_cfg.enabled != ctrl.config.enabled
                    or new_cfg.host != ctrl.config.host
                    or new_cfg.port != ctrl.config.port
                    or new_cfg.backend != ctrl.config.backend
                    or new_cfg.hid_persist_flash != ctrl.config.hid_persist_flash
                    or new_cfg.zeroconf != ctrl.config.zeroconf
                    or new_cfg.openrgb_host != ctrl.config.openrgb_host
                    or new_cfg.openrgb_port != ctrl.config.openrgb_port
                    or new_cfg.openrgb_only_msi != ctrl.config.openrgb_only_msi
                )
                ctrl.config = new_cfg
                ctrl.settings_manager.set_setting(
                    "turn_off_on_screen_off", new_cfg.turn_off_on_screen_off
                )
                ctrl.settings_manager.set_setting("restore_on_wake", new_cfg.restore_on_wake)
                ctrl.settings_manager.set_setting(
                    "sync_ram_with_motherboard", new_cfg.sync_ram_with_motherboard
                )
                save_config(new_cfg, ctrl.config_path)
                if restart_needed:
                    if new_cfg.enabled:
                        ctrl.start()
                    else:
                        ctrl.stop()
                else:
                    ctrl.sync_tokens()
                    if hasattr(ctrl, "sync_runtime_options"):
                        ctrl.sync_runtime_options()
                self._send_json(HTTPStatus.OK, self._status_payload())
                return

            if len(parts) == 3 and parts[0] == "control" and parts[1] == "settings":
                key = parts[2]
                if "value" not in body or not isinstance(body["value"], bool):
                    raise ValueError("Boolean 'value' required")
                updated = ctrl.settings_manager.set_setting(
                    key, body["value"], reload_service=bool(body.get("reload_service", False))
                )
                if key == "turn_off_on_screen_off":
                    ctrl.config.turn_off_on_screen_off = body["value"]
                    save_config(ctrl.config, ctrl.config_path)
                elif key == "restore_on_wake":
                    ctrl.config.restore_on_wake = body["value"]
                    save_config(ctrl.config, ctrl.config_path)
                elif key == "sync_ram_with_motherboard":
                    ctrl.config.sync_ram_with_motherboard = body["value"]
                    save_config(ctrl.config, ctrl.config_path)
                self._send_json(HTTPStatus.OK, {"ok": True, "setting": updated})
                return

            if parts == ["control", "quick-color"]:
                state = str(body.get("state", "on"))
                rgb = normalize_rgb(body["rgb"]) if body.get("rgb") is not None else None
                style = str(body["style"]) if body.get("style") is not None else None
                ctrl.quick_set_all(state=state, rgb=rgb, style=style)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown control endpoint: {path}"})
        except SettingsPermissionError as err:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(err)})
        except (ValueError, KeyError) as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
        except BackendError as err:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(err)})
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Unhandled error in service control POST %s", path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(err)})


class ServiceControlClient:
    """HTTP client used by the non-admin System Tray UI to control the Windows Service."""

    def __init__(self, port: int, control_token: str, timeout: float = 4.0) -> None:
        self.port = port
        self.control_token = control_token
        self.timeout = timeout
        self.base_url = f"http://127.0.0.1:{port}"

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.control_token}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib_request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib_request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib_error.HTTPError as err:
            try:
                payload = json.loads(err.read().decode("utf-8"))
                msg = payload.get("error", f"HTTP {err.code}")
            except Exception:
                msg = f"HTTP {err.code}"
            finally:
                err.close()
            if err.code == 403:
                raise SettingsPermissionError(msg) from err
            raise RuntimeError(msg) from err

    def ping(self) -> bool:
        try:
            req = urllib_request.Request(f"{self.base_url}/control/ping", method="GET")
            with urllib_request.urlopen(req, timeout=1.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return bool(data.get("ok"))
        except Exception:
            return False

    def get_status(self) -> dict[str, Any]:
        return self._req("GET", "/control/status")

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        return self._req("POST", "/control/enable", {"enabled": bool(enabled)})

    def push_config(self, cfg: BridgeConfig) -> dict[str, Any]:
        return self._req("POST", "/control/config", {"config": cfg.to_dict()})

    def set_setting(self, key: str, value: bool, reload_service: bool = False) -> dict[str, Any]:
        return self._req(
            "POST",
            f"/control/settings/{key}",
            {"value": bool(value), "reload_service": bool(reload_service)},
        )

    def quick_color(
        self,
        *,
        state: str = "on",
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"state": state}
        if rgb is not None:
            payload["rgb"] = list(rgb)
        if style is not None:
            payload["style"] = style
        self._req("POST", "/control/quick-color", payload)


# ---------------------------------------------------------------------------
# Native Windows SCM Service Dispatcher (advapi32.dll)
# ---------------------------------------------------------------------------

SERVICE_WIN32_OWN_PROCESS = 0x00000010
SERVICE_STOPPED = 0x00000001
SERVICE_START_PENDING = 0x00000002
SERVICE_STOP_PENDING = 0x00000003
SERVICE_RUNNING = 0x00000004
SERVICE_ACCEPT_STOP = 0x00000001
SERVICE_ACCEPT_SHUTDOWN = 0x00000004
SERVICE_ACCEPT_POWEREVENT = 0x00000040
SERVICE_CONTROL_STOP = 0x00000001
SERVICE_CONTROL_INTERROGATE = 0x00000004
SERVICE_CONTROL_SHUTDOWN = 0x00000005
SERVICE_CONTROL_POWEREVENT = 0x0000000D


class _SERVICE_STATUS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", wintypes.DWORD),
        ("dwCurrentState", wintypes.DWORD),
        ("dwControlsAccepted", wintypes.DWORD),
        ("dwWin32ExitCode", wintypes.DWORD),
        ("dwServiceSpecificExitCode", wintypes.DWORD),
        ("dwCheckPoint", wintypes.DWORD),
        ("dwWaitHint", wintypes.DWORD),
    ]


def run_windows_service(
    controller_factory: Any,
    config_path: Path | None = None,
) -> int:
    """Entry point invoked by Windows Service Control Manager (`--service`)."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Service mode is only supported on Windows.")

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    SERVICE_MAIN_PROC = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))
    HANDLER_EX_PROC = ctypes.WINFUNCTYPE(
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID
    )

    class _SERVICE_TABLE_ENTRYW(ctypes.Structure):
        _fields_ = [
            ("lpServiceName", wintypes.LPCWSTR),
            ("lpServiceProc", SERVICE_MAIN_PROC),
        ]

    advapi32.RegisterServiceCtrlHandlerExW.argtypes = [
        wintypes.LPCWSTR, HANDLER_EX_PROC, wintypes.LPVOID
    ]
    advapi32.RegisterServiceCtrlHandlerExW.restype = wintypes.HANDLE
    advapi32.SetServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(_SERVICE_STATUS)]
    advapi32.SetServiceStatus.restype = wintypes.BOOL
    advapi32.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(_SERVICE_TABLE_ENTRYW)]
    advapi32.StartServiceCtrlDispatcherW.restype = wintypes.BOOL
    user32.RegisterPowerSettingNotification.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD
    ]
    user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
    user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
    user32.UnregisterPowerSettingNotification.restype = wintypes.BOOL

    stop_event = threading.Event()
    shutdown_flag = [False]
    status_handle_ref: list[int] = [0]
    controller_ref: list[Any] = [None]
    display_tracker = DisplayStateTracker()

    def set_status(state: int, exit_code: int = 0, wait_hint: int = 0) -> None:
        if not status_handle_ref[0]:
            return
        st = _SERVICE_STATUS()
        st.dwServiceType = SERVICE_WIN32_OWN_PROCESS
        st.dwCurrentState = state
        st.dwControlsAccepted = (
            (SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN | SERVICE_ACCEPT_POWEREVENT)
            if state == SERVICE_RUNNING
            else 0
        )
        st.dwWin32ExitCode = exit_code
        st.dwWaitHint = wait_hint
        advapi32.SetServiceStatus(status_handle_ref[0], ctypes.byref(st))

    def dispatch_power(method_name: str) -> None:
        ctrl = controller_ref[0]
        fn = getattr(ctrl, method_name, None) if ctrl is not None else None
        if fn is None:
            return

        def _worker() -> None:
            try:
                fn()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Service power handler %s failed: %s", method_name, err)

        threading.Thread(target=_worker, name=f"msi-svc-{method_name}", daemon=True).start()

    @HANDLER_EX_PROC
    def ctrl_handler(control: int, event_type: int, event_data: int, _ctx: int) -> int:
        if control in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
            _LOGGER.info("Windows Service received stop/shutdown control (%d)", control)
            if control == SERVICE_CONTROL_SHUTDOWN:
                shutdown_flag[0] = True
            set_status(SERVICE_STOP_PENDING, wait_hint=5000)
            stop_event.set()
            return 0
        if control == SERVICE_CONTROL_POWEREVENT:
            if event_type == PBT_POWERSETTINGCHANGE and event_data:
                state = parse_display_state_from_ptr(int(event_data))
                if state is not None:
                    transition = display_tracker.update(state)
                    if transition == "off":
                        _LOGGER.info("Service power event: Display OFF (state=0)")
                        dispatch_power("handle_display_off")
                    elif transition == "on":
                        _LOGGER.info("Service power event: Display ON (state=1)")
                        dispatch_power("handle_display_on")
            elif event_type == PBT_APMSUSPEND:
                _LOGGER.info("Service power event: System SUSPEND (PBT_APMSUSPEND)")
                dispatch_power("handle_system_suspend")
            elif event_type in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC):
                _LOGGER.info("Service power event: System RESUME (event=0x%X)", event_type)
                dispatch_power("handle_system_resume")
            return 0
        if control == SERVICE_CONTROL_INTERROGATE:
            return 0
        return 0

    @SERVICE_MAIN_PROC
    def service_main(_argc: int, _argv: Any) -> None:
        handle = advapi32.RegisterServiceCtrlHandlerExW(SERVICE_NAME, ctrl_handler, None)
        if not handle:
            _LOGGER.error("RegisterServiceCtrlHandlerExW failed: %d", ctypes.get_last_error())
            return
        status_handle_ref[0] = int(handle)
        set_status(SERVICE_START_PENDING, wait_hint=10000)

        cfg_file = config_path or service_config_path()
        cfg = load_config(cfg_file, for_service=True)
        controller = controller_factory(cfg, cfg_file)
        controller_ref[0] = controller
        control_server: ServiceControlServer | None = None
        control_thread: threading.Thread | None = None
        power_notif_handles: list[int] = []

        try:
            # Register native SCM display-power notifications (works reliably in Session 0!)
            for g_str in (GUID_CONSOLE_DISPLAY_STATE_STR, GUID_MONITOR_POWER_ON_STR):
                g_buf = ctypes.create_string_buffer(uuid.UUID(g_str).bytes_le, 16)
                h_notif = user32.RegisterPowerSettingNotification(
                    handle, ctypes.byref(g_buf), DEVICE_NOTIFY_SERVICE_HANDLE
                )
                if h_notif:
                    power_notif_handles.append(int(h_notif))
                else:
                    _LOGGER.warning(
                        "RegisterPowerSettingNotification(%s) failed (WinError %d)",
                        g_str,
                        ctypes.get_last_error(),
                    )
            if power_notif_handles:
                _LOGGER.info(
                    "Registered %d native SCM display power notification(s)",
                    len(power_notif_handles),
                )

            control_server = ServiceControlServer(cfg.control_port, controller)
            control_thread = threading.Thread(
                target=control_server.serve_forever,
                kwargs={"poll_interval": 0.4},
                name="msi-service-control",
                daemon=True,
            )
            control_thread.start()
            _LOGGER.info("Service control API listening on 127.0.0.1:%d", cfg.control_port)

            if cfg.enabled:
                controller.start()

            set_status(SERVICE_RUNNING)
            _LOGGER.info("Windows Service %s is RUNNING", SERVICE_NAME)

            while not stop_event.is_set():
                stop_event.wait(1.0)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Fatal error inside Windows Service")
            set_status(SERVICE_STOPPED, exit_code=1)
            return
        finally:
            for h_notif in power_notif_handles:
                try:
                    user32.UnregisterPowerSettingNotification(h_notif)
                except Exception:
                    pass
            if shutdown_flag[0] and getattr(controller.config, "turn_off_on_shutdown", False):
                try:
                    _LOGGER.info("Turning off LEDs on Windows shutdown (turn_off_on_shutdown=True)")
                    controller.quick_set_all(state="off")
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Failed to turn off LEDs on shutdown: %s", err)
            controller.stop()
            if control_server is not None:
                try:
                    control_server.shutdown()
                    control_server.server_close()
                except Exception:
                    pass
            if control_thread is not None:
                control_thread.join(timeout=3.0)
            _LOGGER.info("Windows Service %s STOPPED cleanly", SERVICE_NAME)
            set_status(SERVICE_STOPPED)

    table = (_SERVICE_TABLE_ENTRYW * 2)(
        _SERVICE_TABLE_ENTRYW(SERVICE_NAME, service_main),
        _SERVICE_TABLE_ENTRYW(None, SERVICE_MAIN_PROC(0)),
    )
    ok = advapi32.StartServiceCtrlDispatcherW(table)
    if not ok:
        err = ctypes.get_last_error()
        _LOGGER.error("StartServiceCtrlDispatcherW failed (WinError %d)", err)
        return 1
    return 0
