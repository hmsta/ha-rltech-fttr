"""Device registry lookups across supported Home Assistant releases."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceEntry, DeviceRegistry


def registered_device(
    registry: DeviceRegistry, identifier: tuple[str, str], entry_id: str,
) -> DeviceEntry | None:
    """Look up a device by identifier within its config entry, when supported."""
    if (lookup := getattr(registry, "async_get_device_by_identifier", None)) is not None:
        return lookup(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})


def devices_with_connection(
    registry: DeviceRegistry, connection: tuple[str, str],
) -> list[DeviceEntry]:
    """Find MAC owners across config entries to preserve the collision guard."""
    if (lookup := getattr(registry, "async_get_devices", None)) is not None:
        return lookup(connections={connection})
    device = registry.async_get_device(connections={connection})
    return [device] if device is not None else []
