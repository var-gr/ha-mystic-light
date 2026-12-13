#!/usr/bin/env python3
"""MSI Mystic Light Bridge CLI entrypoint.

Runs a lightweight local HTTP server on the MSI PC so Home Assistant can
discover and control all Mystic Light motherboard/device RGB zones.
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import signal
import socket
import sys
from typing import Any

# Ensure sibling modules in bridge/ are importable regardless of working directory
_BRIDGE_DIR = Path(__file__).resolve().parent
if str(_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_BRIDGE_DIR))

from composite_backend import CompositeBackend
from hid_backend import MsiHid800Backend
from mock_backend import MockBackend
from models import BackendError, MysticLightBackend
from msi_sdk import MsiSdkBackend, download_msi_sdk, is_windows_admin
from msi_settings import WindowsWakeWatcher
from openrgb_backend import OpenRgbBackend
from ram_pawnio import PawnIoRamBackend
from server import BRIDGE_VERSION, MysticLightHTTPServer

_LOGGER = logging.getLogger("msi_bridge")


def _get_local_ip() -> str:
    """Detect the primary LAN IPv4 address for Zeroconf / user display."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


class _ZeroconfAdvertiser:
    """Optional mDNS advertiser (uses the 'zeroconf' package if installed)."""

    def __init__(self, backend: MysticLightBackend, port: int) -> None:
        self._backend = backend
        self._port = port
        self._zc: Any = None
        self._info: Any = None

    def start(self) -> None:
        try:
            from zeroconf import ServiceInfo, Zeroconf  # type: ignore[import-not-found]
        except ImportError:
            _LOGGER.info(
                "Optional 'zeroconf' package not installed; skipping mDNS auto-discovery "
                "(you can still add the PC IP manually in Home Assistant)."
            )
            return

        ip_str = _get_local_ip()
        service_type = "_msi-mystic-light._tcp.local."
        instance = f"{self._backend.hostname}.{service_type}"
        self._info = ServiceInfo(
            service_type,
            instance,
            addresses=[socket.inet_aton(ip_str)],
            port=self._port,
            properties={
                "version": BRIDGE_VERSION,
                "backend": self._backend.backend_name,
                "board_model": self._backend.board_model,
                "unique_id": self._backend.unique_id,
            },
            server=f"{self._backend.hostname}.local.",
        )
        self._zc = Zeroconf()
        self._zc.register_service(self._info)
        _LOGGER.info("Advertising mDNS service %s at %s:%d", instance, ip_str, self._port)

    def stop(self) -> None:
        if self._zc is not None and self._info is not None:
            try:
                self._zc.unregister_service(self._info)
                self._zc.close()
            except Exception:
                pass
        self._zc = None
        self._info = None


def build_backend(args: argparse.Namespace) -> MysticLightBackend:
    """Instantiate and initialize the requested hardware backend."""
    mode = args.backend.lower()

    if mode == "mock":
        backend: MysticLightBackend = MockBackend()
        backend.initialize()
        return backend

    if mode == "hid":
        backend = MsiHid800Backend(persist_flash=args.hid_persist_flash)
        backend.initialize()
        return backend

    if mode == "sdk":
        backend = MsiSdkBackend(dll_path=args.sdk_dll, auto_download=not args.no_auto_download)
        backend.initialize()
        return backend

    if mode == "openrgb":
        backend = OpenRgbBackend(
            host=args.openrgb_host,
            port=args.openrgb_port,
            only_msi=args.openrgb_only_msi,
        )
        backend.initialize()
        return backend

    if mode == "pawnio_ram":
        backend = PawnIoRamBackend()
        backend.initialize()
        return backend

    if mode == "auto":
        errors: list[str] = []
        children: list[MysticLightBackend] = []
        hid_ok = False
        try:
            hid_backend = MsiHid800Backend(persist_flash=args.hid_persist_flash)
            hid_backend.initialize()
            children.append(hid_backend)
            hid_ok = True
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Direct HID (0DB0:0076) backend unavailable: %s", err)
            errors.append(f"hid: {err}")

        if sys.platform == "win32":
            try:
                ram_backend = PawnIoRamBackend()
                ram_backend.initialize()
                children.append(ram_backend)
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("PawnIO RAM backend skipped: %s", err)
                errors.append(f"pawnio_ram: {err}")

        try:
            orgb = OpenRgbBackend(
                host=args.openrgb_host,
                port=args.openrgb_port,
                only_msi=args.openrgb_only_msi,
                timeout=0.5,
            )
            orgb.initialize()
            children.append(orgb)
        except Exception as err:  # noqa: BLE001
            errors.append(f"openrgb: {err}")

        if not hid_ok and sys.platform == "win32":
            try:
                sdk = MsiSdkBackend(
                    dll_path=args.sdk_dll,
                    auto_download=not args.no_auto_download,
                )
                sdk.initialize()
                children.append(sdk)
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("MSI SDK backend unavailable: %s", err)
                errors.append(f"sdk: {err}")

        if len(children) == 1:
            return children[0]
        if len(children) > 1:
            comp = CompositeBackend(children)
            comp.initialize()
            return comp

        raise BackendError(
            "Could not initialize any hardware backend.\n"
            + "\n".join(f"  - {e}" for e in errors)
            + "\nHints:\n"
            "  * On MSI 800-series boards (X870/B850/Z890): direct HID (0DB0:0076) works "
            "automatically; install the Windows Service for RAM + MSI Center settings.\n"
            "  * Without MSI Center: start OpenRGB and enable its SDK Server on port 6742.\n"
            "  * For testing without hardware: pass --backend mock."
        )

    raise ValueError(f"Unsupported backend: {args.backend}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="MSI Mystic Light HTTP Bridge for Home Assistant"
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "hid", "pawnio_ram", "sdk", "openrgb", "mock"],
        default=os.environ.get("MSI_BRIDGE_BACKEND", "auto"),
        help="Hardware backend to use (default: auto -> hid + pawnio_ram + openrgb, fallback sdk).",
    )
    parser.add_argument(
        "--hid-persist-flash",
        action="store_true",
        help="Set the NVRAM Store flag on 0DB0:0076 HID writes (off by default to avoid flash wear).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MSI_BRIDGE_HOST", "0.0.0.0"),
        help="Bind address (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MSI_BRIDGE_PORT", "7420")),
        help="HTTP listen port (default: 7420).",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("MSI_BRIDGE_TOKEN", ""),
        help="Optional Bearer / X-API-Key token required by API clients.",
    )
    parser.add_argument(
        "--sdk-dll",
        default=os.environ.get("MSI_SDK_DLL"),
        help="Path to MysticLight_SDK_x64.dll (or folder containing it).",
    )
    parser.add_argument(
        "--download-sdk",
        action="store_true",
        help="Download official MysticLight_SDK DLLs from MSI and exit.",
    )
    parser.add_argument(
        "--no-auto-download",
        action="store_true",
        help="Do not automatically download the MSI SDK if the DLL is missing.",
    )
    parser.add_argument(
        "--openrgb-host",
        default=os.environ.get("OPENRGB_HOST", "127.0.0.1"),
        help="OpenRGB SDK Server host (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--openrgb-port",
        type=int,
        default=int(os.environ.get("OPENRGB_PORT", "6742")),
        help="OpenRGB SDK Server port (default: 6742).",
    )
    parser.add_argument(
        "--openrgb-only-msi",
        action="store_true",
        help="When using OpenRGB backend, expose only devices with 'MSI' in vendor/name.",
    )
    parser.add_argument(
        "--no-zeroconf",
        action="store_true",
        help="Disable optional mDNS / Zeroconf advertisement.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.download_sdk:
        dll = download_msi_sdk()
        print(f"Downloaded official MSI Mystic Light SDK DLL to: {dll}")
        return 0

    try:
        backend = build_backend(args)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("%s", err)
        return 1

    server = MysticLightHTTPServer(
        (args.host, args.port),
        backend=backend,
        token=args.token or None,
    )

    advertiser = None if args.no_zeroconf else _ZeroconfAdvertiser(backend, args.port)
    if advertiser is not None:
        advertiser.start()

    wake_watcher = WindowsWakeWatcher(on_resume=server.reapply_last_state)
    wake_watcher.start()

    lan_ip = _get_local_ip()
    _LOGGER.info(
        "MSI Mystic Light Bridge v%s running (backend=%s, board=%s)",
        BRIDGE_VERSION,
        backend.backend_name,
        backend.board_model,
    )
    _LOGGER.info("Web Dashboard:   http://%s:%d/", lan_ip, args.port)
    _LOGGER.info("Home Assistant:  Host=%s  Port=%d", lan_ip, args.port)

    def _handle_signal(signum: int, _frame: Any) -> None:
        _LOGGER.info("Received signal %d; shutting down...", signum)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        wake_watcher.stop()
        if advertiser is not None:
            advertiser.stop()
        server.server_close()
        backend.close()
        _LOGGER.info("Bridge stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
