"""Synchronize hardware metadata for registered OLT devices."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .ap_device_registry import ap_parent_identifier
from .device_registry_compat import registered_device
from .models import RltechData, RltechOltStatus

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceRegistry


def olt_device_metadata(status: RltechOltStatus | None) -> dict[str, str]:
    """Return reported device fields, omitting unknown values."""
    if status is None:
        return {}
    return {
        key: value
        for key, value in (
            ("model", status.gateway_type),
            ("hw_version", status.hardware_version),
            ("sw_version", status.software_version),
            ("serial_number", status.serial_number),
        )
        if value
    }


def sync_olt_device_metadata(
    registry: DeviceRegistry,
    *,
    controller_identifier: tuple[str, str],
    controller_host: str,
    data: RltechData,
    previous: RltechData | None,
) -> None:
    """Apply fresh port-80 metadata to the main OLT and any additional OLTs."""
    domain, entry_id = controller_identifier
    previous_sources = previous.legacy_sources if previous else {}
    for host, source in data.legacy_sources.items():
        previous_source = previous_sources.get(host)
        if source.last_success is None or (
            previous_source is not None
            and source.last_success == previous_source.last_success
        ):
            continue
        metadata = olt_device_metadata(source.olt_status)
        if not metadata:
            continue
        identifier = ap_parent_identifier(entry_id, controller_host, host)
        device = registered_device(registry, (domain, identifier), entry_id)
        if device is None:
            continue
        updates = {
            key: value for key, value in metadata.items() if getattr(device, key) != value
        }
        if updates:
            registry.async_update_device(device.id, **updates)
