"""Download fresh cloud or translated local status from the integration page."""
from __future__ import annotations

from homeassistant.components.diagnostics import async_redact_data

from .auth import async_create_client
from .const import CONF_DEVICE_ID, DOMAIN

# Export only the status response, never entry data, headers or authentication.
TO_REDACT = {
    "token", "access_token", "refresh_token", "authorization", "Authorization",
    "password", "client_secret", "apikey", "api_key", "emoncms_api_key", "deviceId", "locationId", "ownerId",
    "serialNumber", "serial_number", "latitude", "longitude",
    "local_private_key", "local_certificate", "local_host", "local_device_id",
}


async def async_get_config_entry_diagnostics(hass, entry) -> dict:
    """Request new JSON on every download, independently of cached sensor data.

    Let API errors fail the download instead of exporting stale data as fresh.
    Bypass sensor structure validation so unsupported responses can be inspected.
    """
    coordinator = (hass.data.get(DOMAIN, {}).get(entry.entry_id)
                   if entry.data.get("local_host") else None)
    # Share the running local session, never open a competing diagnostics peer.
    client = coordinator.client if coordinator else await async_create_client(hass, entry.data)
    try:
        response = await client.raw_status(entry.data[CONF_DEVICE_ID])
    finally:
        if entry.data.get("local_host") and coordinator is None:
            await client.async_close()
    return async_redact_data(response, TO_REDACT)
