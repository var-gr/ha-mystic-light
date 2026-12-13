"""Config flow for MSI Mystic Light integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

try:
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # pragma: no cover - fallback for older Home Assistant versions
    from homeassistant.components.zeroconf import ZeroconfServiceInfo  # type: ignore[no-redef]

from .api import CannotConnectError, InvalidAuthError, MysticLightApiClient, MysticLightApiError
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def _build_user_schema(
    host: str = "",
    port: int = DEFAULT_PORT,
    token: str = "",
    scan_interval: int = DEFAULT_SCAN_INTERVAL,
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Required(CONF_PORT, default=port): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Optional(CONF_ACCESS_TOKEN, default=token): str,
            vol.Optional(CONF_SCAN_INTERVAL, default=scan_interval): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL)
            ),
        }
    )


class MsiMysticLightConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for MSI Mystic Light."""

    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._discovered_host: str | None = None
        self._discovered_port: int = DEFAULT_PORT
        self._discovered_name: str = "MSI Mystic Light"
        self._discovered_unique_id: str | None = None
        self._reauth_entry: ConfigEntry | None = None

    async def _async_validate_connection(
        self,
        host: str,
        port: int,
        token: str | None,
    ) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        client = MysticLightApiClient(session=session, host=host, port=port, token=token)
        return await client.async_get_state()

    def _entry_title(self, state: dict[str, Any], host: str) -> str:
        board = state.get("board_model") or "MSI Motherboard"
        hostname = state.get("hostname") or host
        return f"{board} ({hostname})"

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup from the Home Assistant UI."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            token = user_input.get(CONF_ACCESS_TOKEN, "").strip()
            scan_interval = int(user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))

            try:
                state = await self._async_validate_connection(host, port, token)
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except MysticLightApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error validating MSI Mystic Light bridge")
                errors["base"] = "unknown"
            else:
                unique_id = state.get("unique_id") or f"{host}:{port}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: host, CONF_PORT: port}
                )
                return self.async_create_entry(
                    title=self._entry_title(state, host),
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_ACCESS_TOKEN: token,
                    },
                    options={CONF_SCAN_INTERVAL: scan_interval},
                )

        defaults = user_input or {}
        return self.async_show_form(
            step_id="user",
            data_schema=_build_user_schema(
                host=defaults.get(CONF_HOST, ""),
                port=defaults.get(CONF_PORT, DEFAULT_PORT),
                token=defaults.get(CONF_ACCESS_TOKEN, ""),
                scan_interval=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle Zeroconf / mDNS discovery of a bridge on the LAN."""
        host = discovery_info.host
        port = discovery_info.port or DEFAULT_PORT
        props = discovery_info.properties or {}
        unique_id = props.get("unique_id") or f"{host}:{port}"
        board_model = props.get("board_model") or "MSI Motherboard"
        hostname = discovery_info.name.split(".")[0] if discovery_info.name else host

        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})

        self._discovered_host = host
        self._discovered_port = port
        self._discovered_name = f"{board_model} ({hostname})"
        self._discovered_unique_id = unique_id

        self.context["title_placeholders"] = {
            "name": self._discovered_name,
            "host": host,
        }
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a Zeroconf-discovered MSI Mystic Light bridge."""
        errors: dict[str, str] = {}
        assert self._discovered_host is not None

        if user_input is not None:
            token = user_input.get(CONF_ACCESS_TOKEN, "").strip()
            try:
                state = await self._async_validate_connection(
                    self._discovered_host, self._discovered_port, token
                )
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error confirming discovered bridge")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title=self._entry_title(state, self._discovered_host),
                    data={
                        CONF_HOST: self._discovered_host,
                        CONF_PORT: self._discovered_port,
                        CONF_ACCESS_TOKEN: token,
                    },
                    options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL},
                )

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema(
                {vol.Optional(CONF_ACCESS_TOKEN, default=""): str}
            ),
            description_placeholders={
                "name": self._discovered_name,
                "host": self._discovered_host,
                "port": str(self._discovered_port),
            },
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when the bridge API token changes."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user for the updated API token."""
        errors: dict[str, str] = {}
        assert self._reauth_entry is not None

        if user_input is not None:
            token = user_input.get(CONF_ACCESS_TOKEN, "").strip()
            host = self._reauth_entry.data[CONF_HOST]
            port = self._reauth_entry.data.get(CONF_PORT, DEFAULT_PORT)
            try:
                await self._async_validate_connection(host, port, token)
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._reauth_entry,
                    data_updates={CONF_ACCESS_TOKEN: token},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_ACCESS_TOKEN, default=""): str}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow changing host, port, or token without removing entities."""
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        assert entry is not None

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            token = user_input.get(CONF_ACCESS_TOKEN, "").strip()
            try:
                await self._async_validate_connection(host, port, token)
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_ACCESS_TOKEN: token,
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=entry.data.get(CONF_HOST, "")): str,
                    vol.Required(
                        CONF_PORT, default=entry.data.get(CONF_PORT, DEFAULT_PORT)
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                    vol.Optional(
                        CONF_ACCESS_TOKEN, default=entry.data.get(CONF_ACCESS_TOKEN, "")
                    ): str,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return MsiMysticLightOptionsFlow(config_entry)


class MsiMysticLightOptionsFlow(OptionsFlow):
    """Handle options flow for MSI Mystic Light."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage polling interval options."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL])},
            )

        current_interval = self._config_entry.options.get(
            CONF_SCAN_INTERVAL,
            self._config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL, default=current_interval
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                    ),
                }
            ),
        )
