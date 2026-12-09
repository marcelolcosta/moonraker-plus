"""Device registry lookup for a config entry's printer device."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN


def printer_device(hass: HomeAssistant, entry: ConfigEntry) -> dr.DeviceEntry | None:
    """The printer's device, owned by this entry.

    async_get_device_by_identifier (HA 2026.12+) replaces async_get_device, which is
    deprecated because identifiers are no longer unique across config entries.
    """
    reg = dr.async_get(hass)
    identifier = (DOMAIN, entry.unique_id or entry.entry_id)
    if hasattr(reg, "async_get_device_by_identifier"):
        return reg.async_get_device_by_identifier(identifier, entry.entry_id)
    return reg.async_get_device(identifiers={identifier})  # older HA
