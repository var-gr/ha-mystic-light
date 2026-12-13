"""End-to-end tests for the Home Assistant custom integration against a live bridge."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import IntFlag, StrEnum
import json
from pathlib import Path
import sys
import threading
import types
import unittest
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridge"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from mock_backend import MockBackend
from server import MysticLightHTTPServer


def _install_ha_and_deps_stubs() -> None:
    """Install lightweight stdlib-only stubs for homeassistant, aiohttp, and voluptuous."""
    # --- voluptuous stub ---
    if "voluptuous" not in sys.modules:
        vol = types.ModuleType("voluptuous")

        class Schema:
            def __init__(self, schema: Any) -> None:
                self.schema = schema

            def __call__(self, data: Any) -> Any:
                return data

        class _Marker:
            def __init__(self, key: str, default: Any = None) -> None:
                self.key = key
                self.default = default

            def __hash__(self) -> int:
                return hash(self.key)

            def __eq__(self, other: object) -> bool:
                return self.key == getattr(other, "key", other)

        vol.Schema = Schema  # type: ignore[attr-defined]
        vol.Required = _Marker  # type: ignore[attr-defined]
        vol.Optional = _Marker  # type: ignore[attr-defined]
        vol.All = lambda *args: args  # type: ignore[attr-defined]
        vol.Coerce = lambda t: t  # type: ignore[attr-defined]
        vol.Range = lambda **kw: kw  # type: ignore[attr-defined]
        vol.In = lambda vals: vals  # type: ignore[attr-defined]
        vol.ExactSequence = lambda seq: seq  # type: ignore[attr-defined]
        sys.modules["voluptuous"] = vol

    # --- aiohttp stub backed by real urllib HTTP requests ---
    if "aiohttp" not in sys.modules:
        aiohttp_mod = types.ModuleType("aiohttp")

        class ClientError(Exception):
            pass

        class ContentTypeError(ClientError):
            pass

        class ClientTimeout:
            def __init__(self, total: float = 10) -> None:
                self.total = total

        class _FakeResponse:
            def __init__(self, status: int, raw: bytes) -> None:
                self.status = status
                self._raw = raw

            async def __aenter__(self) -> _FakeResponse:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def json(self, content_type: Any = None) -> Any:
                return json.loads(self._raw.decode("utf-8"))

            async def text(self) -> str:
                return self._raw.decode("utf-8", errors="replace")

        class ClientSession:
            def request(
                self,
                method: str,
                url: str,
                json: Any = None,
                headers: dict[str, str] | None = None,
                timeout: ClientTimeout | None = None,
            ) -> _FakeResponse:
                body = None
                req_headers = dict(headers or {})
                if json is not None:
                    import json as _json

                    body = _json.dumps(json).encode("utf-8")
                    req_headers["Content-Type"] = "application/json"
                req = urllib_request.Request(url, data=body, headers=req_headers, method=method)
                try:
                    with urllib_request.urlopen(req, timeout=(timeout.total if timeout else 10)) as r:
                        return _FakeResponse(r.status, r.read())
                except urllib_error.HTTPError as err:
                    try:
                        return _FakeResponse(err.code, err.read())
                    finally:
                        err.close()
                except OSError as err:
                    raise ClientError(str(err)) from err

        aiohttp_mod.ClientError = ClientError  # type: ignore[attr-defined]
        aiohttp_mod.ContentTypeError = ContentTypeError  # type: ignore[attr-defined]
        aiohttp_mod.ClientTimeout = ClientTimeout  # type: ignore[attr-defined]
        aiohttp_mod.ClientSession = ClientSession  # type: ignore[attr-defined]
        sys.modules["aiohttp"] = aiohttp_mod

    # --- homeassistant stubs ---
    if "homeassistant" in sys.modules:
        return

    def _pkg(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = mod
        return mod

    _pkg("homeassistant")
    _pkg("homeassistant.components")
    _pkg("homeassistant.helpers")
    _pkg("homeassistant.helpers.service_info")

    # homeassistant.const
    ha_const = types.ModuleType("homeassistant.const")

    class Platform(StrEnum):
        LIGHT = "light"
        NUMBER = "number"
        SWITCH = "switch"
        BUTTON = "button"
        SENSOR = "sensor"

    class EntityCategory(StrEnum):
        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"

    ha_const.Platform = Platform  # type: ignore[attr-defined]
    ha_const.EntityCategory = EntityCategory  # type: ignore[attr-defined]
    ha_const.CONF_HOST = "host"  # type: ignore[attr-defined]
    ha_const.CONF_PORT = "port"  # type: ignore[attr-defined]
    ha_const.CONF_ACCESS_TOKEN = "access_token"  # type: ignore[attr-defined]
    sys.modules["homeassistant.const"] = ha_const

    # homeassistant.exceptions
    ha_exc = types.ModuleType("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        pass

    class ConfigEntryAuthFailed(HomeAssistantError):
        pass

    ha_exc.HomeAssistantError = HomeAssistantError  # type: ignore[attr-defined]
    ha_exc.ConfigEntryAuthFailed = ConfigEntryAuthFailed  # type: ignore[attr-defined]
    sys.modules["homeassistant.exceptions"] = ha_exc

    # homeassistant.core
    ha_core = types.ModuleType("homeassistant.core")

    class _ServicesRegistry:
        def __init__(self) -> None:
            self._handlers: dict[tuple[str, str], Any] = {}

        def has_service(self, domain: str, service: str) -> bool:
            return (domain, service) in self._handlers

        def async_register(self, domain: str, service: str, handler: Any, schema: Any = None) -> None:
            self._handlers[(domain, service)] = handler

        def async_remove(self, domain: str, service: str) -> None:
            self._handlers.pop((domain, service), None)

        async def async_call(self, domain: str, service: str, data: dict[str, Any]) -> None:
            call = ServiceCall(domain=domain, service=service, data=data)
            await self._handlers[(domain, service)](call)

    class _ConfigEntriesManager:
        def __init__(self) -> None:
            self._entries: dict[str, Any] = {}
            self.forwarded: list[tuple[str, list[Any]]] = []

        def add(self, entry: Any) -> None:
            self._entries[entry.entry_id] = entry

        def async_entries(self, domain: str) -> list[Any]:
            return [e for e in self._entries.values() if e.domain == domain]

        def async_get_entry(self, entry_id: str) -> Any:
            return self._entries.get(entry_id)

        async def async_forward_entry_setups(self, entry: Any, platforms: list[Any]) -> None:
            self.forwarded.append((entry.entry_id, list(platforms)))

        async def async_unload_platforms(self, entry: Any, platforms: list[Any]) -> bool:
            return True

        async def async_reload(self, entry_id: str) -> None:
            return None

    class HomeAssistant:
        def __init__(self) -> None:
            self.services = _ServicesRegistry()
            self.config_entries = _ConfigEntriesManager()

    @dataclass
    class ServiceCall:
        domain: str
        service: str
        data: dict[str, Any]

    ha_core.HomeAssistant = HomeAssistant  # type: ignore[attr-defined]
    ha_core.ServiceCall = ServiceCall  # type: ignore[attr-defined]
    ha_core.callback = lambda fn: fn  # type: ignore[attr-defined]
    sys.modules["homeassistant.core"] = ha_core

    # homeassistant.config_entries
    ha_ce = types.ModuleType("homeassistant.config_entries")

    class AbortFlow(Exception):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    class ConfigEntry:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(
            self,
            *,
            entry_id: str = "entry_1",
            domain: str = "msi_mystic_light",
            title: str = "MSI",
            data: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None,
            unique_id: str | None = None,
        ) -> None:
            self.entry_id = entry_id
            self.domain = domain
            self.title = title
            self.data = dict(data or {})
            self.options = dict(options or {})
            self.unique_id = unique_id
            self.runtime_data: Any = None
            self._unload_cbs: list[Any] = []

        def add_update_listener(self, cb: Any) -> Any:
            return cb

        def async_on_unload(self, cb: Any) -> None:
            self._unload_cbs.append(cb)

    class ConfigFlow:
        def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cls.domain = domain

        def __init__(self) -> None:
            self.hass: Any = None
            self.context: dict[str, Any] = {}
            self._unique_id: str | None = None
            self._configured_ids: set[str] = set()

        async def async_set_unique_id(self, uid: str) -> None:
            self._unique_id = uid

        def _abort_if_unique_id_configured(self, updates: dict[str, Any] | None = None) -> None:
            if self._unique_id in self._configured_ids:
                raise AbortFlow("already_configured")

        def async_create_entry(self, *, title: str, data: dict[str, Any], options: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data, "options": options or {}}

        def async_show_form(self, *, step_id: str, data_schema: Any = None, errors: dict[str, str] | None = None, description_placeholders: dict[str, str] | None = None) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_update_reload_and_abort(self, entry: Any, *, data_updates: dict[str, Any]) -> dict[str, Any]:
            entry.data.update(data_updates)
            return {"type": "abort", "reason": "reconfigure_successful"}

    class OptionsFlow:
        def async_create_entry(self, *, title: str, data: dict[str, Any]) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

        def async_show_form(self, *, step_id: str, data_schema: Any = None) -> dict[str, Any]:
            return {"type": "form", "step_id": step_id}

    ha_ce.ConfigEntry = ConfigEntry  # type: ignore[attr-defined]
    ha_ce.ConfigFlow = ConfigFlow  # type: ignore[attr-defined]
    ha_ce.ConfigFlowResult = dict  # type: ignore[attr-defined]
    ha_ce.OptionsFlow = OptionsFlow  # type: ignore[attr-defined]
    ha_ce.AbortFlow = AbortFlow  # type: ignore[attr-defined]
    sys.modules["homeassistant.config_entries"] = ha_ce

    # homeassistant.helpers.*
    ha_cv = types.ModuleType("homeassistant.helpers.config_validation")
    ha_cv.string = str  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.config_validation"] = ha_cv

    ha_aio = types.ModuleType("homeassistant.helpers.aiohttp_client")
    ha_aio.async_get_clientsession = lambda hass: sys.modules["aiohttp"].ClientSession()  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.aiohttp_client"] = ha_aio

    ha_dr = types.ModuleType("homeassistant.helpers.device_registry")
    ha_dr.DeviceInfo = dict  # type: ignore[attr-defined]

    class _FakeDeviceRegistry:
        def __init__(self) -> None:
            self.devices: dict[str, Any] = {}

        def async_remove_device(self, device_id: str) -> None:
            self.devices.pop(device_id, None)

    _dev_regs: dict[int, _FakeDeviceRegistry] = {}

    def _dr_get(hass: Any) -> _FakeDeviceRegistry:
        return _dev_regs.setdefault(id(hass), _FakeDeviceRegistry())

    def _dr_entries_for_entry(reg: _FakeDeviceRegistry, entry_id: str) -> list[Any]:
        return [d for d in reg.devices.values() if entry_id in getattr(d, "config_entries", {entry_id})]

    ha_dr.async_get = _dr_get  # type: ignore[attr-defined]
    ha_dr.async_entries_for_config_entry = _dr_entries_for_entry  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.device_registry"] = ha_dr

    ha_er = types.ModuleType("homeassistant.helpers.entity_registry")

    class _FakeEntityRegistry:
        def __init__(self) -> None:
            self.entities: dict[str, Any] = {}

        def async_remove(self, entity_id: str) -> None:
            self.entities.pop(entity_id, None)

    _ent_regs: dict[int, _FakeEntityRegistry] = {}

    def _er_get(hass: Any) -> _FakeEntityRegistry:
        return _ent_regs.setdefault(id(hass), _FakeEntityRegistry())

    def _er_entries_for_entry(reg: _FakeEntityRegistry, entry_id: str) -> list[Any]:
        return [e for e in reg.entities.values() if e.config_entry_id == entry_id]

    def _er_entries_for_device(
        reg: _FakeEntityRegistry, device_id: str, include_disabled_entities: bool = False
    ) -> list[Any]:
        return [e for e in reg.entities.values() if e.device_id == device_id]

    ha_er.async_get = _er_get  # type: ignore[attr-defined]
    ha_er.async_entries_for_config_entry = _er_entries_for_entry  # type: ignore[attr-defined]
    ha_er.async_entries_for_device = _er_entries_for_device  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.entity_registry"] = ha_er

    ha_helpers = sys.modules["homeassistant.helpers"]
    ha_helpers.config_validation = ha_cv  # type: ignore[attr-defined]
    ha_helpers.device_registry = ha_dr  # type: ignore[attr-defined]
    ha_helpers.entity_registry = ha_er  # type: ignore[attr-defined]

    ha_ep = types.ModuleType("homeassistant.helpers.entity_platform")
    ha_ep.AddEntitiesCallback = Any  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.entity_platform"] = ha_ep

    ha_uc = types.ModuleType("homeassistant.helpers.update_coordinator")

    class UpdateFailed(Exception):
        pass

    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, hass: Any, logger: Any, *, name: str, update_interval: Any = None) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data: Any = None
            self.last_update_success = True
            self.request_refresh_calls = 0
            self.refresh_calls = 0

        async def async_config_entry_first_refresh(self) -> None:
            self.data = await self._async_update_data()

        async def async_request_refresh(self) -> None:
            self.request_refresh_calls += 1
            self.data = await self._async_update_data()

        async def async_refresh(self) -> None:
            self.refresh_calls += 1
            self.data = await self._async_update_data()

        def async_set_updated_data(self, data: Any) -> None:
            self.data = data

    class CoordinatorEntity:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

        @property
        def available(self) -> bool:
            return bool(self.coordinator.last_update_success)

    ha_uc.DataUpdateCoordinator = DataUpdateCoordinator  # type: ignore[attr-defined]
    ha_uc.CoordinatorEntity = CoordinatorEntity  # type: ignore[attr-defined]
    ha_uc.UpdateFailed = UpdateFailed  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.update_coordinator"] = ha_uc

    ha_zc = types.ModuleType("homeassistant.helpers.service_info.zeroconf")

    @dataclass
    class ZeroconfServiceInfo:
        host: str
        port: int | None
        name: str
        properties: dict[str, Any]

    ha_zc.ZeroconfServiceInfo = ZeroconfServiceInfo  # type: ignore[attr-defined]
    sys.modules["homeassistant.helpers.service_info.zeroconf"] = ha_zc

    # homeassistant.components.{light, number, button, sensor}
    ha_light = types.ModuleType("homeassistant.components.light")

    class ColorMode(StrEnum):
        RGB = "rgb"

    class LightEntityFeature(IntFlag):
        EFFECT = 4

    class LightEntity:
        pass

    ha_light.ATTR_BRIGHTNESS = "brightness"  # type: ignore[attr-defined]
    ha_light.ATTR_EFFECT = "effect"  # type: ignore[attr-defined]
    ha_light.ATTR_RGB_COLOR = "rgb_color"  # type: ignore[attr-defined]
    ha_light.ColorMode = ColorMode  # type: ignore[attr-defined]
    ha_light.LightEntity = LightEntity  # type: ignore[attr-defined]
    ha_light.LightEntityFeature = LightEntityFeature  # type: ignore[attr-defined]
    sys.modules["homeassistant.components.light"] = ha_light

    ha_num = types.ModuleType("homeassistant.components.number")

    class NumberMode(StrEnum):
        SLIDER = "slider"

    class NumberEntity:
        pass

    ha_num.NumberMode = NumberMode  # type: ignore[attr-defined]
    ha_num.NumberEntity = NumberEntity  # type: ignore[attr-defined]
    sys.modules["homeassistant.components.number"] = ha_num

    ha_btn = types.ModuleType("homeassistant.components.button")
    ha_btn.ButtonEntity = type("ButtonEntity", (), {})  # type: ignore[attr-defined]
    sys.modules["homeassistant.components.button"] = ha_btn

    ha_sw = types.ModuleType("homeassistant.components.switch")
    ha_sw.SwitchEntity = type("SwitchEntity", (), {})  # type: ignore[attr-defined]
    sys.modules["homeassistant.components.switch"] = ha_sw

    ha_sen = types.ModuleType("homeassistant.components.sensor")
    ha_sen.SensorEntity = type("SensorEntity", (), {})  # type: ignore[attr-defined]
    sys.modules["homeassistant.components.sensor"] = ha_sen


_install_ha_and_deps_stubs()

from homeassistant.config_entries import ConfigEntry  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo  # noqa: E402

from custom_components.msi_mystic_light import async_setup_entry, async_unload_entry  # noqa: E402
from custom_components.msi_mystic_light.button import async_setup_entry as setup_buttons  # noqa: E402
from custom_components.msi_mystic_light.config_flow import MsiMysticLightConfigFlow  # noqa: E402
from custom_components.msi_mystic_light.const import DOMAIN, SERVICE_SET_ALL_COLOR, SERVICE_SET_STYLE  # noqa: E402
from custom_components.msi_mystic_light.light import async_setup_entry as setup_lights  # noqa: E402
from custom_components.msi_mystic_light.number import async_setup_entry as setup_numbers  # noqa: E402
from custom_components.msi_mystic_light.sensor import async_setup_entry as setup_sensors  # noqa: E402
from custom_components.msi_mystic_light.switch import async_setup_entry as setup_switches  # noqa: E402


class TestMetadataAndHacs(unittest.TestCase):
    def test_manifest_and_hacs_json(self) -> None:
        comp_dir = ROOT / "custom_components" / "msi_mystic_light"
        manifest = json.loads((comp_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "msi_mystic_light")
        self.assertTrue(manifest["config_flow"])
        self.assertEqual(manifest["requirements"], [])
        self.assertTrue(manifest["version"])
        # Hassfest requires domain, name first, then alphabetical keys
        keys = list(manifest.keys())
        self.assertEqual(keys[:2], ["domain", "name"])
        self.assertEqual(keys[2:], sorted(keys[2:]))

        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertEqual(hacs["name"], "MSI Mystic Light")

        strings = json.loads((comp_dir / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((comp_dir / "translations" / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(strings, en)

        # Verify valid PNG headers for brand assets
        for fname in ("icon.png", "logo.png"):
            raw = (comp_dir / "brand" / fname).read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))


class TestHomeAssistantIntegrationEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = MockBackend()
        self.backend.initialize()
        self.server = MysticLightHTTPServer(("127.0.0.1", 0), self.backend, token="ha-token")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.backend.close()

    def test_config_flow_and_full_entity_lifecycle(self) -> None:
        asyncio.run(self._run_async_flow())

    async def _run_async_flow(self) -> None:
        hass = HomeAssistant()

        # 1. Config flow rejects wrong token
        flow = MsiMysticLightConfigFlow()
        flow.hass = hass
        res_bad = await flow.async_step_user(
            {"host": "127.0.0.1", "port": self.port, "access_token": "wrong", "scan_interval": 10}
        )
        self.assertEqual(res_bad["type"], "form")
        self.assertEqual(res_bad["errors"]["base"], "invalid_auth")

        # 2. Config flow succeeds with valid token
        res_ok = await flow.async_step_user(
            {"host": "127.0.0.1", "port": self.port, "access_token": "ha-token", "scan_interval": 5}
        )
        self.assertEqual(res_ok["type"], "create_entry")
        self.assertEqual(res_ok["data"]["port"], self.port)

        # 3. Zeroconf discovery flow works
        zc_flow = MsiMysticLightConfigFlow()
        zc_flow.hass = hass
        zc_form = await zc_flow.async_step_zeroconf(
            ZeroconfServiceInfo(
                host="127.0.0.1",
                port=self.port,
                name="gaming-pc._msi-mystic-light._tcp.local.",
                properties={"unique_id": "uid-zc-1", "board_model": "PRO X870E-P WIFI"},
            )
        )
        self.assertEqual(zc_form["step_id"], "zeroconf_confirm")
        zc_done = await zc_flow.async_step_zeroconf_confirm({"access_token": "ha-token"})
        self.assertEqual(zc_done["type"], "create_entry")

        # 4. Set up integration entry and platforms
        entry = ConfigEntry(
            entry_id="entry_test_1",
            domain=DOMAIN,
            title=res_ok["title"],
            data=res_ok["data"],
            options=res_ok["options"],
            unique_id="uid-1",
        )
        hass.config_entries.add(entry)
        self.assertTrue(await async_setup_entry(hass, entry))
        self.assertTrue(hass.services.has_service(DOMAIN, SERVICE_SET_ALL_COLOR))
        self.assertTrue(hass.services.has_service(DOMAIN, SERVICE_SET_STYLE))

        lights: list[Any] = []
        numbers: list[Any] = []
        switches: list[Any] = []
        buttons: list[Any] = []
        sensors: list[Any] = []

        await setup_lights(hass, entry, lights.extend)
        await setup_numbers(hass, entry, numbers.extend)
        await setup_switches(hass, entry, switches.extend)
        await setup_buttons(hass, entry, buttons.extend)
        await setup_sensors(hass, entry, sensors.extend)

        self.assertEqual(len(lights), 4)
        self.assertEqual(len(numbers), 4)
        self.assertGreaterEqual(len(switches), 7)
        self.assertEqual(len(buttons), 1)
        self.assertEqual(len(sensors), 1)

        # Toggle built-in MSI Center setting switch (LED Power Saving Mode)
        power_save_sw = next(
            s for s in switches if s.extra_state_attributes["setting_key"] == "led_power_save_mode"
        )
        self.assertTrue(power_save_sw.is_on)
        await power_save_sw.async_turn_off()
        self.assertFalse(power_save_sw.is_on)
        await power_save_sw.async_turn_on()
        self.assertTrue(power_save_sw.is_on)

        # 5. Control a LightEntity (RGB, brightness, effect, off, back on)
        all_sync = lights[0]
        self.assertTrue(all_sync.is_on)
        self.assertNotIn("Off", all_sync.effect_list)

        await all_sync.async_turn_on(rgb_color=(200, 100, 50), brightness=128, effect="Breathing")
        self.assertEqual(all_sync.rgb_color, (200, 100, 50))
        self.assertEqual(all_sync.effect, "Breathing")
        self.assertAlmostEqual(all_sync.brightness, 128, delta=26)

        await all_sync.async_turn_off()
        self.assertFalse(all_sync.is_on)
        self.assertEqual(all_sync.brightness, 0)

        await all_sync.async_turn_on()
        self.assertTrue(all_sync.is_on)
        self.assertEqual(all_sync.effect, "Breathing")
        self.assertEqual(all_sync.rgb_color, (200, 100, 50))

        # 6. Control a Speed NumberEntity
        speed_entity = numbers[0]
        await speed_entity.async_set_native_value(2.0)
        self.assertEqual(speed_entity.native_value, 2.0)

        # 7. Press Refresh ButtonEntity & inspect Diagnostic SensorEntity
        await buttons[0].async_press()
        self.assertEqual(sensors[0].native_value, "mock")
        self.assertEqual(sensors[0].extra_state_attributes["zone_count"], 4)

        # 8. Call custom HA services
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_ALL_COLOR,
            {"device_id": "MSI_MB", "state": "on", "rgb_color": [10, 20, 30], "style": "Steady"},
        )
        for light in lights:
            self.assertTrue(light.is_on)
            self.assertEqual(light.rgb_color, (10, 20, 30))

        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_STYLE,
            {"device_id": "MSI_MB", "led_index": 1, "style": "Rainbow", "speed": 2},
        )
        self.assertEqual(lights[1].effect, "Rainbow")
        self.assertEqual(numbers[1].native_value, 2.0)

        # 9. Clean unload removes services
        self.assertTrue(await async_unload_entry(hass, entry))
        self.assertFalse(hass.services.has_service(DOMAIN, SERVICE_SET_ALL_COLOR))

    def test_instant_all_sync_update_and_single_entity_exposure(self) -> None:
        asyncio.run(self._run_async_single_entity_and_instant())

    async def _run_async_single_entity_and_instant(self) -> None:
        from homeassistant.helpers import device_registry as dr, entity_registry as er

        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="entry_single_1",
            domain=DOMAIN,
            title="MSI",
            data={"host": "127.0.0.1", "port": self.port, "access_token": "ha-token"},
            options={"scan_interval": 10},
            unique_id="uid-single-1",
        )
        hass.config_entries.add(entry)

        # Configure bridge to Single-Entity (All Sync Only) mode with custom name
        self.server.set_exposure_options(
            {
                "ha_exposure_mode": "all_sync_only",
                "expose_speed_controls": False,
                "expose_msi_settings": False,
                "expose_diagnostics": False,
                "all_sync_name": "PC RGB",
            }
        )

        # Seed a stale entity & device to verify automatic pruning on setup/reload
        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
        dev_reg.devices["dev_ram"] = types.SimpleNamespace(id="dev_ram", config_entries={entry.entry_id})
        ent_reg.entities["light.stale_ram"] = types.SimpleNamespace(
            entity_id="light.stale_ram",
            unique_id="stale_uid_ram",
            config_entry_id=entry.entry_id,
            device_id="dev_ram",
        )

        self.assertTrue(await async_setup_entry(hass, entry))
        # Stale RAM entity and empty RAM device should have been pruned
        self.assertNotIn("light.stale_ram", ent_reg.entities)
        self.assertNotIn("dev_ram", dev_reg.devices)

        lights: list[Any] = []
        numbers: list[Any] = []
        switches: list[Any] = []
        buttons: list[Any] = []
        sensors: list[Any] = []
        await setup_lights(hass, entry, lights.extend)
        await setup_numbers(hass, entry, numbers.extend)
        await setup_switches(hass, entry, switches.extend)
        await setup_buttons(hass, entry, buttons.extend)
        await setup_sensors(hass, entry, sensors.extend)

        # Literally ONLY the single custom-named All Sync light entity is created
        self.assertEqual(len(lights), 1)
        self.assertEqual(lights[0].name, "PC RGB")
        self.assertEqual(len(numbers), 0)
        self.assertEqual(len(switches), 0)
        self.assertEqual(len(buttons), 0)
        self.assertEqual(len(sensors), 0)

        # Toggling All Sync OFF must update immediately without hitting HA's debounced async_request_refresh
        coordinator = entry.runtime_data
        await lights[0].async_turn_off()
        self.assertFalse(lights[0].is_on)
        self.assertEqual(coordinator.request_refresh_calls, 0)
        self.assertEqual(coordinator.refresh_calls, 0)

        # Turning back ON updates immediately too
        await lights[0].async_turn_on(rgb_color=(0, 255, 0))
        self.assertTrue(lights[0].is_on)
        self.assertEqual(lights[0].rgb_color, (0, 255, 0))
        self.assertEqual(coordinator.request_refresh_calls, 0)

        self.assertTrue(await async_unload_entry(hass, entry))


if __name__ == "__main__":
    unittest.main()
