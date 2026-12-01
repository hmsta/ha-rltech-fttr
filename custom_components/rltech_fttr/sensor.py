"""Sensors for RLTech FTTR."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
from urllib.parse import urlsplit

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_AP_AREA_ID,
    CONF_BASE_URL,
    CONF_ENABLE_HARDWARE_STATUS,
    CONF_ENABLE_MQTT,
    DEFAULT_ENABLE_HARDWARE_STATUS,
    DEFAULT_ENABLE_MQTT,
    DOMAIN,
)
from .ap_device_registry import ap_device_registry_updates, ap_parent_identifier
from .coordinator import RltechCoordinator
from .entity import (
    RltechEntity,
    ap_device_info,
    controller_device_info,
    legacy_olt_device_info,
)
from .identifiers import (
    ap_sensor_object_id,
    ap_sensor_unique_id,
    controller_sensor_object_id,
    lan_port_sensor_object_id,
)
from .models import (
    MQTT_AP_HEALTH_KEYS,
    RltechAp,
    RltechApDetail,
    RltechData,
    RltechLanPonPort,
    RltechLanPort,
    RltechOltStatus,
)

_LOGGER = logging.getLogger(__name__)


def _base_url_to_host(value: str) -> str:
    """Return the host portion of a normalized base URL."""
    parsed = urlsplit(value)
    return parsed.hostname or parsed.netloc.split(":", 1)[0] or value


def _entry_host(entry: ConfigEntry) -> str:
    """Return the configured controller host."""
    return _base_url_to_host(entry.data[CONF_BASE_URL].rstrip("/"))


def _set_entity_object_id(entity: SensorEntity, object_id: str) -> None:
    """Set a stable initial HA entity ID and matching suggested object ID."""
    entity._attr_suggested_object_id = object_id
    entity.entity_id = f"sensor.{object_id}"


@dataclass(frozen=True, kw_only=True)
class RltechSensorDescription(SensorEntityDescription):
    """Description for a controller sensor."""

    value_fn: Callable[[RltechData], int | float | str | datetime | None]


CONTROLLER_SENSORS = (
    RltechSensorDescription(
        key="ap_count",
        translation_key="ap_count",
        icon="mdi:access-point-network",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: len(data.aps),
    ),
    RltechSensorDescription(
        key="online_ap_count",
        translation_key="online_ap_count",
        icon="mdi:wifi-check",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: sum(1 for ap in data.aps.values() if ap.online),
    ),
    RltechSensorDescription(
        key="reported_station_count",
        translation_key="reported_station_count",
        icon="mdi:wifi",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: sum(1 for sta in data.stations.values() if sta.reported_online),
    ),
    RltechSensorDescription(
        key="poll_duration",
        translation_key="poll_duration",
        icon="mdi:timer-outline",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.poll_duration_ms,
    ),
)


@dataclass(frozen=True, kw_only=True)
class OltSensorDescription(SensorEntityDescription):
    """Description for an optional OLT status sensor."""

    value_fn: Callable[[RltechOltStatus], int | float | str | bool | datetime | None]


OLT_SENSORS = (
    OltSensorDescription(
        key="last_boot",
        translation_key="last_boot",
        icon="mdi:restart",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda s: s.last_boot,
    ),
    OltSensorDescription(
        key="cpu_usage",
        translation_key="cpu_usage",
        icon="mdi:cpu-64-bit",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.cpu_usage,
    ),
    OltSensorDescription(
        key="memory_usage",
        translation_key="memory_usage",
        icon="mdi:memory",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.memory_usage,
    ),
)


@dataclass(frozen=True, kw_only=True)
class ApSensorDescription(SensorEntityDescription):
    """Description for an AP sensor."""

    value_fn: Callable[[RltechAp], int | float | str | None]


AP_SENSORS = (
    ApSensorDescription(
        key="online",
        translation_key="ap_online",
        icon="mdi:wifi-check",
        value_fn=lambda ap: "online" if ap.online else "offline" if ap.online is False else None,
    ),
    ApSensorDescription(
        key="assoc_count",
        translation_key="ap_assoc_count",
        icon="mdi:account-network",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda ap: ap.assoc_count,
    ),
    ApSensorDescription(
        key="profile",
        translation_key="ap_profile",
        icon="mdi:wifi-cog",
        value_fn=lambda ap: ap.profile,
    ),
    ApSensorDescription(
        key="alias",
        translation_key="ap_alias",
        icon="mdi:tag-outline",
        value_fn=lambda ap: ap.alias,
    ),
)


@dataclass(frozen=True, kw_only=True)
class ApDetailSensorDescription(SensorEntityDescription):
    """Description for a slow AP detail sensor."""

    value_fn: Callable[[RltechApDetail], int | float | str | datetime | None]


AP_DETAIL_SENSORS = (
    ApDetailSensorDescription(
        key="optical_rx_power",
        translation_key="ap_optical_rx_power",
        icon="mdi:download-network",
        native_unit_of_measurement="dBm",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda detail: detail.optical_rx_power,
    ),
    ApDetailSensorDescription(
        key="optical_tx_power",
        translation_key="ap_optical_tx_power",
        icon="mdi:upload-network",
        native_unit_of_measurement="dBm",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda detail: detail.optical_tx_power,
    ),
    ApDetailSensorDescription(
        key="reg_off_time",
        translation_key="ap_reg_off_time",
        icon="mdi:clock-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.reg_off_time,
    ),
    ApDetailSensorDescription(
        key="last_down_cause",
        translation_key="ap_last_off_reason",
        icon="mdi:alert-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.last_down_cause,
    ),
    ApDetailSensorDescription(
        key="onu_status",
        translation_key="ap_onu_status",
        icon="mdi:lan-connect",
        value_fn=lambda detail: detail.onu_status,
    ),
    ApDetailSensorDescription(
        key="source_host",
        translation_key="ap_source_host",
        icon="mdi:server-network",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.source_host,
    ),
    ApDetailSensorDescription(
        key="cpu_usage",
        translation_key="cpu_usage",
        icon="mdi:cpu-64-bit",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.cpu_usage,
    ),
    ApDetailSensorDescription(
        key="cpu_temperature",
        translation_key="cpu_temperature",
        icon="mdi:thermometer",
        native_unit_of_measurement="°C",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.cpu_temperature,
    ),
    ApDetailSensorDescription(
        key="memory_usage",
        translation_key="memory_usage",
        icon="mdi:memory",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.memory_usage,
    ),
    ApDetailSensorDescription(
        key="flash_usage",
        translation_key="flash_usage",
        icon="mdi:harddisk",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.flash_usage,
    ),
    ApDetailSensorDescription(
        key="last_boot",
        translation_key="last_boot",
        icon="mdi:restart",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda detail: detail.last_boot,
    ),
)

@dataclass(frozen=True, kw_only=True)
class LanPortSensorDescription(SensorEntityDescription):
    """Description for a LAN Ethernet port sensor."""

    value_fn: Callable[[RltechLanPort], int | float | str | None]


LAN_PORT_SENSORS = (
    LanPortSensorDescription(
        key="status",
        translation_key="lan_port_status",
        icon="mdi:ethernet",
        value_fn=lambda p: p.status,
    ),
    LanPortSensorDescription(
        key="rate",
        translation_key="lan_port_rate",
        icon="mdi:speedometer",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.rate,
    ),
    LanPortSensorDescription(
        key="mode",
        translation_key="lan_port_mode",
        icon="mdi:cog-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.mode,
    ),
)


@dataclass(frozen=True, kw_only=True)
class LanPonPortSensorDescription(SensorEntityDescription):
    """Description for a LAN-PON port sensor."""

    value_fn: Callable[[RltechLanPonPort], int | float | str | None]


LANPON_PORT_SENSORS = (
    LanPonPortSensorDescription(
        key="status",
        translation_key="lanpon_port_status",
        icon="mdi:access-point-network",
        value_fn=lambda p: p.status,
    ),
    LanPonPortSensorDescription(
        key="tx_power",
        translation_key="lanpon_port_tx_power",
        icon="mdi:upload-network",
        native_unit_of_measurement="dBm",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.tx_power,
    ),
    LanPonPortSensorDescription(
        key="rx_power",
        translation_key="lanpon_port_rx_power",
        icon="mdi:download-network",
        native_unit_of_measurement="dBm",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.rx_power,
    ),
    LanPonPortSensorDescription(
        key="temperature",
        translation_key="lanpon_port_temperature",
        icon="mdi:thermometer",
        native_unit_of_measurement="°C",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.temperature,
    ),
    LanPonPortSensorDescription(
        key="voltage",
        translation_key="lanpon_port_voltage",
        icon="mdi:flash",
        native_unit_of_measurement="V",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.voltage,
    ),
    LanPonPortSensorDescription(
        key="current",
        translation_key="lanpon_port_current",
        icon="mdi:current-dc",
        native_unit_of_measurement="mA",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.current,
    ),
)


LAN_PORT_SUFFIXES = {
    "status": "link",
    "rate": "rate",
    "mode": "mode",
}


LANPON_PORT_SUFFIXES = {
    "status": "optical",
    "tx_power": "TX power",
    "rx_power": "RX power",
    "temperature": "temperature",
    "voltage": "voltage",
    "current": "current",
}


SENSOR_NAMES = {
    "ap_count": "AP count",
    "online_ap_count": "Online AP count",
    "reported_station_count": "Reported station count",
    "poll_duration": "Poll duration",
    "cpu_usage": "CPU usage",
    "memory_usage": "Memory usage",
    "last_boot": "Last boot",
    "online": "Online",
    "assoc_count": "Associated clients",
    "profile": "Profile",
    "alias": "Alias",
    "optical_rx_power": "Optical RX power",
    "optical_tx_power": "Optical TX power",
    "reg_off_time": "Reg/Off Time",
    "last_down_cause": "Last off reason",
    "onu_status": "ONU status",
    "source_host": "Source host",
    "cpu_temperature": "CPU temperature",
    "flash_usage": "Flash usage",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up RLTech FTTR sensors."""
    coordinator: RltechCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []
    entities.extend(
        RltechControllerSensor(entry, coordinator, description)
        for description in CONTROLLER_SENSORS
    )
    hardware_status_enabled = entry.data.get(
        CONF_ENABLE_HARDWARE_STATUS,
        entry.data.get("enable_olt_status", DEFAULT_ENABLE_HARDWARE_STATUS),
    )
    mqtt_enabled = entry.data.get(CONF_ENABLE_MQTT, DEFAULT_ENABLE_MQTT)
    ap_detail_sensors = tuple(
        description
        for description in AP_DETAIL_SENSORS
        if hardware_status_enabled
        or (mqtt_enabled and description.key in MQTT_AP_HEALTH_KEYS)
    )
    if hardware_status_enabled:
        entities.extend(
            RltechOltStatusSensor(entry, coordinator, description)
            for description in OLT_SENSORS
        )
    async_add_entities(entities)

    known_aps: set[str] = set()
    known_lan_ports: set[int] = set()
    known_lanpon_ports: set[int] = set()
    known_legacy_sources: set[str] = set()
    known_legacy_lan_ports: set[tuple[str, int]] = set()
    known_legacy_lanpon_ports: set[tuple[str, int]] = set()
    last_ap_device_registry_signature: tuple[
        tuple[str, str | None, str | None, str | None], ...
    ] = ()
    ap_device_registry_task: asyncio.Task[None] | None = None
    pending_ap_area_sns: set[str] = set()
    pending_ap_registry_sns: set[str] = set()
    ap_registry_retry_after = 0.0

    @callback
    def add_dynamic_entities() -> None:
        nonlocal ap_device_registry_task
        nonlocal ap_registry_retry_after
        nonlocal last_ap_device_registry_signature
        if coordinator.data is None:
            return
        new_entities = []
        new_aps: list[RltechAp] = []
        for mac, ap in coordinator.data.aps.items():
            if mac in known_aps:
                continue
            if not ap.sn:
                _LOGGER.warning("Skipping AP %s sensors because the AP row has no SN", mac)
                continue
            known_aps.add(mac)
            new_aps.append(ap)
            new_entities.extend(
                RltechApSensor(entry, coordinator, mac, description)
                for description in AP_SENSORS
            )
            if ap_detail_sensors:
                new_entities.extend(
                    RltechApDetailSensor(entry, coordinator, mac, description)
                    for description in ap_detail_sensors
                )
        if hardware_status_enabled:
            for port in coordinator.data.lan_ports:
                if port in known_lan_ports:
                    continue
                known_lan_ports.add(port)
                new_entities.extend(
                    RltechLanPortSensor(entry, coordinator, port, description)
                    for description in LAN_PORT_SENSORS
                )
            for ponid in coordinator.data.lanpon_ports:
                if ponid in known_lanpon_ports:
                    continue
                known_lanpon_ports.add(ponid)
                new_entities.extend(
                    RltechLanPonPortSensor(entry, coordinator, ponid, description)
                    for description in LANPON_PORT_SENSORS
                )
            master_host = _entry_host(entry)
            for host, source in coordinator.data.legacy_sources.items():
                if host == master_host:
                    continue
                if host not in known_legacy_sources:
                    known_legacy_sources.add(host)
                    new_entities.extend(
                        RltechLegacyOltStatusSensor(entry, coordinator, host, description)
                        for description in OLT_SENSORS
                    )
                for port in source.lan_ports:
                    key = (host, port)
                    if key in known_legacy_lan_ports:
                        continue
                    known_legacy_lan_ports.add(key)
                    new_entities.extend(
                        RltechLanPortSensor(
                            entry,
                            coordinator,
                            port,
                            description,
                            source_host=host,
                        )
                        for description in LAN_PORT_SENSORS
                    )
                for ponid in source.lanpon_ports:
                    key = (host, ponid)
                    if key in known_legacy_lanpon_ports:
                        continue
                    known_legacy_lanpon_ports.add(key)
                    new_entities.extend(
                        RltechLanPonPortSensor(
                            entry,
                            coordinator,
                            ponid,
                            description,
                            source_host=host,
                        )
                        for description in LANPON_PORT_SENSORS
                    )
        if new_entities:
            async_add_entities(new_entities)
        pending_ap_area_sns.update(ap.sn for ap in new_aps if ap.sn)
        aps_with_sn = [ap for ap in coordinator.data.aps.values() if ap.sn]
        ap_source_hosts = {
            ap.sn: detail.source_host
            for ap in aps_with_sn
            if (detail := coordinator.data.onu_for_ap(ap)) is not None
            and detail.source_host
            and ap.sn
        }
        ap_device_registry_signature = tuple(
            sorted(
                (
                    ap.sn or "",
                    ap.version,
                    ap.ip,
                    ap_source_hosts.get(ap.sn or ""),
                )
                for ap in aps_with_sn
            )
        )
        signature_changed = (
            ap_device_registry_signature != last_ap_device_registry_signature
        )
        task_running = (
            ap_device_registry_task is not None
            and not ap_device_registry_task.done()
        )
        loop_time = asyncio.get_running_loop().time()
        retry_due = loop_time >= ap_registry_retry_after
        if aps_with_sn and (
            signature_changed
            or (
                (pending_ap_area_sns or pending_ap_registry_sns)
                and not task_running
                and retry_due
            )
        ):
            last_ap_device_registry_signature = ap_device_registry_signature
            ap_registry_retry_after = loop_time + 30

            if signature_changed and task_running:
                ap_device_registry_task.cancel()
            area_sns = set(pending_ap_area_sns)
            attempted_sns = {ap.sn for ap in aps_with_sn if ap.sn}
            known_olt_hosts = set(coordinator.data.legacy_sources)
            known_olt_hosts.add(_entry_host(entry))

            async def sync_ap_device_registry() -> None:
                unresolved = await _async_sync_ap_device_registry(
                    hass,
                    entry,
                    aps_with_sn,
                    area_sns=area_sns,
                    known_olt_hosts=known_olt_hosts,
                    source_hosts=ap_source_hosts,
                )
                pending_ap_area_sns.difference_update(area_sns - unresolved)
                pending_ap_registry_sns.difference_update(attempted_sns)
                pending_ap_registry_sns.update(unresolved)

            ap_device_registry_task = hass.async_create_task(
                sync_ap_device_registry()
            )

    @callback
    def cancel_ap_device_registry_sync() -> None:
        """Cancel a pending registry retry task during entry unload."""
        if (
            ap_device_registry_task is not None
            and not ap_device_registry_task.done()
        ):
            ap_device_registry_task.cancel()

    add_dynamic_entities()
    entry.async_on_unload(cancel_ap_device_registry_sync)
    entry.async_on_unload(coordinator.async_add_listener(add_dynamic_entities))


async def _async_sync_ap_device_registry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    aps: list[RltechAp],
    *,
    area_sns: set[str],
    known_olt_hosts: set[str],
    source_hosts: dict[str, str],
) -> set[str]:
    """Sync mutable AP device registry metadata."""
    area_id = entry.data.get(CONF_AP_AREA_ID)
    device_registry = dr.async_get(hass)
    controller_host = _entry_host(entry)
    pending = {ap.sn: ap for ap in aps if ap.sn}
    for _ in range(5):
        remaining = {}
        for sn, ap in pending.items():
            device = device_registry.async_get_device(
                identifiers={(DOMAIN, f"{entry.entry_id}_ap_{sn}")},
            )
            if device is None:
                remaining[sn] = ap
                continue
            source_host = source_hosts.get(sn)
            parent_device_id = None
            parent_pending = False
            if source_host in known_olt_hosts:
                parent_identifier = ap_parent_identifier(
                    entry.entry_id,
                    controller_host,
                    source_host,
                )
                parent = device_registry.async_get_device(
                    identifiers={(DOMAIN, parent_identifier)}
                )
                if parent is not None:
                    parent_device_id = parent.id
                else:
                    parent_pending = True
            updates = ap_device_registry_updates(
                ap,
                device,
                parent_device_id=parent_device_id,
                area_id=area_id if sn in area_sns else None,
            )
            if updates:
                device_registry.async_update_device(device.id, **updates)
            if parent_pending:
                remaining[sn] = ap

        if not remaining:
            return set()
        pending = remaining
        await asyncio.sleep(0.2)
    return set(pending)


class RltechControllerSensor(RltechEntity, SensorEntity):
    """Controller aggregate sensor."""

    entity_description: RltechSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        description: RltechSensorDescription,
    ) -> None:
        super().__init__(entry, coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_name = SENSOR_NAMES[description.key]
        _set_entity_object_id(
            self,
            controller_sensor_object_id(_entry_host(entry), description.key),
        )
        self._attr_device_info = controller_device_info(entry)

    @property
    def native_value(self) -> int | float | str | datetime | None:
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)


class RltechOltStatusSensor(RltechEntity, SensorEntity):
    """Optional OLT status sensor."""

    entity_description: OltSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        description: OltSensorDescription,
    ) -> None:
        super().__init__(entry, coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_olt_{description.key}"
        self._attr_name = SENSOR_NAMES[description.key]
        _set_entity_object_id(
            self,
            controller_sensor_object_id(_entry_host(entry), description.key),
        )
        self._attr_device_info = controller_device_info(entry)

    @property
    def native_value(self) -> int | float | str | bool | datetime | None:
        if self.coordinator.data is None or self.coordinator.data.olt_status is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data.olt_status)

    @property
    def device_info(self):
        status = self.coordinator.data.olt_status if self.coordinator.data else None
        return controller_device_info(self.config_entry, status)


class RltechLegacyOltStatusSensor(RltechEntity, SensorEntity):
    """Hardware status sensor for an additional legacy OLT source."""

    entity_description: OltSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        host: str,
        description: OltSensorDescription,
    ) -> None:
        super().__init__(entry, coordinator)
        self._host = host
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_legacy_olt_{host}_{description.key}"
        self._attr_name = SENSOR_NAMES[description.key]
        _set_entity_object_id(
            self,
            controller_sensor_object_id(host, description.key),
        )

    @property
    def native_value(self) -> int | float | str | bool | datetime | None:
        source = self._source
        if source is None or source.olt_status is None:
            return None
        return self.entity_description.value_fn(source.olt_status)

    @property
    def device_info(self):
        source = self._source
        return legacy_olt_device_info(
            self.config_entry,
            self._host,
            source.olt_status if source else None,
        )

    @property
    def _source(self):
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.legacy_sources.get(self._host)


class RltechApSensor(RltechEntity, SensorEntity):
    """Managed AP sensor."""

    entity_description: ApSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        mac: str,
        description: ApSensorDescription,
    ) -> None:
        super().__init__(entry, coordinator)
        self._mac = mac
        self.entity_description = description
        ap = self._ap
        unique_id = ap_sensor_unique_id(entry.entry_id, ap, description.key)
        if unique_id is None:
            raise ValueError(f"AP {mac} has no SN")
        self._attr_unique_id = unique_id
        self._attr_name = SENSOR_NAMES[description.key]
        object_id = ap_sensor_object_id(ap, description.key)
        if object_id is None:
            raise ValueError(f"AP {mac} has no SN")
        _set_entity_object_id(
            self,
            object_id,
        )

    @property
    def native_value(self) -> int | float | str | None:
        ap = self._ap
        return self.entity_description.value_fn(ap) if ap else None

    @property
    def extra_state_attributes(self) -> dict[str, str | int | None]:
        ap = self._ap
        if ap is None:
            return {}
        return {
            "ip": ap.ip,
            "model": ap.model,
            "version": ap.version,
            "sn": ap.sn,
            "dev_sn": ap.dev_sn,
        }

    @property
    def device_info(self):
        ap = self._ap
        detail = (
            self.coordinator.data.onu_for_ap(ap)
            if self.coordinator.data is not None
            else None
        )
        return ap_device_info(
            self.config_entry,
            self._mac,
            ap,
            source_host=detail.source_host if detail else None,
        )

    @property
    def _ap(self) -> RltechAp | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.aps.get(self._mac)


class RltechApDetailSensor(RltechEntity, SensorEntity):
    """Slow managed AP detail sensor."""

    entity_description: ApDetailSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        mac: str,
        description: ApDetailSensorDescription,
    ) -> None:
        super().__init__(entry, coordinator)
        self._mac = mac
        self.entity_description = description
        ap = self._ap
        unique_id = ap_sensor_unique_id(entry.entry_id, ap, description.key)
        if unique_id is None:
            raise ValueError(f"AP {mac} has no SN")
        self._attr_unique_id = unique_id
        self._attr_name = SENSOR_NAMES[description.key]
        object_id = ap_sensor_object_id(ap, description.key)
        if object_id is None:
            raise ValueError(f"AP {mac} has no SN")
        _set_entity_object_id(
            self,
            object_id,
        )

    @property
    def native_value(self) -> int | float | str | datetime | None:
        detail = self._detail
        ap = self._ap
        if (
            self.entity_description.key in MQTT_AP_HEALTH_KEYS
            and ap is not None
            and ap.online is False
        ):
            return None
        return self.entity_description.value_fn(detail) if detail else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        detail = self._detail
        if detail is None:
            return {}
        return {
            "last_update": detail.last_update.isoformat() if detail.last_update else None,
        }

    @property
    def device_info(self):
        ap = self._ap
        detail = (
            self.coordinator.data.onu_for_ap(ap)
            if self.coordinator.data is not None
            else None
        )
        return ap_device_info(
            self.config_entry,
            self._mac,
            ap,
            source_host=detail.source_host if detail else None,
        )

    @property
    def _ap(self) -> RltechAp | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.aps.get(self._mac)

    @property
    def _detail(self) -> RltechApDetail | None:
        data = self.coordinator.data
        if data is None:
            return None
        if self.entity_description.key in MQTT_AP_HEALTH_KEYS:
            return data.ap_details.get(self._mac)
        return data.onu_for_ap(self._ap)


class RltechLanPortSensor(RltechEntity, SensorEntity):
    """LAN Ethernet port sensor."""

    entity_description: LanPortSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        port: int,
        description: LanPortSensorDescription,
        *,
        source_host: str | None = None,
    ) -> None:
        super().__init__(entry, coordinator)
        self._port = port
        self._source_host = source_host
        self.entity_description = description
        source_prefix = f"legacy_olt_{source_host}_" if source_host else ""
        self._attr_unique_id = (
            f"{entry.entry_id}_{source_prefix}lan_port_{port}_{description.key}"
        )
        label = f"LANPON{port - 4}" if port > 4 else f"LAN-{port}"
        suffix = LAN_PORT_SUFFIXES[description.key]
        self._attr_name = f"{label} {suffix}"
        _set_entity_object_id(
            self,
            lan_port_sensor_object_id(
                source_host or _entry_host(entry),
                label,
                description.key,
            ),
        )

    @property
    def native_value(self) -> int | float | str | None:
        port = self._lan_port
        return self.entity_description.value_fn(port) if port else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        port = self._lan_port
        if port is None:
            return {}
        return {
            "port": port.port,
            "label": port.label,
            "path": port.path,
            "status": port.status,
            "connected": port.connected,
            "rate": port.rate,
            "mode": port.mode,
        }

    @property
    def _lan_port(self) -> RltechLanPort | None:
        if self.coordinator.data is None:
            return None
        if self._source_host:
            source = self.coordinator.data.legacy_sources.get(self._source_host)
            return source.lan_ports.get(self._port) if source else None
        return self.coordinator.data.lan_ports.get(self._port)

    @property
    def device_info(self):
        if not self._source_host:
            return controller_device_info(self.config_entry)
        source = (
            self.coordinator.data.legacy_sources.get(self._source_host)
            if self.coordinator.data
            else None
        )
        return legacy_olt_device_info(
            self.config_entry,
            self._source_host,
            source.olt_status if source else None,
        )


class RltechLanPonPortSensor(RltechEntity, SensorEntity):
    """LAN-PON port sensor."""

    entity_description: LanPonPortSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: RltechCoordinator,
        ponid: int,
        description: LanPonPortSensorDescription,
        *,
        source_host: str | None = None,
    ) -> None:
        super().__init__(entry, coordinator)
        self._ponid = ponid
        self._source_host = source_host
        self.entity_description = description
        source_prefix = f"legacy_olt_{source_host}_" if source_host else ""
        self._attr_unique_id = (
            f"{entry.entry_id}_{source_prefix}lanpon_port_{ponid}_{description.key}"
        )
        label = f"LANPON{ponid}"
        suffix = LANPON_PORT_SUFFIXES[description.key]
        self._attr_name = f"{label} {suffix}"
        _set_entity_object_id(
            self,
            lan_port_sensor_object_id(
                source_host or _entry_host(entry),
                label,
                description.key,
            ),
        )

    @property
    def native_value(self) -> int | float | str | None:
        port = self._lanpon_port
        return self.entity_description.value_fn(port) if port else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        port = self._lanpon_port
        if port is None:
            return {}
        return {
            "ponid": port.ponid,
            "active": port.active,
            "fec": port.fec,
            "autoregister": port.autoregister,
        }

    @property
    def _lanpon_port(self) -> RltechLanPonPort | None:
        if self.coordinator.data is None:
            return None
        if self._source_host:
            source = self.coordinator.data.legacy_sources.get(self._source_host)
            return source.lanpon_ports.get(self._ponid) if source else None
        return self.coordinator.data.lanpon_ports.get(self._ponid)

    @property
    def device_info(self):
        if not self._source_host:
            return controller_device_info(self.config_entry)
        source = (
            self.coordinator.data.legacy_sources.get(self._source_host)
            if self.coordinator.data
            else None
        )
        return legacy_olt_device_info(
            self.config_entry,
            self._source_host,
            source.olt_status if source else None,
        )
