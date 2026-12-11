"""A small, persistent history of Ethernet port reports."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any, TypedDict

from .dhcp_enrichment import clean_hostname, normalize_lookup_mac
from .hostname_enrichment import dhcp_address_data
from .oui_enrichment import lookup_mac_vendor

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store

    from .mqtt import MqttEthernetUpdate


_LOGGER = logging.getLogger(__name__)
MAX_SIGHTINGS = 1000
SIGHTING_RETENTION = timedelta(days=7)
SAVE_DELAY = 10


class EthernetSighting(TypedDict):
    """The fields stored for one client record."""

    ap_mac: str
    ap_alias: str | None
    mac: str
    port: int
    seen_at: float


def ethernet_sighting_rows(
    hass: HomeAssistant, sightings: list[EthernetSighting],
) -> list[dict[str, Any]]:
    """Return the latest retained report per client location with current metadata."""
    if not sightings:
        return []
    latest_by_location: dict[tuple[str, str, int], EthernetSighting] = {}
    for sighting in sightings:
        client_mac = sighting["mac"]
        ap_mac = sighting["ap_mac"]
        location = (
            normalize_lookup_mac(client_mac) or client_mac,
            normalize_lookup_mac(ap_mac) or ap_mac,
            sighting["port"],
        )
        previous = latest_by_location.get(location)
        if previous is None or sighting["seen_at"] > previous["seen_at"]:
            latest_by_location[location] = sighting
    latest_sightings = latest_by_location.values()

    try:
        dhcp_by_mac = {
            mac: address
            for key, address in dhcp_address_data(hass).items()
            if (mac := normalize_lookup_mac(key)) is not None
        }
    except Exception as err:  # noqa: BLE001 - still show sightings if enrichment fails
        _LOGGER.debug("Unable to read DHCP data for Ethernet sightings: %s", err)
        dhcp_by_mac = {}

    clients: dict[str, dict[str, str | None]] = {}
    for client_mac in dict.fromkeys(sighting["mac"] for sighting in latest_sightings):
        address = dhcp_by_mac.get(normalize_lookup_mac(client_mac) or "", {})
        clients[client_mac] = {
            "ip": address.get("ip") or None,
            "hostname": clean_hostname(address.get("hostname")),
            "vendor": lookup_mac_vendor(client_mac),
        }
    return [{**sighting, **clients[sighting["mac"]]} for sighting in latest_sightings]


class EthernetSightings:
    """Keep sightings in arrival order, with bounded storage and batched writes."""

    def __init__(self, store: Store[list[EthernetSighting]]) -> None:
        self._store = store
        self._rows: list[EthernetSighting] = []
        self._save_scheduled = False
        self._changed = False

    async def async_load(self, now: datetime) -> None:
        """Load retained sightings before starting MQTT."""
        stored = await self._store.async_load()
        if not isinstance(stored, list):
            return
        self._rows = [
            row for row in stored
            if isinstance(row, dict)
            and isinstance(row.get("seen_at"), (int, float))
            and isinstance(row.get("mac"), str)
            and isinstance(row.get("ap_mac"), str)
            and isinstance(row.get("port"), int)
        ]
        self.async_prune(now)
        if len(self._rows) != len(stored):
            self._schedule_save()

    def async_record(
        self, update: MqttEthernetUpdate, *, ap_alias: str | None, now: datetime
    ) -> None:
        """Record each client in the notification at its receipt time."""
        seen_at = now.timestamp()
        self._rows.extend(
            EthernetSighting(
                ap_mac=update.ap_mac, ap_alias=ap_alias, mac=mac,
                port=port, seen_at=seen_at,
            )
            for mac, port in update.clients
        )
        self.async_prune(now)
        self._schedule_save()

    def async_prune(self, now: datetime) -> None:
        """Drop expired rows and rows beyond the capacity limit."""
        cutoff = now.timestamp() - SIGHTING_RETENTION.total_seconds()
        retained = [row for row in self._rows if row["seen_at"] >= cutoff][-MAX_SIGHTINGS:]
        if len(retained) != len(self._rows):
            self._rows = retained
            self._schedule_save()

    def async_rows(self, now: datetime) -> list[EthernetSighting]:
        """Read the retained sightings, newest arrival first."""
        self.async_prune(now)
        return list(reversed(self._rows))

    async def async_flush(self) -> None:
        """Wait for the latest snapshot to be stored on integration unload."""
        if self._changed:
            await self._store.async_save(self._rows_for_save())
            self._changed = False

    def _schedule_save(self) -> None:
        self._changed = True
        if not self._save_scheduled:
            self._save_scheduled = True
            self._store.async_delay_save(self._rows_for_save, SAVE_DELAY)

    def _rows_for_save(self) -> list[EthernetSighting]:
        self._save_scheduled = False
        return self._rows.copy()
