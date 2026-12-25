"""Coordinator for RLTech FTTR."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import re
from urllib.parse import urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AccountBusyError, AuthenticationError, RltechClient
from .ap_inventory import update_ap_reachability
from .ap_ip_ownership import ApIpOwnershipTracker
from .backup import RltechBackup
from .const import (
    CONF_BASE_URL,
    CONF_ENABLE_AP_POLLING,
    CONF_ENABLE_HARDWARE_STATUS,
    CONF_ENABLE_MQTT,
    CONF_LEGACY_HOSTS,
    CONF_LEGACY_PASSWORD,
    CONF_LEGACY_USERNAME,
    CONF_MQTT_HOST,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_PORT,
    CONF_MQTT_PSK,
    CONF_MQTT_PSK_IDENTITY,
    CONF_MQTT_USERNAME,
    CONF_SCAN_INTERVAL,
    CONF_ENABLE_STATION_POLLING,
    CONF_AP_PASSWORD,
    CONF_AP_USERNAME,
    DEFAULT_ENABLE_HARDWARE_STATUS,
    DEFAULT_ENABLE_AP_POLLING,
    DEFAULT_AP_PASSWORD,
    DEFAULT_AP_USERNAME,
    DEFAULT_DHCP_HOSTNAME_REFRESH_INTERVAL,
    DEFAULT_ENABLE_MQTT,
    DEFAULT_MQTT_PASSWORD,
    DEFAULT_MQTT_PORT,
    DEFAULT_MQTT_PSK_IDENTITY,
    DEFAULT_MQTT_USERNAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_ENABLE_STATION_POLLING,
    DEFAULT_STATION_RETENTION,
    DEFAULT_STATION_STALE_AFTER,
    DOMAIN,
    SIGNAL_STATIONS_CHANGED,
    CONF_STATION_RETENTION,
    CONF_STATION_STALE_AFTER,
)
from .ethernet_sightings import EthernetSightings
from .hostname_enrichment import enrich_from_home_assistant_dhcp
from .identifiers import ChildDeviceIdentities
from .models import RltechData, normalize_sn
from .mqtt import (
    clear_offline_ap_mqtt_health,
    MqttApHealthUpdate,
    MqttApStatusUpdate,
    MqttEthernetUpdate,
    MqttUpdate,
    RltechMqttManager,
    RltechMqttStats,
    merge_ap_health_update,
    merge_ap_status_update,
    merge_station_updates,
    mqtt_status_ap_mac,
    preserve_live_overlay,
)
from .olt_device_registry import sync_olt_device_metadata
from .oui_enrichment import enrich_station_vendors
from .station_freshness import age_station_data, effective_station_retention

_LOGGER = logging.getLogger(__name__)
STATION_AGING_INTERVAL = timedelta(seconds=60)
AP_IP_CONFLICT_ISSUE_PREFIX = "duplicate_ap_ip_"


class RltechCoordinator(DataUpdateCoordinator[RltechData]):
    """Data update coordinator for RLTech FTTR."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: RltechClient,
        ethernet_sightings: EthernetSightings,
    ) -> None:
        self.config_entry = entry
        self.client = client
        self.backups: dict[str | None, RltechBackup] = {
            None: RltechBackup(hass, entry, client),
        }
        controller_host = _entry_host(entry)
        for url in client.legacy_base_urls:
            host = urlsplit(url).hostname
            if not host or host == controller_host or host in self.backups:
                continue
            address = f"[{host}]" if ":" in host else host
            backup_client = RltechClient(
                f"http://{address}:8080", client.username, client.password,
                timeout=client.timeout,
            )
            self.backups[host] = RltechBackup(hass, entry, backup_client, additional_olt=True)
        self.ethernet_sightings = ethernet_sightings
        self.child_identities = ChildDeviceIdentities(
            entry.entry_id,
            (
                identifier
                for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
                for domain, identifier in device.identifiers
                if domain == DOMAIN
            ),
        )
        self._last_data: RltechData | None = None
        self._mqtt_manager: RltechMqttManager | None = None
        self._station_aging_unsub: CALLBACK_TYPE | None = None
        self.station_http_polling_active = True
        self.station_http_polling_reason = "mqtt_disabled"
        self.mqtt_stats = RltechMqttStats(
            enabled=entry.data.get(CONF_ENABLE_MQTT, DEFAULT_ENABLE_MQTT)
        )
        self._last_mqtt_hostname_enrichment: datetime | None = None
        self._mqtt_ap_field_updates: dict[str, dict[str, datetime]] = {}
        self._ap_ip_ownership = ApIpOwnershipTracker()
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )

    async def _async_update_data(self) -> RltechData:
        """Fetch FTTR data from the OLT."""
        session = async_get_clientsession(self.hass)
        previous = self._last_data
        now = datetime.now().astimezone()
        station_http_active, station_http_reason = self._station_http_polling_decision(
            now
        )
        self.station_http_polling_active = station_http_active
        self.station_http_polling_reason = station_http_reason
        try:
            data = await self.client.fetch_snapshot(
                session,
                previous=previous,
                station_retention=self._station_retention(),
                include_ap_inventory=self.config_entry.data.get(
                    CONF_ENABLE_AP_POLLING, DEFAULT_ENABLE_AP_POLLING
                ),
                include_station_inventory=self.config_entry.data.get(
                    CONF_ENABLE_STATION_POLLING, DEFAULT_ENABLE_STATION_POLLING
                )
                and station_http_active,
                include_hardware_status=self.config_entry.data.get(
                    CONF_ENABLE_HARDWARE_STATUS,
                    DEFAULT_ENABLE_HARDWARE_STATUS,
                ),
                scan_interval=self.config_entry.data.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                ),
                local_timezone=dt_util.DEFAULT_TIME_ZONE,
            )
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed from err
        except AccountBusyError as err:
            _LOGGER.warning("RLTech Web UI account is already in use: %s", err)
            if self._last_data is not None:
                data = self._with_ap_reachability(self._age_stations(self._last_data, now), now)
                self._last_data = data
                return data
            raise UpdateFailed("RLTech Web UI account is already in use") from err
        except Exception as err:
            raise UpdateFailed(f"Unable to fetch RLTech FTTR data: {err}") from err
        http_inventory_aps = data.aps
        ap_inventory_succeeded = self._ap_inventory_succeeded(data, previous)
        try:
            data = enrich_from_home_assistant_dhcp(self.hass, data)
        except Exception as err:  # pragma: no cover - defensive around HA internals
            _LOGGER.debug("Unable to enrich station hostnames from DHCP cache: %s", err)
        data = enrich_station_vendors(data)
        current = self._last_data
        if ap_inventory_succeeded and current is not None:
            for mac in tuple(self._mqtt_ap_field_updates):
                if (
                    mac not in http_inventory_aps or mac not in current.aps
                    or normalize_sn(http_inventory_aps[mac].sn)
                    != normalize_sn(current.aps[mac].sn)
                ):
                    del self._mqtt_ap_field_updates[mac]
        live_ap_fields = self._fresh_mqtt_ap_fields(now)
        if current is not None and (current is not previous or live_ap_fields):
            data = preserve_live_overlay(
                current,
                data,
                previous,
                live_ap_fields=live_ap_fields,
            )
            data = enrich_station_vendors(data)
        data = self._age_stations(data, now)
        data = clear_offline_ap_mqtt_health(data)
        if ap_inventory_succeeded:
            self._ap_ip_ownership.observe_http_inventory(
                http_inventory_aps,
                now=now,
                protected_fields=live_ap_fields,
            )
        data = self._ap_ip_ownership.apply(data)
        data = self._with_ap_reachability(data, dt_util.utcnow())
        self._sync_ap_ip_conflict_issues(data)
        sync_olt_device_metadata(
            dr.async_get(self.hass),
            controller_identifier=(DOMAIN, self.config_entry.entry_id),
            controller_host=_entry_host(self.config_entry),
            data=data,
            previous=previous,
        )
        self._last_data = data
        return data

    async def async_start_station_aging(self) -> None:
        """Start periodic station aging independent from poll source success."""
        if self._station_aging_unsub is not None:
            return
        self._station_aging_unsub = async_track_time_interval(
            self.hass, self._async_expire_inventory, STATION_AGING_INTERVAL
        )

    async def async_stop_station_aging(self) -> None:
        """Stop periodic station aging."""
        if self._station_aging_unsub is None:
            return
        self._station_aging_unsub()
        self._station_aging_unsub = None

    async def async_start_mqtt(self) -> None:
        """Start optional MQTT live overlay after the first HTTP baseline."""
        self.mqtt_stats.enabled = self.config_entry.data.get(
            CONF_ENABLE_MQTT, DEFAULT_ENABLE_MQTT
        )
        if not self.mqtt_stats.enabled:
            return
        psk = str(self.config_entry.data.get(CONF_MQTT_PSK) or "").strip()
        if not psk:
            self.mqtt_stats.last_error = "MQTT PSK is not configured"
            return
        self._mqtt_manager = build_mqtt_manager(self.config_entry, self)
        self._mqtt_manager.start()

    async def async_stop_mqtt(self) -> None:
        """Stop optional MQTT live overlay."""
        if self._mqtt_manager is not None:
            await self._mqtt_manager.stop()
            self._mqtt_manager = None

    @callback
    def _async_expire_inventory(self, now: datetime) -> None:
        """Expire AP and station observations even when sources are quiet."""
        self.ethernet_sightings.async_prune(now)
        if self._last_data is None:
            return
        data = self._age_stations(self._last_data, now)
        stations_changed = data is not self._last_data
        data = self._with_ap_reachability(data, now)
        if data is self._last_data:
            return
        self._async_set_live_overlay_data(data)
        if stations_changed:
            async_dispatcher_send(
                self.hass,
                f"{SIGNAL_STATIONS_CHANGED}_{self.config_entry.entry_id}",
                now,
            )

    def async_apply_mqtt_update(
        self,
        cmd: str,
        update: MqttUpdate,
        now: datetime,
    ) -> None:
        """Merge one parsed MQTT update into the in-memory coordinator data."""
        data = self._last_data
        if cmd == "STA_ACTUAL_PORT_UPDATE" and isinstance(update, MqttEthernetUpdate):
            ap = data.aps.get(update.ap_mac) if data is not None else None
            self.ethernet_sightings.async_record(
                update, ap_alias=ap.alias if ap else None, now=now,
            )
            return
        if data is None or update is None:
            return
        if cmd == "XReport_StaList" and isinstance(update, list):
            data = merge_station_updates(data, update, now=now)
            reporting_ap_macs = {
                station.ap_mac
                for station in update
                if station.ap_mac is not None and station.ap_mac in data.aps
            }
            for mac in reporting_ap_macs:
                self._ap_ip_ownership.observe_mqtt_status(
                    data.aps,
                    mac=mac,
                    online=True,
                    reported_ip=None,
                    now=now,
                )
                self._record_mqtt_ap_field(mac, "online", now)
            if reporting_ap_macs:
                data = self._ap_ip_ownership.apply(data)
                self._sync_ap_ip_conflict_issues(data)
            data = self._maybe_enrich_mqtt_station_hostnames(data, now)
            data = enrich_station_vendors(data)
            data = self._age_stations(data, now)
        elif cmd == "XReport_ExtendInfo" and isinstance(update, MqttApHealthUpdate):
            merged = merge_ap_health_update(data, update, now=now)
            if merged is data:
                return
            data = merged
            data = clear_offline_ap_mqtt_health(data)
            if update.mac in data.aps:
                self._ap_ip_ownership.observe_mqtt_status(
                    data.aps,
                    mac=update.mac,
                    online=True,
                    reported_ip=None,
                    now=now,
                )
                data = self._ap_ip_ownership.apply(data)
                self._sync_ap_ip_conflict_issues(data)
                self._record_mqtt_ap_field(update.mac, "online", now)
                if update.assoc_count is not None:
                    self._record_mqtt_ap_field(update.mac, "assoc_count", now)
                for field in ("bssid_24", "bssid_5"):
                    if getattr(update, field) is not None:
                        self._record_mqtt_ap_field(update.mac, field, now)
        elif cmd in {"APOnline", "APOffline"} and isinstance(
            update, MqttApStatusUpdate
        ):
            data = merge_ap_status_update(data, update)
            mac = mqtt_status_ap_mac(data, update.mac, update.sn)
            if mac is not None:
                self._ap_ip_ownership.observe_mqtt_status(
                    data.aps,
                    mac=mac,
                    online=update.online,
                    reported_ip=update.ip,
                    now=now,
                )
                data = self._ap_ip_ownership.apply(data)
                self._sync_ap_ip_conflict_issues(data)
                self._record_mqtt_ap_field(mac, "online", now)
                if update.online and update.version is not None:
                    self._record_mqtt_ap_field(mac, "version", now)
                if update.online and update.ip is not None:
                    self._record_mqtt_ap_field(mac, "ip", now)
        else:
            return
        if data is self._last_data:
            return
        if cmd != "XReport_StaList":
            data = self._with_ap_reachability(data, now)
        self._async_set_live_overlay_data(data)
        if cmd == "XReport_StaList":
            async_dispatcher_send(
                self.hass,
                f"{SIGNAL_STATIONS_CHANGED}_{self.config_entry.entry_id}",
                now,
            )

    @property
    def conflicted_ap_ips(self) -> frozenset[str]:
        """Return management addresses claimed by multiple online APs."""
        return frozenset(self._ap_ip_ownership.conflicts)

    def ap_direct_action_unavailable_reason(self, mac: str) -> str | None:
        """Return why a direct AP action is unsafe, or None when allowed."""
        if self.data is None or (ap := self.data.aps.get(mac)) is None:
            return "AP is not available"
        if ap.online is not True:
            return "AP is not currently online"
        if self._ap_ip_ownership.is_conflicted(mac):
            return "AP IP address is claimed by multiple online APs"
        if not ap.ip:
            return "AP has no current IP address"
        return None

    def _ap_inventory_succeeded(
        self,
        data: RltechData,
        previous: RltechData | None,
    ) -> bool:
        """Return whether this cycle completed an enabled AP inventory poll."""
        if not self.config_entry.data.get(
            CONF_ENABLE_AP_POLLING, DEFAULT_ENABLE_AP_POLLING
        ):
            return False
        if data.last_success_8080 is None:
            return False
        return previous is None or data.last_success_8080 != previous.last_success_8080

    def _sync_ap_ip_conflict_issues(self, data: RltechData) -> None:
        """Create and remove Repairs issues for current AP IP conflicts."""
        active_issue_ids: set[str] = set()
        for ip, conflict in self._ap_ip_ownership.conflicts.items():
            issue_id = _ap_ip_conflict_issue_id(self.config_entry.entry_id, ip)
            active_issue_ids.add(issue_id)
            claimant_text: list[str] = []
            for mac in conflict.claimant_macs:
                ap = data.aps.get(mac)
                claim = self._ap_ip_ownership.claim_for(mac)
                name = ap.alias if ap and ap.alias else ap.sn if ap and ap.sn else mac
                claimant_text.append(
                    f"{name} (SN {ap.sn if ap and ap.sn else 'unknown'}, "
                    f"MAC {mac}, source {claim.source.upper() if claim else 'unknown'})"
                )
            claimants = "; ".join(claimant_text)
            issue_kwargs = {}
            if hasattr(ir.IssueEntry, "config_entry_id"):
                issue_kwargs["config_entry_id"] = self.config_entry.entry_id
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                data={"ip": ip, "claimants": claimants},
                is_fixable=False,
                is_persistent=True,
                severity=IssueSeverity.ERROR,
                translation_key="duplicate_ap_ip",
                translation_placeholders={"ip": ip, "claimants": claimants},
                **issue_kwargs,
            )

        for issue_id in _ap_ip_conflict_issue_ids(
            self.hass, self.config_entry.entry_id
        ) - active_issue_ids:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _with_ap_reachability(self, data: RltechData, now: datetime) -> RltechData:
        if not self.mqtt_stats.enabled:
            return data
        return update_ap_reachability(
            data, now=now,
            scan_interval=self.config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )

    def _record_mqtt_ap_field(self, mac: str, field: str, now: datetime) -> None:
        """Remember when MQTT last supplied one authoritative AP field."""
        self._mqtt_ap_field_updates.setdefault(mac, {})[field] = now

    def _fresh_mqtt_ap_fields(self, now: datetime) -> dict[str, set[str]]:
        """Return MQTT AP fields recent enough to outrank an HTTP snapshot."""
        max_age = timedelta(
            seconds=max(
                180,
                self.config_entry.data.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                )
                * 2,
            )
        )
        fresh: dict[str, set[str]] = {}
        for mac, fields in list(self._mqtt_ap_field_updates.items()):
            active = {field for field, seen in fields.items() if now - seen <= max_age}
            if active:
                fresh[mac] = active
                self._mqtt_ap_field_updates[mac] = {
                    field: seen for field, seen in fields.items() if field in active
                }
            else:
                self._mqtt_ap_field_updates.pop(mac, None)
        return fresh

    def _async_set_live_overlay_data(self, data: RltechData) -> None:
        """Publish MQTT overlay data without delaying the next HTTP poll."""
        self._last_data = data
        self.data = data
        self.async_update_listeners()

    def _maybe_enrich_mqtt_station_hostnames(
        self, data: RltechData, now: datetime
    ) -> RltechData:
        """Occasionally retry DHCP hostname enrichment for MQTT-only updates."""
        if self._last_mqtt_hostname_enrichment is not None and (
            now - self._last_mqtt_hostname_enrichment
        ) < timedelta(seconds=DEFAULT_DHCP_HOSTNAME_REFRESH_INTERVAL):
            return data
        self._last_mqtt_hostname_enrichment = now
        try:
            return enrich_from_home_assistant_dhcp(self.hass, data)
        except Exception as err:  # pragma: no cover - defensive around HA internals
            _LOGGER.debug(
                "Unable to enrich MQTT station hostnames from DHCP cache: %s", err
            )
            return data

    def _age_stations(self, data: RltechData, now: datetime) -> RltechData:
        """Apply configured station stale/removal rules."""
        stale_after = self.config_entry.data.get(
            CONF_STATION_STALE_AFTER, DEFAULT_STATION_STALE_AFTER
        )
        return age_station_data(
            data,
            now=now,
            stale_after=stale_after,
            retention=self._station_retention(),
        )

    def _station_retention(self) -> int:
        """Return effective station retention for runtime use."""
        return effective_station_retention(
            self.config_entry.data.get(
                CONF_STATION_RETENTION, DEFAULT_STATION_RETENTION
            )
        )

    def _station_http_polling_decision(self, now: datetime) -> tuple[bool, str]:
        """Return whether HTTP station polling should run this cycle."""
        if not self.config_entry.data.get(
            CONF_ENABLE_STATION_POLLING, DEFAULT_ENABLE_STATION_POLLING
        ):
            return False, "disabled_by_config"
        if not self.config_entry.data.get(CONF_ENABLE_MQTT, DEFAULT_ENABLE_MQTT):
            return True, "mqtt_disabled"
        if self._last_data is None or not self._last_data.stations:
            return True, "bootstrap"
        if not self.mqtt_stats.connected:
            return True, "mqtt_stale"
        if self.mqtt_stats.last_station_message is None:
            return True, "bootstrap"
        stale_threshold = timedelta(
            seconds=max(
                180,
                int(
                    self.config_entry.data.get(
                        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                    )
                )
                * 2,
            )
        )
        if now - self.mqtt_stats.last_station_message >= stale_threshold:
            return True, "mqtt_stale"
        return False, "disabled_by_mqtt"


def build_client(entry: ConfigEntry) -> RltechClient:
    """Build an API client from a config entry."""
    base_url = entry.data[CONF_BASE_URL]
    legacy_hosts = _legacy_hosts_from_entry(entry)
    return RltechClient(
        base_url,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        legacy_base_urls=legacy_hosts,
        legacy_username=entry.data.get(CONF_LEGACY_USERNAME, "admin"),
        legacy_password=entry.data.get(CONF_LEGACY_PASSWORD, "admin"),
        ap_username=entry.data.get(CONF_AP_USERNAME, DEFAULT_AP_USERNAME),
        ap_password=entry.data.get(CONF_AP_PASSWORD, DEFAULT_AP_PASSWORD),
    )


def build_mqtt_manager(
    entry: ConfigEntry, coordinator: RltechCoordinator
) -> RltechMqttManager:
    """Build an MQTT manager from a config entry."""
    host = str(entry.data.get(CONF_MQTT_HOST) or _entry_host(entry)).strip()
    return RltechMqttManager(
        host=host,
        port=entry.data.get(CONF_MQTT_PORT, DEFAULT_MQTT_PORT),
        username=entry.data.get(CONF_MQTT_USERNAME, DEFAULT_MQTT_USERNAME),
        password=entry.data.get(CONF_MQTT_PASSWORD, DEFAULT_MQTT_PASSWORD),
        psk_identity=entry.data.get(CONF_MQTT_PSK_IDENTITY, DEFAULT_MQTT_PSK_IDENTITY),
        psk_hex=entry.data.get(CONF_MQTT_PSK, ""),
        client_id=f"ha-rltech-fttr-{entry.entry_id[:8]}",
        apply_update=coordinator.async_apply_mqtt_update,
        stats=coordinator.mqtt_stats,
    )


def _entry_host(entry: ConfigEntry) -> str:
    """Return the primary OLT host from a config entry."""
    base_url = entry.data[CONF_BASE_URL]
    parsed = urlsplit(base_url)
    return parsed.hostname or parsed.netloc.split(":", 1)[0] or base_url


def _legacy_hosts_from_entry(entry: ConfigEntry) -> list[str]:
    """Return legacy port-80 URLs for the master plus optional slave hosts."""
    from urllib.parse import urlsplit

    base_url = entry.data[CONF_BASE_URL]
    parsed = urlsplit(base_url)
    host = parsed.hostname or parsed.netloc.split(":", 1)[0] or base_url
    hosts = [host]
    extra_hosts = entry.data.get(CONF_LEGACY_HOSTS, "")
    for item in re.split(r"[\s,]+", str(extra_hosts)):
        item = item.strip()
        if not item:
            continue
        if "://" in item:
            item = urlsplit(item).hostname or item
        elif ":" in item and item.rsplit(":", 1)[1].isdigit():
            item = item.rsplit(":", 1)[0]
        if item not in hosts:
            hosts.append(item)
    return [f"http://{item}" for item in hosts]


def _ap_ip_conflict_issue_id(entry_id: str, ip: str) -> str:
    """Return a stable Repairs issue ID for one conflicting IP."""
    safe_ip = re.sub(r"[^a-zA-Z0-9]+", "_", ip).strip("_")
    return f"{AP_IP_CONFLICT_ISSUE_PREFIX}{entry_id}_{safe_ip}"


def _ap_ip_conflict_issue_ids(hass: HomeAssistant, entry_id: str) -> set[str]:
    """Return existing AP IP conflict issue IDs for one config entry."""
    prefix = f"{AP_IP_CONFLICT_ISSUE_PREFIX}{entry_id}_"
    registry = ir.async_get(hass)
    return {
        issue_id
        for (domain, issue_id), issue in registry.issues.items()
        if domain == DOMAIN
        and issue_id.startswith(prefix)
        and getattr(issue, "config_entry_id", entry_id) == entry_id
    }


@callback
def async_clear_ap_ip_conflict_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Remove all AP IP conflict issues for a removed config entry."""
    for issue_id in _ap_ip_conflict_issue_ids(hass, entry_id):
        ir.async_delete_issue(hass, DOMAIN, issue_id)

