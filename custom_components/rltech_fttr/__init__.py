"""RLTech FTTR integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from urllib.parse import urlsplit

from homeassistant.components.http import StaticPathConfig
from homeassistant.components.lovelace.const import (
    CONF_RESOURCE_TYPE_WS,
    LOVELACE_DATA,
    MODE_STORAGE,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    AP_CARD_FILENAME,
    AP_CARD_URL,
    CONF_BASE_URL,
    DOMAIN,
    ETHERNET_CARD_FILENAME,
    ETHERNET_CARD_URL,
    PLATFORMS,
    STATION_CARD_FILENAME,
    STATION_CARD_URL,
)
from .coordinator import (
    RltechCoordinator,
    async_clear_ap_ip_conflict_issues,
    build_client,
)
from .device_registry_compat import registered_device
from .entity import controller_device_info
from .ethernet_sightings import EthernetSighting, EthernetSightings
from .oui_enrichment import async_load_oui
from .websocket import async_setup_websocket

_LOGGER = logging.getLogger(__name__)
_STATIC_REGISTERED = False
_CARD_RESOURCE_FILES = {
    STATION_CARD_URL: STATION_CARD_FILENAME,
    AP_CARD_URL: AP_CARD_FILENAME,
    ETHERNET_CARD_URL: ETHERNET_CARD_FILENAME,
}


@callback
def _remove_obsolete_primary_legacy_device(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: RltechCoordinator,
) -> None:
    """Merge and remove the old duplicate device for the configured primary OLT."""
    base_url = str(entry.data.get(CONF_BASE_URL, ""))
    parsed = urlsplit(base_url)
    host = parsed.hostname or parsed.netloc.split(":", 1)[0] or base_url
    if not host:
        return
    device_registry = dr.async_get(hass)
    canonical = registered_device(
        device_registry, (DOMAIN, entry.entry_id), entry.entry_id,
    )
    duplicate = registered_device(
        device_registry, (DOMAIN, f"{entry.entry_id}_legacy_olt_{host}"), entry.entry_id,
    )
    if canonical is None or duplicate is None:
        return
    source = coordinator.data.legacy_sources.get(host) if coordinator.data else None
    status = source.olt_status if source is not None else None
    metadata = {
        "manufacturer": (
            status.manufacturer
            if status and status.manufacturer
            else duplicate.manufacturer
        ),
        "model": (
            status.gateway_type
            if status and status.gateway_type
            else duplicate.model
        ),
        "hw_version": (
            status.hardware_version
            if status and status.hardware_version
            else duplicate.hw_version
        ),
        "sw_version": (
            status.software_version
            if status and status.software_version
            else duplicate.sw_version
        ),
        "serial_number": (
            status.serial_number
            if status and status.serial_number
            else duplicate.serial_number
        ),
    }
    updates = {key: value for key, value in metadata.items() if value is not None}
    if updates:
        device_registry.async_update_device(canonical.id, **updates)
    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_device(
        entity_registry,
        duplicate.id,
        include_disabled_entities=True,
    ):
        entity_registry.async_remove(entity.entity_id)
    device_registry.async_remove_device(duplicate.id)
    _LOGGER.info("Removed obsolete duplicate primary OLT device for %s", host)


def _get_lovelace_data(hass: HomeAssistant):
    """Return Lovelace data across supported Home Assistant versions."""
    return hass.data.get(LOVELACE_DATA) or hass.data.get("lovelace")


@callback
def _lovelace_resource_collection(lovelace_data):
    """Return the Lovelace resource collection from dataclass or legacy dict data."""
    if lovelace_data is None:
        return None
    if isinstance(lovelace_data, dict):
        return lovelace_data.get("resources")
    return getattr(lovelace_data, "resources", None)


@callback
def _lovelace_resource_mode(lovelace_data) -> str | None:
    """Return the Lovelace resource mode from dataclass or legacy dict data."""
    if lovelace_data is None:
        return None
    if isinstance(lovelace_data, dict):
        return lovelace_data.get("resource_mode") or lovelace_data.get("mode")
    return getattr(lovelace_data, "resource_mode", None)


def _card_resource_version(url: str) -> str:
    """Return a cache-busting version for a bundled card resource."""
    filename = _CARD_RESOURCE_FILES[url]
    path = Path(__file__).parent / "www" / filename
    return str(int(path.stat().st_mtime))


def _versioned_card_resource_url(url: str) -> str:
    """Return card resource URL with a cache-busting query parameter."""
    return f"{url}?v={_card_resource_version(url)}"


async def _ensure_lovelace_card_resources(hass: HomeAssistant) -> None:
    """Register bundled custom cards with Lovelace storage resources."""
    lovelace_data = _get_lovelace_data(hass)
    resources = _lovelace_resource_collection(lovelace_data)
    if resources is None:
        _LOGGER.debug("Lovelace resources are not available yet")
        return

    if _lovelace_resource_mode(lovelace_data) != MODE_STORAGE:
        _LOGGER.info(
            "Lovelace resources are not in storage mode; add RLTech FTTR card "
            "resources manually in Lovelace YAML configuration"
        )
        return

    try:
        await resources.async_get_info()
    except Exception:
        _LOGGER.exception("Unable to load Lovelace resources")
        return

    existing_by_base_url = {
        str(item.get(CONF_URL, "")).split("?", 1)[0]: item
        for item in resources.async_items()
    }
    for url in _CARD_RESOURCE_FILES:
        resource_url = _versioned_card_resource_url(url)
        if existing := existing_by_base_url.get(url):
            if existing.get(CONF_URL) != resource_url:
                await resources.async_update_item(
                    existing["id"],
                    {CONF_RESOURCE_TYPE_WS: "module", CONF_URL: resource_url},
                )
                _LOGGER.info(
                    "Updated RLTech FTTR Lovelace resource: %s", resource_url
                )
            continue
        await resources.async_create_item(
            {CONF_RESOURCE_TYPE_WS: "module", CONF_URL: resource_url}
        )
        _LOGGER.info("Registered RLTech FTTR Lovelace resource: %s", resource_url)


def _ethernet_sightings_store(
    hass: HomeAssistant, entry_id: str,
) -> Store[list[EthernetSighting]]:
    """Return the private history store for one RLTech FTTR entry."""
    return Store(
        hass, 1, f"{DOMAIN}.ethernet_sightings.{entry_id}",
        private=True, atomic_writes=True,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up RLTech FTTR from a config entry."""
    global _STATIC_REGISTERED
    if not _STATIC_REGISTERED:
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(url, str(Path(__file__).parent / "www" / filename), True)
                for url, filename in _CARD_RESOURCE_FILES.items()
            ]
        )
        await _ensure_lovelace_card_resources(hass)
        async_setup_websocket(hass)
        _STATIC_REGISTERED = True

    client = build_client(entry)
    store = _ethernet_sightings_store(hass, entry.entry_id)
    ethernet_sightings = EthernetSightings(store)
    coordinator = RltechCoordinator(hass, entry, client, ethernet_sightings)
    await async_load_oui()
    await coordinator.async_config_entry_first_refresh()
    await asyncio.gather(*(backup.async_load() for backup in coordinator.backups.values()))
    try:
        await ethernet_sightings.async_load(dt_util.utcnow())
    except (HomeAssistantError, OSError):
        store.make_read_only()
        _LOGGER.exception("Unable to load Ethernet sightings history")
    await coordinator.async_start_station_aging()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    _remove_obsolete_primary_legacy_device(hass, entry, coordinator)
    registry = dr.async_get(hass)
    # Register the parent before the sensor and button platforms need its ID.
    if (register := getattr(registry, "async_get_or_create_from_info", None)) is not None:
        if registered_device(registry, (DOMAIN, entry.entry_id), entry.entry_id) is None:
            register(
                config_entry_id=entry.entry_id,
                device_info=controller_device_info(
                    entry, coordinator.data.olt_status if coordinator.data else None,
                ),
            )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_start_mqtt()
    for backup in coordinator.backups.values():
        backup.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an RLTech FTTR config entry."""
    coordinator: RltechCoordinator = hass.data[DOMAIN][entry.entry_id]
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False
    await asyncio.gather(*(backup.async_stop() for backup in coordinator.backups.values()))
    with contextlib.suppress(Exception):
        await coordinator.async_stop_mqtt()
    with contextlib.suppress(Exception):
        await coordinator.async_stop_station_aging()
    hass.data[DOMAIN].pop(entry.entry_id)
    try:
        await coordinator.ethernet_sightings.async_flush()
    except (HomeAssistantError, OSError):
        _LOGGER.exception("Unable to save Ethernet sightings history")
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up persistent issues and Ethernet history for the removed entry."""
    async_clear_ap_ip_conflict_issues(hass, entry.entry_id)
    await _ethernet_sightings_store(hass, entry.entry_id).async_remove()
