"""Base entities for RLTech FTTR."""

from __future__ import annotations

from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_BASE_URL, DOMAIN
from .ap_device_registry import ap_parent_identifier
from .coordinator import RltechCoordinator
from .identifiers import child_device_identifier
from .models import RltechAp, RltechOltStatus


class RltechEntity(CoordinatorEntity[RltechCoordinator]):
    """Base coordinator entity."""

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, coordinator: RltechCoordinator) -> None:
        super().__init__(coordinator)
        self.config_entry = entry

    @property
    def available(self) -> bool:
        """Keep last known values visible across temporary poll failures."""
        return self.coordinator.data is not None


def _base_url_to_host(value: str) -> str:
    """Return the host portion of a normalized base URL."""
    parsed = urlsplit(value)
    return parsed.hostname or parsed.netloc.split(":", 1)[0] or value


def controller_device_info(
    entry: ConfigEntry,
    status: RltechOltStatus | None = None,
) -> DeviceInfo:
    """Return controller device info."""
    base_url = entry.data[CONF_BASE_URL].rstrip("/")
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=status.manufacturer if status and status.manufacturer else "RLTech",
        name=f"RLTech OLT {_base_url_to_host(base_url)}",
        model=status.gateway_type if status else None,
        hw_version=status.hardware_version if status else None,
        sw_version=status.software_version if status else None,
        serial_number=status.serial_number if status else None,
        configuration_url=base_url,
    )


def legacy_olt_device_info(
    entry: ConfigEntry,
    host: str,
    status: RltechOltStatus | None = None,
    *,
    via_controller: bool = True,
) -> DeviceInfo:
    """Return device info for an additional legacy port-80 OLT source."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_legacy_olt_{host}")},
        manufacturer=status.manufacturer if status and status.manufacturer else "RLTech",
        name=f"RLTech OLT {host}",
        model=status.gateway_type if status else None,
        hw_version=status.hardware_version if status else None,
        sw_version=status.software_version if status else None,
        serial_number=status.serial_number if status else None,
        configuration_url=f"http://{host}",
        via_device=(DOMAIN, entry.entry_id) if via_controller else None,
    )


def child_device_info(
    hass: HomeAssistant,
    entry: ConfigEntry,
    hardware_id: str,
    ap: RltechAp | None,
    *,
    source_host: str | None = None,
) -> DeviceInfo:
    """Register AP and ONU capabilities against the same device identifier."""
    identifiers = {(DOMAIN, child_device_identifier(entry.entry_id, hardware_id))}
    info = DeviceInfo(identifiers=identifiers)
    registry = dr.async_get(hass)
    existing = registry.async_get_device(identifiers=identifiers)
    if source_host or existing is None or existing.via_device_id is None:
        info["via_device"] = (
            DOMAIN,
            ap_parent_identifier(
                entry.entry_id,
                _base_url_to_host(entry.data[CONF_BASE_URL]),
                source_host,
            ),
        )
    if ap is not None:
        connections = {(dr.CONNECTION_NETWORK_MAC, ap.mac)}
        mac_owner = registry.async_get_device(connections=connections)
        if mac_owner is None or (existing is not None and mac_owner.id == existing.id):
            info["connections"] = connections
        info.update(
            manufacturer="RLTech",
            name=f"RLTech AP {ap.alias or hardware_id}",
            model=ap.model,
            sw_version=ap.version,
            serial_number=ap.sn,
            configuration_url=urlunsplit(("http", ap.ip, "", "", "")) if ap.ip else None,
        )
    elif existing is None:
        info.update(
            manufacturer="RLTech",
            name=f"RLTech ONU {hardware_id}",
            serial_number=hardware_id,
        )
    return info
