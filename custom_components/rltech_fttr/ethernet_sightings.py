"""A small, persistent history of Ethernet port reports."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from homeassistant.helpers.storage import Store

    from .mqtt import MqttEthernetUpdate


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
