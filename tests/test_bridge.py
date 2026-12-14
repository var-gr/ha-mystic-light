"""Tests for the MSI Mystic Light Bridge server and backends."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from urllib import error as urllib_error
from urllib import request as urllib_request

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from composite_backend import CompositeBackend
from config import BridgeConfig, load_config, save_config
from hid_backend import (
    MsiHid800Backend,
    SELECT_ALL_SLOT,
    ZoneRecord,
    _HidTransport,
    build_report_0x50,
    parse_report_0x50,
)
from mock_backend import MockBackend
from models import DeviceState, LedState, MysticLightBackend
from msi_sdk import MLAPI_TIMEOUT, STATUS_DESCRIPTIONS, expected_dll_name
from msi_settings import (
    SETTINGS_BY_KEY,
    decode_reg_bool,
    encode_reg_bool,
)
from openrgb_backend import (
    MODE_FLAG_HAS_BRIGHTNESS,
    MODE_FLAG_HAS_PER_LED_COLOR,
    MODE_FLAG_HAS_SPEED,
    pack_mode_update,
    parse_controller_data,
)
from ram_pawnio import (
    ENE_REG_COLORS_DIRECT,
    ENE_REG_DEVICE_NAME,
    ENE_REG_DIRECT,
    ENE_REG_LED_COUNT,
    ENE_REG_MODE,
    PawnIoRamBackend,
    _SmbusTransport,
)
from server import MysticLightHTTPServer
from tray_app import BridgeController
from win_service import ServiceControlClient, ServiceControlServer


def _http_json(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib_request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib_request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib_error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


class TestBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = MockBackend()
        self.backend.initialize()
        self.server = MysticLightHTTPServer(("127.0.0.1", 0), self.backend, token="secret-123")
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.backend.close()

    def test_dashboard_and_health_without_auth(self) -> None:
        with urllib_request.urlopen(f"{self.base_url}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("MSI Mystic Light Bridge", html)

        status, health = _http_json(f"{self.base_url}/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["backend"], "mock")
        self.assertTrue(health["auth_required"])

    def test_auth_enforced(self) -> None:
        status, payload = _http_json(f"{self.base_url}/api/state")
        self.assertEqual(status, 401)
        self.assertFalse(payload["ok"])

        status, payload = _http_json(
            f"{self.base_url}/api/state",
            headers={"Authorization": "Bearer secret-123"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["devices"]), 1)

        status, payload = _http_json(
            f"{self.base_url}/api/devices",
            headers={"X-API-Key": "secret-123"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["devices"][0]["id"], "MSI_MB")

    def test_led_update_and_off_on_restore(self) -> None:
        auth = {"Authorization": "Bearer secret-123"}

        # Set color, style, brightness_pct, and speed
        status, resp = _http_json(
            f"{self.base_url}/api/devices/MSI_MB/leds/0",
            method="POST",
            body={
                "state": "on",
                "rgb": [12, 34, 56],
                "style": "Breathing",
                "brightness_pct": 50,
                "speed": 2,
            },
            headers=auth,
        )
        self.assertEqual(status, 200)
        led = resp["led"]
        self.assertTrue(led["is_on"])
        self.assertEqual(led["rgb"], [12, 34, 56])
        self.assertEqual(led["style"], "Breathing")
        self.assertEqual(led["brightness"], 5)
        self.assertEqual(led["speed"], 2)

        # Turn off -> switches to Off style while remembering previous state
        status, resp = _http_json(
            f"{self.base_url}/api/devices/MSI_MB/leds/0",
            method="POST",
            body={"state": "off"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertFalse(resp["led"]["is_on"])
        self.assertEqual(resp["led"]["style"], "Off")

        # Turn back on without specifying style -> restores Breathing + color
        status, resp = _http_json(
            f"{self.base_url}/api/devices/MSI_MB/leds/0",
            method="POST",
            body={"state": "on"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp["led"]["is_on"])
        self.assertEqual(resp["led"]["style"], "Breathing")
        self.assertEqual(resp["led"]["rgb"], [12, 34, 56])

    def test_set_all_and_refresh_and_errors(self) -> None:
        auth = {"Authorization": "Bearer secret-123"}
        status, resp = _http_json(
            f"{self.base_url}/api/devices/MSI_MB/all",
            method="POST",
            body={"state": "on", "rgb": [255, 0, 128], "style": "Steady"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        for led in resp["devices"][0]["leds"]:
            self.assertTrue(led["is_on"])
            self.assertEqual(led["rgb"], [255, 0, 128])
            self.assertEqual(led["style"], "Steady")

        status, resp = _http_json(
            f"{self.base_url}/api/refresh",
            method="POST",
            body={},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp["ok"])

        status, _ = _http_json(
            f"{self.base_url}/api/devices/UNKNOWN/leds/0",
            method="POST",
            body={"state": "on"},
            headers=auth,
        )
        self.assertEqual(status, 404)

        status, _ = _http_json(
            f"{self.base_url}/api/devices/MSI_MB/leds/0",
            method="POST",
            body={"rgb": [1, 2]},
            headers=auth,
        )
        self.assertEqual(status, 400)

    def test_settings_endpoints_and_wake_reapply(self) -> None:
        auth = {"Authorization": "Bearer secret-123"}

        status, resp = _http_json(f"{self.base_url}/api/settings", headers=auth)
        self.assertEqual(status, 200)
        self.assertTrue(resp["ok"])
        keys = {s["key"]: s for s in resp["settings"]}
        self.assertIn("led_power_save_mode", keys)
        self.assertIn("restore_on_wake", keys)
        self.assertTrue(keys["led_power_save_mode"]["value"])

        # Toggle LED Power Saving Mode off
        status, resp = _http_json(
            f"{self.base_url}/api/settings/led_power_save_mode",
            method="POST",
            body={"value": False},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertFalse(resp["setting"]["value"])
        self.assertEqual(resp["setting"]["raw_value"], "0")

        # Invalid body & unknown key
        status, _ = _http_json(
            f"{self.base_url}/api/settings/led_power_save_mode",
            method="POST",
            body={"value": "not-a-bool"},
            headers=auth,
        )
        self.assertEqual(status, 400)

        status, _ = _http_json(
            f"{self.base_url}/api/settings/nonexistent",
            method="POST",
            body={"value": True},
            headers=auth,
        )
        self.assertEqual(status, 404)

        # Verify wake re-apply restores last HA color if hardware was overwritten
        _http_json(
            f"{self.base_url}/api/devices/MSI_MB/all",
            method="POST",
            body={"state": "on", "rgb": [0, 255, 0], "style": "Steady"},
            headers=auth,
        )
        # Simulate MSI Center overwriting hardware back to orange on wake
        self.backend.set_all("MSI_MB", state="on", rgb=(255, 112, 57), style="Steady")
        self.server.reapply_last_state()
        devs = self.backend.get_devices()
        self.assertEqual(devs[0].leds[0].rgb, (0, 255, 0))


class TestProtocolHelpers(unittest.TestCase):
    def test_sdk_helpers(self) -> None:
        self.assertIn(expected_dll_name(), ("MysticLight_SDK_x64.dll", "MysticLight_SDK.dll"))
        self.assertIn("Administrator", STATUS_DESCRIPTIONS[MLAPI_TIMEOUT])

        # Verify exact MSI Center REG_SZ encodings
        self.assertEqual(encode_reg_bool(True, SETTINGS_BY_KEY["led_power_save_mode"]), "1")
        self.assertEqual(encode_reg_bool(False, SETTINGS_BY_KEY["led_power_save_mode"]), "0")
        self.assertEqual(encode_reg_bool(True, SETTINGS_BY_KEY["global_switch"]), "True")
        self.assertEqual(encode_reg_bool(False, SETTINGS_BY_KEY["global_switch"]), "False")
        self.assertEqual(encode_reg_bool(True, SETTINGS_BY_KEY["razer_sync"]), "ON")
        self.assertEqual(encode_reg_bool(False, SETTINGS_BY_KEY["razer_sync"]), "OFF")
        self.assertTrue(decode_reg_bool("True", SETTINGS_BY_KEY["global_switch"]))
        self.assertFalse(decode_reg_bool("OFF", SETTINGS_BY_KEY["razer_sync"]))

    def test_openrgb_controller_parse_and_mode_pack(self) -> None:
        def pstr(s: str) -> bytes:
            b = s.encode("utf-8") + b"\x00"
            return struct.pack("<H", len(b)) + b

        body = bytearray()
        body += struct.pack("<I", 0)  # dev_type = motherboard
        body += pstr("MSI PRO X870E-P WIFI")
        body += pstr("MSI")  # vendor
        body += pstr("Mystic Light")  # description
        body += pstr("1.0")  # version
        body += pstr("7E70")  # serial
        body += pstr("HID")  # location
        body += struct.pack("<HI", 1, 0)  # 1 mode, active=0
        # Mode 0
        body += pstr("Static")
        body += struct.pack("<II", 1, MODE_FLAG_HAS_SPEED | MODE_FLAG_HAS_BRIGHTNESS | MODE_FLAG_HAS_PER_LED_COLOR)
        body += struct.pack("<II", 0, 2)  # speed min/max
        body += struct.pack("<II", 0, 10)  # bright min/max
        body += struct.pack("<II", 1, 1)  # colors min/max
        body += struct.pack("<I", 1)  # speed
        body += struct.pack("<I", 8)  # brightness
        body += struct.pack("<II", 0, 1)  # direction, color_mode
        body += struct.pack("<H", 1) + struct.pack("<BBBB", 10, 20, 30, 0)
        # 1 zone
        body += struct.pack("<H", 1)
        body += pstr("JARGB_V2_1")
        body += struct.pack("<IIIIH", 1, 1, 20, 2, 0)
        body += struct.pack("<H", 0)  # 0 segments (proto v4)
        # 2 LEDs
        body += struct.pack("<H", 2)
        body += pstr("LED 0") + struct.pack("<I", 0)
        body += pstr("LED 1") + struct.pack("<I", 1)
        # 2 colors
        body += struct.pack("<H", 2)
        body += struct.pack("<BBBB", 255, 100, 50, 0)
        body += struct.pack("<BBBB", 255, 100, 50, 0)

        payload = struct.pack("<I", len(body) + 4) + bytes(body)
        ctrl = parse_controller_data(0, payload, protocol_version=4)
        self.assertEqual(ctrl.name, "MSI PRO X870E-P WIFI")
        self.assertEqual(ctrl.vendor, "MSI")
        self.assertEqual(len(ctrl.zones), 1)
        self.assertEqual(ctrl.zones[0].name, "JARGB_V2_1")
        self.assertEqual(ctrl.colors[0], (255, 100, 50))

        packed = pack_mode_update(ctrl.modes[0], protocol_version=4)
        self.assertEqual(struct.unpack_from("<I", packed, 0)[0], len(packed))

    def test_hid_800_protocol_and_backend(self) -> None:
        class _FakeHidTransport(_HidTransport):
            def __init__(self, initial: bytes) -> None:
                self.buf = initial
                self.writes: list[bytes] = []

            def open(self, vid: int, pid: int) -> None:
                return

            def close(self) -> None:
                return

            def get_feature(self, report_id: int, size: int) -> bytes:
                return self.buf

            def set_feature(self, data: bytes) -> None:
                self.writes.append(data)
                self.buf = data

        # Build an initial 0x50 report matching an MSI PRO X870E-P WIFI
        records = [ZoneRecord(mode=0, color1=(0, 0, 0), color2=(0, 0, 0), color3=(0, 0, 0), color4=(0, 0, 0), option1=0, select_all=False, direction_inward=False, color_selection_user=False, brightness=0, speed=0, cycle_num=0) for _ in range(18)]
        for slot in (0, 1, 2, 3, 9, SELECT_ALL_SLOT):
            records[slot] = ZoneRecord(
                mode=2,
                color1=(255, 112, 57),
                color2=(255, 112, 57),
                color3=(255, 112, 57),
                color4=(255, 112, 57),
                select_all=True,
                color_selection_user=True,
                brightness=5,
                speed=1,
                cycle_num=30 if slot < 4 else 0,
            )

        raw = build_report_0x50(records, store=False)
        self.assertEqual(len(raw), 290)
        self.assertEqual(raw[0], 0x50)
        self.assertEqual(raw[15], 0xB5)  # 10110101 = selectAll|user|bright=5|speed=1
        self.assertEqual(raw[289], 0)

        parsed = parse_report_0x50(raw)
        self.assertEqual(parsed[0].color1, (255, 112, 57))
        self.assertEqual(parsed[0].brightness, 5)
        self.assertEqual(parsed[0].speed, 1)

        transport = _FakeHidTransport(raw)
        backend = MsiHid800Backend(transport=transport)
        backend.initialize()
        devs = backend.get_devices()
        self.assertEqual(len(devs[0].leds), 6)

        # Set All Sync to green
        led = backend.set_led("MSI_MB", SELECT_ALL_SLOT, state="on", rgb=(0, 255, 0), style="Steady")
        self.assertTrue(led.is_on)
        self.assertEqual(led.rgb, (0, 255, 0))
        self.assertEqual(transport.writes[-1][289], 0)  # never wears NVRAM by default

        # Independent zone update clears select_all and updates only slot 0
        led0 = backend.set_led("MSI_MB", 0, state="on", rgb=(0, 0, 255), style="Breathing", brightness=3, speed=2)
        self.assertEqual(led0.rgb, (0, 0, 255))
        self.assertEqual(led0.style, "Breathing")
        self.assertEqual(led0.brightness, 3)
        self.assertEqual(led0.speed, 2)
        after = parse_report_0x50(transport.buf)
        self.assertFalse(after[0].select_all)
        self.assertEqual(after[1].color1, (0, 255, 0))  # slot 1 untouched

        # Turn off and back on restores Breathing + blue
        off_led = backend.set_led("MSI_MB", 0, state="off")
        self.assertFalse(off_led.is_on)
        on_led = backend.set_led("MSI_MB", 0, state="on")
        self.assertTrue(on_led.is_on)
        self.assertEqual(on_led.style, "Breathing")
        self.assertEqual(on_led.rgb, (0, 0, 255))


class TestConfigAndTrayController(unittest.TestCase):
    def test_config_auto_key_and_multi_key_auth_and_disable_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = load_config(cfg_path)
            self.assertTrue(cfg.enabled)
            self.assertTrue(cfg.require_auth)
            self.assertEqual(len(cfg.api_keys), 1)
            key1 = cfg.api_keys[0].key
            self.assertTrue(key1.startswith("mlk_"))

            # Add a second API key and verify persistence
            entry2 = cfg.add_api_key("Phone")
            cfg.backend = "mock"
            cfg.host = "127.0.0.1"
            cfg.port = 0
            cfg.zeroconf = False
            save_config(cfg, cfg_path)

            reloaded = load_config(cfg_path)
            self.assertEqual(len(reloaded.api_keys), 2)

            # Start BridgeController with an ephemeral port
            ctrl = BridgeController(config=reloaded, config_path=cfg_path)
            try:
                self.assertTrue(ctrl.start())
                self.assertTrue(ctrl.is_running)
                assert ctrl.server is not None
                actual_port = ctrl.server.server_address[1]
                base = f"http://127.0.0.1:{actual_port}"

                # Both keys accepted, unknown key rejected
                st, _ = _http_json(f"{base}/api/state")
                self.assertEqual(st, 401)
                st, _ = _http_json(f"{base}/api/state", headers={"Authorization": f"Bearer {key1}"})
                self.assertEqual(st, 200)
                st, _ = _http_json(f"{base}/api/state", headers={"X-API-Key": entry2.key})
                self.assertEqual(st, 200)

                # Revoke second key & hot-sync without restarting server
                reloaded.revoke_api_key(entry2.id)
                ctrl.sync_tokens()
                st, _ = _http_json(f"{base}/api/state", headers={"X-API-Key": entry2.key})
                self.assertEqual(st, 401)
                st, _ = _http_json(f"{base}/api/state", headers={"Authorization": f"Bearer {key1}"})
                self.assertEqual(st, 200)

                # Disable bridge (MSI Center Only Mode) -> stops server & releases backend
                ctrl.set_enabled(False)
                self.assertFalse(ctrl.is_running)
                self.assertIsNone(ctrl.backend)
                self.assertIn("MSI Center Mode", ctrl.status_summary)

                # Re-enable bridge -> comes right back up
                self.assertTrue(ctrl.set_enabled(True))
                self.assertTrue(ctrl.is_running)
            finally:
                ctrl.stop()

    def test_composite_backend_combines_mb_and_ram(self) -> None:
        class _FakeRamBackend(MysticLightBackend):
            backend_name = "sdk"

            def __init__(self) -> None:
                super().__init__()
                self.rgb = (255, 0, 0)
                self.on = True

            def initialize(self) -> None:
                return

            def close(self) -> None:
                return

            def refresh(self) -> list[DeviceState]:
                return self.get_devices()

            def get_devices(self) -> list[DeviceState]:
                return [
                    DeviceState(
                        id="DRAM",
                        name="ADATA XPG DDR5",
                        leds=[
                            LedState(
                                index=0,
                                name="DDR5 DIMM",
                                is_on=self.on,
                                rgb=self.rgb,
                                style="Steady" if self.on else "Off",
                                styles=["Off", "Steady", "Breathing"],
                                brightness=5,
                                max_brightness=5,
                            )
                        ],
                    )
                ]

            def set_led(self, device_id: str, led_index: int, **kwargs) -> LedState:
                if kwargs.get("state") == "off":
                    self.on = False
                elif kwargs.get("rgb"):
                    self.rgb = kwargs["rgb"]
                    self.on = True
                return self.get_devices()[0].leds[0]

        mb = MockBackend()
        mb.initialize()
        ram = _FakeRamBackend()
        sync_flag = [True]
        comp = CompositeBackend([mb, ram], sync_secondary_on_all_sync=lambda: sync_flag[0])
        comp.initialize()

        devs = comp.get_devices()
        self.assertEqual([d.id for d in devs], ["MSI_MB", "DRAM"])
        comp.set_all(None, state="on", rgb=(0, 255, 0), style="Steady")
        devs2 = comp.get_devices()
        self.assertEqual(devs2[0].leds[0].rgb, (0, 255, 0))
        self.assertEqual(devs2[1].leds[0].rgb, (0, 255, 0))

        # Changing Motherboard "All Sync" automatically syncs RAM too!
        comp.set_led("MSI_MB", 0, state="on", rgb=(10, 20, 255), style="Steady")
        devs3 = comp.get_devices()
        self.assertEqual(devs3[1].leds[0].rgb, (10, 20, 255))

        # Turning off sync flag decouples RAM from Motherboard All Sync
        sync_flag[0] = False
        comp.set_led("MSI_MB", 0, state="on", rgb=(255, 0, 0), style="Steady")
        devs4 = comp.get_devices()
        self.assertEqual(devs4[1].leds[0].rgb, (10, 20, 255))

    def test_service_control_server_and_client(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = load_config(cfg_path)
            cfg.backend = "mock"
            cfg.host = "127.0.0.1"
            cfg.port = 0
            cfg.zeroconf = False
            save_config(cfg, cfg_path)

            ctrl = BridgeController(config=cfg, config_path=cfg_path)
            ctrl.start()
            ctl_srv = ServiceControlServer(0, ctrl)
            ctl_port = ctl_srv.server_address[1]
            t = threading.Thread(target=ctl_srv.serve_forever, daemon=True)
            t.start()
            try:
                client = ServiceControlClient(ctl_port, cfg.control_token)
                self.assertTrue(client.ping())
                st = client.get_status()
                self.assertTrue(st["is_service"])
                self.assertTrue(st["running"])

                # Disable bridge via local service control API (MSI Center mode)
                st2 = client.set_enabled(False)
                self.assertFalse(st2["running"])
                self.assertFalse(st2["enabled"])

                # Toggle MSI Center setting via service control API
                res = client.set_setting("led_power_save_mode", False)
                self.assertFalse(res["setting"]["value"])

                # Re-enable bridge via service control API
                st3 = client.set_enabled(True)
                self.assertTrue(st3["running"])
            finally:
                ctl_srv.shutdown()
                ctl_srv.server_close()
                t.join(timeout=3)
                ctrl.stop()

    def test_pawnio_ram_backend_protocol_and_zones(self) -> None:
        class _FakeSmbus(_SmbusTransport):
            def __init__(self) -> None:
                self.regs: dict[tuple[int, int], int] = {}
                self.rgb_writes: list[tuple[int, int, int, int, int]] = []
                name = b"AUDA0-E6K5-0101\x00"
                for addr in (0x71, 0x73):
                    for i, b in enumerate(name):
                        self.regs[(addr, ENE_REG_DEVICE_NAME + i)] = b
                    self.regs[(addr, ENE_REG_LED_COUNT)] = 8
                    self.regs[(addr, ENE_REG_COLORS_DIRECT)] = 255
                    self.regs[(addr, ENE_REG_COLORS_DIRECT + 1)] = 0
                    self.regs[(addr, ENE_REG_COLORS_DIRECT + 2)] = 0

            def open(self) -> None:
                return

            def close(self) -> None:
                return

            def read_reg(self, address: int, reg: int) -> int | None:
                return self.regs.get((address, reg))

            def write_reg(self, address: int, reg: int, value: int) -> bool:
                self.regs[(address, reg)] = value
                return True

            def write_rgb_block(self, address: int, reg: int, r: int, g: int, b: int) -> bool:
                self.rgb_writes.append((address, reg, r, g, b))
                return True

        smbus = _FakeSmbus()
        ram = PawnIoRamBackend(transport=smbus)
        ram.initialize()
        devs = ram.get_devices()
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0].id, "ENE_DRAM")
        # All RAM + Stick 1 (0x71) + Stick 2 (0x73)
        self.assertEqual(len(devs[0].leds), 3)

        # Set all RAM sticks to green
        led_all = ram.set_led("ENE_DRAM", 0, state="on", rgb=(0, 255, 0), style="Steady")
        self.assertTrue(led_all.is_on)
        self.assertEqual(led_all.rgb, (0, 255, 0))
        self.assertEqual(smbus.regs[(0x71, ENE_REG_DIRECT)], 1)
        self.assertEqual(smbus.regs[(0x73, ENE_REG_DIRECT)], 1)
        self.assertEqual(smbus.rgb_writes[-1][2:], (0, 255, 0))

        # Switch Stick 1 to Breathing blue
        led1 = ram.set_led("ENE_DRAM", 1, state="on", rgb=(0, 0, 255), style="Breathing", speed=2)
        self.assertEqual(led1.style, "Breathing")
        self.assertEqual(smbus.regs[(0x71, ENE_REG_DIRECT)], 0)
        self.assertEqual(smbus.regs[(0x71, ENE_REG_MODE)], 2)

        # Turn Stick 1 off and restore on
        off1 = ram.set_led("ENE_DRAM", 1, state="off")
        self.assertFalse(off1.is_on)
        on1 = ram.set_led("ENE_DRAM", 1, state="on")
        self.assertTrue(on1.is_on)
        self.assertEqual(on1.style, "Breathing")
        self.assertEqual(on1.rgb, (0, 0, 255))

        # Verify RAM brightness scale reduces written RGB proportionally
        scale_val = [50]
        ram_scaled = PawnIoRamBackend(transport=smbus, brightness_scale_provider=lambda: scale_val[0])
        ram_scaled.initialize()
        smbus.rgb_writes.clear()
        ram_scaled.set_led("ENE_DRAM", 1, state="on", rgb=(200, 100, 50), style="Steady", brightness=5)
        self.assertEqual(smbus.rgb_writes[-1][2:], (100, 50, 25))

    def test_exposure_filtering_modes_and_instant_group_response(self) -> None:
        mb = MockBackend()
        mb.initialize()

        class _FakeRamBackend(MockBackend):
            backend_name = "pawnio_ram"

            def initialize(self) -> None:
                from models import DeviceState, LedState

                self._devices = [
                    DeviceState(
                        id="ENE_DRAM",
                        name="DDR5 RGB RAM",
                        leds=[
                            LedState(0, "All RAM", True, (255, 0, 0), "Steady", ["Off", "Steady"], 5, 5, 1, 4),
                            LedState(1, "RAM Stick 1", True, (255, 0, 0), "Steady", ["Off", "Steady"], 5, 5, 1, 4),
                        ],
                    )
                ]

        ram = _FakeRamBackend()
        ram.initialize()
        comp = CompositeBackend([mb, ram])
        comp.initialize()

        srv = MysticLightHTTPServer(
            ("127.0.0.1", 0),
            comp,
            token="exp-tok",
            exposure_options={
                "ha_exposure_mode": "all_sync_only",
                "expose_speed_controls": False,
                "expose_msi_settings": False,
                "expose_diagnostics": False,
                "all_sync_name": "Gaming PC Lights",
            },
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        auth = {"Authorization": "Bearer exp-tok"}
        try:
            st, data = _http_json(f"{base}/api/state", headers=auth)
            self.assertEqual(st, 200)
            self.assertEqual(len(data["devices"]), 1)
            self.assertEqual(data["devices"][0]["id"], "MSI_MB")
            self.assertEqual(len(data["devices"][0]["leds"]), 1)
            self.assertEqual(data["devices"][0]["leds"][0]["name"], "Gaming PC Lights")
            self.assertEqual(data["devices"][0]["leds"][0]["max_speed"], 0)
            self.assertEqual(data["settings"], [])
            self.assertFalse(data["expose_diagnostics"])

            # POST to All Sync returns updated filtered devices list immediately AND syncs RAM behind the scenes
            all_idx = data["devices"][0]["leds"][0]["index"]
            st, resp = _http_json(
                f"{base}/api/devices/MSI_MB/leds/{all_idx}",
                method="POST",
                body={"state": "off"},
                headers=auth,
            )
            self.assertEqual(st, 200)
            self.assertFalse(resp["led"]["is_on"])
            self.assertIn("devices", resp)
            self.assertFalse(resp["devices"][0]["leds"][0]["is_on"])
            # RAM was synced off behind the scenes even though hidden from HA!
            self.assertFalse(ram.get_devices()[0].leds[0].is_on)

            # Switch hot to group_only
            srv.set_exposure_options({"ha_exposure_mode": "group_only"})
            st, data2 = _http_json(f"{base}/api/state", headers=auth)
            self.assertEqual(st, 200)
            self.assertEqual([d["id"] for d in data2["devices"]], ["MSI_MB", "ENE_DRAM"])
            self.assertEqual(len(data2["devices"][0]["leds"]), 1)
            self.assertEqual(len(data2["devices"][1]["leds"]), 1)

            # Switch hot to custom hiding MSI_MB:1 and ENE_DRAM:1
            srv.set_exposure_options(
                {"ha_exposure_mode": "custom", "hidden_zones": ["MSI_MB:1", "ENE_DRAM:1"]}
            )
            st, data3 = _http_json(f"{base}/api/state", headers=auth)
            self.assertEqual(st, 200)
            mb_indices = [l["index"] for l in data3["devices"][0]["leds"]]
            ram_indices = [l["index"] for l in data3["devices"][1]["leds"]]
            self.assertNotIn(1, mb_indices)
            self.assertEqual(ram_indices, [0])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)
            comp.close()

    def test_display_power_events_screen_off_and_startup_ram_sync(self) -> None:
        import uuid
        from models import DeviceState, LedState
        from msi_settings import (
            DisplayStateTracker,
            GUID_CONSOLE_DISPLAY_STATE_STR,
            parse_powerbroadcast_setting,
        )

        # 1. Verify POWERBROADCAST_SETTING parsing & edge-triggered display tracker
        raw_off = uuid.UUID(GUID_CONSOLE_DISPLAY_STATE_STR).bytes_le + struct.pack("<II", 4, 0)
        parsed = parse_powerbroadcast_setting(raw_off)
        self.assertEqual(parsed, (GUID_CONSOLE_DISPLAY_STATE_STR, 0))

        tracker = DisplayStateTracker()
        self.assertIsNone(tracker.update(1))   # initial registration state ignored
        self.assertIsNone(tracker.update(2))   # dimmed ignored
        self.assertEqual(tracker.update(0), "off")
        self.assertIsNone(tracker.update(0))   # duplicate off ignored
        self.assertEqual(tracker.update(1), "on")
        self.assertIsNone(tracker.update(1))   # duplicate on ignored

        # 2. Verify startup RAM sync from motherboard + screen-off/on restore + LEDKeeper2 race guard
        mb = MockBackend()
        mb.initialize()
        mb.set_all("MSI_MB", state="on", rgb=(0, 128, 255), style="Steady", brightness=5)

        class _MismatchedRam(MockBackend):
            backend_name = "pawnio_ram"

            def initialize(self) -> None:
                self._devices = [
                    DeviceState(
                        id="ENE_DRAM",
                        name="DDR5 RGB RAM",
                        leds=[
                            LedState(0, "All RAM", True, (255, 0, 0), "Rainbow", ["Off", "Steady", "Rainbow"], 5, 5, 1, 4),
                            LedState(1, "RAM Stick 1", True, (255, 0, 0), "Rainbow", ["Off", "Steady", "Rainbow"], 5, 5, 1, 4),
                        ],
                    )
                ]

        ram = _MismatchedRam()
        ram.initialize()
        comp = CompositeBackend([mb, ram])
        comp.initialize()

        # Startup sync immediately snaps mismatched RAM to motherboard's All Sync color & style
        self.assertTrue(comp.sync_secondary_from_motherboard())
        self.assertEqual(ram.get_devices()[0].leds[0].rgb, (0, 128, 255))
        self.assertEqual(ram.get_devices()[0].leds[0].style, "Steady")

        with tempfile.TemporaryDirectory() as tmp:
            last_state_file = Path(tmp) / "last_state.json"
            srv = MysticLightHTTPServer(
                ("127.0.0.1", 0),
                comp,
                token="pwr-tok",
                last_state_path=last_state_file,
            )
            try:
                # Monitor turns OFF while lights are ON -> both MB & RAM turn off
                self.assertTrue(srv.handle_display_off(schedule_verify=False))
                self.assertFalse(mb.get_devices()[0].leds[0].is_on)
                self.assertFalse(ram.get_devices()[0].leds[0].is_on)

                # Monitor turns ON -> both MB & RAM restore cleanly
                self.assertTrue(srv.handle_display_on(schedule_resync=False))
                self.assertTrue(mb.get_devices()[0].leds[0].is_on)
                self.assertEqual(mb.get_devices()[0].leds[0].rgb, (0, 128, 255))
                self.assertTrue(ram.get_devices()[0].leds[0].is_on)
                self.assertEqual(ram.get_devices()[0].leds[0].rgb, (0, 128, 255))

                # User explicitly turns lights OFF -> display off/on must NOT turn them back on
                comp.set_all(None, state="off")
                srv.record_all_command(None, {"state": "off"})
                self.assertFalse(srv.handle_display_off(schedule_verify=False))
                self.assertFalse(srv.handle_display_on(schedule_resync=False))
                self.assertFalse(mb.get_devices()[0].leds[0].is_on)

                # Explicit HA green command -> simulate LEDKeeper2 turning MB off early before our display-off event
                comp.set_all(None, state="on", rgb=(0, 255, 0), style="Steady")
                srv.record_all_command(None, {"state": "on", "rgb": (0, 255, 0), "style": "Steady"})
                mb.set_all("MSI_MB", state="off")  # LEDKeeper2 raced ahead
                self.assertTrue(srv.handle_display_off(schedule_verify=False))
                self.assertFalse(ram.get_devices()[0].leds[0].is_on)
                self.assertTrue(srv.handle_display_on(schedule_resync=False))
                self.assertTrue(mb.get_devices()[0].leds[0].is_on)
                self.assertEqual(mb.get_devices()[0].leds[0].rgb, (0, 255, 0))
                self.assertTrue(ram.get_devices()[0].leds[0].is_on)
                self.assertEqual(ram.get_devices()[0].leds[0].rgb, (0, 255, 0))

                # If user sends an explicit HA command WHILE screen is off, display-on must NOT overwrite it
                self.assertTrue(srv.handle_display_off(schedule_verify=False))
                comp.set_all(None, state="on", rgb=(255, 255, 0), style="Steady")
                srv.record_all_command(None, {"state": "on", "rgb": (255, 255, 0), "style": "Steady"})
                self.assertFalse(srv.handle_display_on(schedule_resync=False))
                self.assertEqual(mb.get_devices()[0].leds[0].rgb, (255, 255, 0))

                # Verify persisted last_state.json restores exact color on next startup
                comp.set_all(None, state="off")
                self.assertTrue(srv.apply_persisted_last_state())
                self.assertTrue(mb.get_devices()[0].leds[0].is_on)
                self.assertEqual(mb.get_devices()[0].leds[0].rgb, (255, 255, 0))
                self.assertEqual(ram.get_devices()[0].leds[0].rgb, (255, 255, 0))
            finally:
                srv.server_close()
                comp.close()


if __name__ == "__main__":
    unittest.main()
