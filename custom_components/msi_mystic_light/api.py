"""Async HTTP client for communicating with the MSI Mystic Light Bridge."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import DEFAULT_TIMEOUT


class MysticLightApiError(Exception):
    """Base exception for MSI Mystic Light Bridge API errors."""


class CannotConnectError(MysticLightApiError):
    """Raised when the bridge cannot be reached."""


class InvalidAuthError(MysticLightApiError):
    """Raised when the bridge rejects the API token."""


class MysticLightApiClient:
    """Async REST client for the companion MSI Mystic Light Bridge."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        token: str | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> None:
        self._session = session
        self.host = host
        self.port = port
        self._token = (token or "").strip() or None
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    @property
    def base_url(self) -> str:
        """Return the base HTTP URL of the bridge."""
        return f"http://{self.host}:{self.port}"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            async with self._session.request(
                method,
                url,
                json=json_body,
                headers=self._headers(),
                timeout=self._timeout,
            ) as resp:
                if resp.status == 401:
                    raise InvalidAuthError("Invalid or missing API token")
                try:
                    data = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError) as err:
                    text = await resp.text()
                    raise MysticLightApiError(
                        f"Bridge returned non-JSON response (HTTP {resp.status}): {text[:200]}"
                    ) from err

                if resp.status >= 400:
                    msg = data.get("error") if isinstance(data, dict) else str(data)
                    raise MysticLightApiError(f"Bridge HTTP {resp.status}: {msg}")

                if not isinstance(data, dict):
                    raise MysticLightApiError("Bridge returned unexpected JSON payload")
                return data
        except InvalidAuthError:
            raise
        except MysticLightApiError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise CannotConnectError(
                f"Unable to connect to MSI Mystic Light Bridge at {self.base_url}: {err}"
            ) from err

    async def async_get_health(self) -> dict[str, Any]:
        """Fetch bridge health metadata."""
        return await self._request("GET", "/api/health")

    async def async_get_state(self) -> dict[str, Any]:
        """Fetch full bridge, device, and LED zone state."""
        return await self._request("GET", "/api/state")

    async def async_refresh_hardware(self) -> dict[str, Any]:
        """Ask the bridge to re-enumerate hardware devices and return updated state."""
        return await self._request("POST", "/api/refresh", json_body={})

    async def async_set_led(
        self,
        device_id: str,
        led_index: int,
        *,
        state: str | None = None,
        rgb: tuple[int, int, int] | list[int] | None = None,
        style: str | None = None,
        brightness: int | None = None,
        brightness_pct: float | None = None,
        speed: int | None = None,
    ) -> dict[str, Any]:
        """Update a single LED zone on a specific device."""
        payload: dict[str, Any] = {}
        if state is not None:
            payload["state"] = state
        if rgb is not None:
            payload["rgb"] = [int(rgb[0]), int(rgb[1]), int(rgb[2])]
        if style is not None:
            payload["style"] = style
        if brightness is not None:
            payload["brightness"] = int(brightness)
        if brightness_pct is not None:
            payload["brightness_pct"] = float(brightness_pct)
        if speed is not None:
            payload["speed"] = int(speed)

        encoded_dev = quote(device_id, safe="")
        return await self._request(
            "POST",
            f"/api/devices/{encoded_dev}/leds/{int(led_index)}",
            json_body=payload,
        )

    async def async_set_all(
        self,
        device_id: str | None = None,
        *,
        state: str | None = None,
        rgb: tuple[int, int, int] | list[int] | None = None,
        style: str | None = None,
        brightness: int | None = None,
        brightness_pct: float | None = None,
        speed: int | None = None,
    ) -> dict[str, Any]:
        """Update all LEDs across a specific device or the entire bridge."""
        payload: dict[str, Any] = {}
        if state is not None:
            payload["state"] = state
        if rgb is not None:
            payload["rgb"] = [int(rgb[0]), int(rgb[1]), int(rgb[2])]
        if style is not None:
            payload["style"] = style
        if brightness is not None:
            payload["brightness"] = int(brightness)
        if brightness_pct is not None:
            payload["brightness_pct"] = float(brightness_pct)
        if speed is not None:
            payload["speed"] = int(speed)

        if device_id:
            encoded_dev = quote(device_id, safe="")
            path = f"/api/devices/{encoded_dev}/all"
        else:
            path = "/api/all"
        return await self._request("POST", path, json_body=payload)

    async def async_get_settings(self) -> dict[str, Any]:
        """Fetch MSI Center & bridge toggle settings."""
        return await self._request("GET", "/api/settings")

    async def async_set_setting(
        self,
        key: str,
        value: bool,
        *,
        reload_service: bool = False,
    ) -> dict[str, Any]:
        """Toggle an MSI Center or bridge setting."""
        encoded_key = quote(key, safe="")
        return await self._request(
            "POST",
            f"/api/settings/{encoded_key}",
            json_body={"value": bool(value), "reload_service": bool(reload_service)},
        )
