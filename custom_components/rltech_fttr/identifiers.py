"""Stable identifiers for RLTech FTTR objects."""

from __future__ import annotations

import re
from collections.abc import Iterable

from .models import RltechAp, count_ap_serials, normalize_sn

AP_SENSOR_KEYS = (
    "online",
    "assoc_count",
    "profile",
    "alias",
    "optical_rx_power",
    "optical_tx_power",
    "reg_off_time",
    "last_down_cause",
    "onu_status",
    "source_host",
    "cpu_usage",
    "cpu_temperature",
    "memory_usage",
    "flash_usage",
    "last_boot",
)


def object_id_slug(value: str) -> str:
    """Return a deterministic HA object-id slug."""
    text = re.sub(r"[^a-z0-9_]+", "_", value.lower())
    text = re.sub(r"_+", "_", text).strip("_")
    return text


def controller_sensor_object_id(host: str, key: str) -> str:
    """Return the object ID for a controller-owned sensor."""
    return f"rltech_olt_{object_id_slug(host)}_{key}"


def child_entity_object_id(hardware_id: str, key: str) -> str:
    """Keep the existing AP object ID format for APs and ONUs."""
    return f"rltech_ap_{object_id_slug(hardware_id)}_{key}"


def lan_port_sensor_object_id(host: str, label: str, key: str) -> str:
    """Return the object ID for a LAN/LAN-PON link sensor."""
    return f"rltech_olt_{object_id_slug(host)}_{object_id_slug(label)}_{key}"


def child_device_identifier(entry_id: str, hardware_id: str) -> str:
    """Return the common device identifier for an AP or ONU."""
    return f"{entry_id}_ap_{hardware_id}"


def child_entity_unique_id(entry_id: str, hardware_id: str, key: str) -> str:
    """Return the stable ID for a device capability."""
    return f"{child_device_identifier(entry_id, hardware_id)}_{key}"


class ChildDeviceIdentities:
    """Resolve normalized serials to the original HA registry identity."""

    def __init__(self, entry_id: str, registry_identifiers: Iterable[str]) -> None:
        self._hardware_ids: dict[str, set[str]] = {}
        self._last_aps: dict[str, RltechAp] | None = None
        self._managed_aps: dict[str, RltechAp] = {}
        prefix = child_device_identifier(entry_id, "")
        for identifier in registry_identifiers:
            if identifier.startswith(prefix):
                hardware_id = identifier.removeprefix(prefix)
                if (serial := normalize_sn(hardware_id)) is not None:
                    self._hardware_ids.setdefault(serial, set()).add(hardware_id)

    def resolve(self, value: str | None, *, from_ap: bool = False) -> str | None:
        """Reuse a registered identity, or reserve one for this entry lifetime."""
        serial = normalize_sn(value)
        if value is None or serial is None:
            return None
        matches = self._hardware_ids.setdefault(serial, {value if from_ap else serial})
        if len(matches) == 1:
            return next(iter(matches))
        # Existing APs with ambiguous normalized identities may keep their exact ID.
        return value if from_ap and value in matches else None

    def managed_aps(self, aps: dict[str, RltechAp]) -> dict[str, RltechAp]:
        """Bind each registered identity to its current unambiguous AP row."""
        if aps is not self._last_aps:
            counts = count_ap_serials(aps.values())
            self._managed_aps = {
                hardware_id: ap
                for ap in aps.values()
                if (serial := normalize_sn(ap.sn)) is not None
                and counts[serial] == 1
                and (hardware_id := self.resolve(ap.sn, from_ap=True)) is not None
            }
            self._last_aps = aps
        return self._managed_aps
