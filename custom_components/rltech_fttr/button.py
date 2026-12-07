"""Button entities for RLTech FTTR."""

from __future__ import annotations

import asyncio
import logging
import time

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import AccountBusyError, RltechError
from .const import CONF_BASE_URL, DOMAIN
from .coordinator import RltechCoordinator
from .entity import RltechEntity, _base_url_to_host, child_device_info, controller_device_info
from .identifiers import child_entity_object_id, child_entity_unique_id, controller_sensor_object_id
from .models import RltechAp

_LOGGER = logging.getLogger(__name__)
REBOOT_COOLDOWN_SECONDS = 60


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the controller backup button and the AP reboot buttons."""
    coordinator: RltechCoordinator = hass.data[DOMAIN][entry.entry_id]
    known_aps: set[str] = set()
    async_add_entities([RltechBackupButton(entry, coordinator)])

    def add_dynamic_entities() -> None:
        if coordinator.data is None:
            return
        new_entities: list[RltechApRebootButton] = []
        for hardware_id in coordinator.child_identities.managed_aps(coordinator.data.aps):
            if hardware_id in known_aps:
                continue
            known_aps.add(hardware_id)
            new_entities.append(RltechApRebootButton(entry, coordinator, hardware_id))
        if new_entities:
            async_add_entities(new_entities)

    add_dynamic_entities()
    entry.async_on_unload(coordinator.async_add_listener(add_dynamic_entities))


class RltechBackupButton(RltechEntity, ButtonEntity):
    """Download the OLT configuration on demand."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "backup_now"
    _attr_icon = "mdi:content-save-outline"

    def __init__(self, entry: ConfigEntry, coordinator: RltechCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"{entry.entry_id}_backup_now"
        host = _base_url_to_host(entry.data[CONF_BASE_URL])
        self.entity_id = f"button.{controller_sensor_object_id(host, 'backup_now')}"

    @property
    def device_info(self):
        return controller_device_info(self.config_entry)

    async def async_press(self) -> None:
        """Run a manual backup under the same limits as the nightly job."""
        try:
            await self.coordinator.backup.async_run(manual=True)
        except AccountBusyError as err:
            raise HomeAssistantError("The OLT web UI is already in use. Try again later.") from err
        except HomeAssistantError:
            raise
        except RltechError as err:
            raise HomeAssistantError(f"Unable to back up the OLT: {err}") from err
        except Exception as err:
            _LOGGER.exception("Unable to back up the RLTech controller")
            raise HomeAssistantError("Unable to back up the OLT. See the HA log.") from err


class RltechApRebootButton(RltechEntity, ButtonEntity):
    """Button to reboot one managed AP."""

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "ap_reboot"

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        hardware_id: str,
    ) -> None:
        super().__init__(entry, coordinator)
        self._hardware_id = hardware_id
        self._attr_unique_id = child_entity_unique_id(entry.entry_id, hardware_id, "reboot")
        self.entity_id = f"button.{child_entity_object_id(hardware_id, 'reboot')}"
        self._reboot_lock = asyncio.Lock()
        self._last_reboot_request: float | None = None

    @property
    def available(self) -> bool:
        ap = self._ap
        return (
            super().available
            and ap is not None
            and self.coordinator.ap_direct_action_unavailable_reason(ap.mac) is None
        )

    @property
    def device_info(self):
        ap = self._ap
        detail = (
            self.coordinator.data.onu_for_ap(ap)
            if self.coordinator.data is not None
            else None
        )
        return child_device_info(
            self.coordinator.hass,
            self.config_entry,
            self._hardware_id,
            ap,
            source_host=detail.source_host if detail else None,
        )

    async def async_press(self) -> None:
        """Reboot the AP."""
        if self._reboot_lock.locked():
            raise HomeAssistantError("AP reboot is already in progress")
        if (
            self._last_reboot_request is not None
            and time.monotonic() - self._last_reboot_request
            < REBOOT_COOLDOWN_SECONDS
        ):
            raise HomeAssistantError("AP reboot was already requested recently")
        session = async_get_clientsession(self.coordinator.hass)
        async with self._reboot_lock:
            ap = self._ap
            if ap is None:
                raise HomeAssistantError("AP has no unambiguous inventory record")
            if (
                reason := self.coordinator.ap_direct_action_unavailable_reason(ap.mac)
            ) is not None:
                raise HomeAssistantError(reason)
            try:
                await self.coordinator.client.reboot_ap(session, ap)
            except RltechError as err:
                raise HomeAssistantError(f"Unable to reboot RLTech AP: {err}") from err
            except Exception as err:
                _LOGGER.exception("Unexpected RLTech AP reboot failure")
                raise HomeAssistantError(f"Unable to reboot RLTech AP: {err}") from err
            self._last_reboot_request = time.monotonic()

    @property
    def _ap(self) -> RltechAp | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.child_identities.managed_aps(
            self.coordinator.data.aps
        ).get(self._hardware_id)
