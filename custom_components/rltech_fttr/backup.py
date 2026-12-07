"""Coordinate scheduled and manual backups of an OLT."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time
import logging
from math import ceil
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.util import dt as dt_util

from .api import AccountBusyError, AuthenticationError, RltechClient
from .backup_archive import backup_history, save_backup
from .const import (
    CONF_BACKUP_RETENTION,
    CONF_BACKUP_TIME,
    CONF_CONFIGURATION_BACKUPS,
    CONF_NIGHTLY_BACKUP,
    DEFAULT_BACKUP_RETENTION,
    DEFAULT_BACKUP_TIME,
    SIGNAL_BACKUP_COMPLETED,
)
from .identifiers import object_id_slug

_LOGGER = logging.getLogger(__name__)
_MANUAL_COOLDOWN = 60
_RETRY_DELAY = 15 * 60


class RltechBackup:
    """Keep one backup running per OLT and one retry per night."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: RltechClient,
        *,
        additional_olt: bool = False,
    ) -> None:
        self._hass = hass
        self._client = client
        settings = entry.data.get(CONF_CONFIGURATION_BACKUPS, {})
        self._nightly = settings.get(CONF_NIGHTLY_BACKUP, False)
        self._when = time.fromisoformat(settings.get(CONF_BACKUP_TIME, DEFAULT_BACKUP_TIME))
        self._retention = settings.get(CONF_BACKUP_RETENTION, DEFAULT_BACKUP_RETENTION)
        self.host = urlsplit(client.base_url).hostname or "olt"
        # Preserve the existing primary archive path. Encode additional hosts
        # without slug collisions and keep their paths separate from the primary.
        directory_name = (
            f"olt-{quote(self.host, safe='')}" if additional_olt else object_id_slug(self.host)
        )
        self._directory = Path(hass.config.path(
            "rltech_fttr_backups", f"{directory_name}_{entry.entry_id}",
        ))
        self.signal = f"{SIGNAL_BACKUP_COMPLETED}_{entry.entry_id}_{self.host}"
        self.last_success: datetime | None = None
        self._schedule_unsub: CALLBACK_TYPE | None = None
        self._retry_unsub: CALLBACK_TYPE | None = None
        self._active: asyncio.Task[None] | None = None
        self._last_manual_start: float | None = None
        self._last_nightly_date: date | None = None
        self._last_nightly_success: date | None = None
        self._history_loaded = False
        self._stopping = False

    async def async_load(self) -> None:
        """Restore the previous backup timestamp and completion date."""
        try:
            self.last_success, self._last_nightly_success = await self._hass.async_add_executor_job(
                backup_history, self._directory,
            )
        except OSError:
            _LOGGER.exception("Unable to read the RLTech backup directory for %s", self.host)
        else:
            self._history_loaded = True

    def async_start(self) -> None:
        """Schedule the nightly run in Home Assistant's local timezone."""
        if self._nightly and self._schedule_unsub is None:
            self._schedule_unsub = async_track_time_change(
                self._hass, self._async_nightly,
                hour=self._when.hour, minute=self._when.minute, second=self._when.second,
            )
            now = dt_util.now()
            if (
                self._history_loaded and now.time() >= self._when
                and now.date() != self._last_nightly_success
            ):
                self._hass.async_create_task(self._async_nightly(now), "RLTech backup catch-up")

    async def async_stop(self) -> None:
        """Cancel callbacks and let any accepted backup finish before unload."""
        self._stopping = True
        if self._schedule_unsub is not None:
            self._schedule_unsub()
            self._schedule_unsub = None
        self._cancel_retry()
        if self._active is not None:
            await asyncio.shield(asyncio.gather(self._active, return_exceptions=True))
        try:
            await self._client.close_session(async_get_clientsession(self._hass))
        except Exception:  # noqa: BLE001 - finish unloading after a logout failure
            _LOGGER.warning("Unable to close the RLTech backup session for %s", self.host)

    async def async_run(self, *, nightly_date: date | None = None) -> None:
        """Start one backup or report why the request could not start."""
        if self._stopping:
            raise HomeAssistantError("The RLTech integration is unloading")
        if self._active is not None and not self._active.done():
            raise HomeAssistantError("Backup already running")
        if nightly_date is None:
            now = monotonic()
            if self._last_manual_start is not None:
                remaining = ceil(_MANUAL_COOLDOWN - (now - self._last_manual_start))
                if remaining > 0:
                    raise HomeAssistantError(f"Try again in {remaining} seconds")
            self._last_manual_start = now
        self._active = self._hass.async_create_task(
            self._async_backup(nightly_date), "RLTech configuration backup",
        )
        await asyncio.shield(self._active)

    async def _async_backup(self, nightly_date: date | None) -> None:
        exports = await self._client.fetch_config_backup(async_get_clientsession(self._hass))
        self.last_success = await self._hass.async_add_executor_job(
            save_backup, self._directory, exports, self._retention,
            nightly_date or self._last_nightly_success,
        )
        if nightly_date is not None:
            self._last_nightly_success = nightly_date
            self._cancel_retry()
        async_dispatcher_send(self._hass, self.signal)

    def _cancel_retry(self) -> None:
        if self._retry_unsub is not None:
            self._retry_unsub()
            self._retry_unsub = None

    async def _async_nightly(self, now: datetime) -> None:
        nightly_date = now.date()
        if nightly_date in (self._last_nightly_date, self._last_nightly_success):
            return
        self._last_nightly_date = nightly_date
        self._cancel_retry()
        await self._async_scheduled_run(nightly_date, retry=True)

    async def _async_scheduled_run(self, nightly_date: date, *, retry: bool) -> None:
        if self._active is not None and not self._active.done():
            await asyncio.shield(asyncio.gather(self._active, return_exceptions=True))
        if (
            self._stopping or nightly_date == self._last_nightly_success
            or nightly_date != self._last_nightly_date
        ):
            return
        try:
            await self.async_run(nightly_date=nightly_date)
        except AuthenticationError:
            _LOGGER.warning(
                "Unable to authenticate for the scheduled RLTech backup of %s", self.host,
            )
        except Exception as err:  # noqa: BLE001 - a failed backup must not affect polling
            if isinstance(err, AccountBusyError):
                _LOGGER.info(
                    "Scheduled RLTech backup of %s could not start because its UI is busy", self.host,
                )
            else:
                _LOGGER.warning("Scheduled RLTech backup of %s failed: %s", self.host, err)
            if retry and not self._stopping and self._last_nightly_date == nightly_date:
                async def retry_nightly(_now: datetime) -> None:
                    if nightly_date != self._last_nightly_date:
                        return
                    self._retry_unsub = None
                    await self._async_scheduled_run(nightly_date, retry=False)

                self._retry_unsub = async_call_later(self._hass, _RETRY_DELAY, retry_nightly)
