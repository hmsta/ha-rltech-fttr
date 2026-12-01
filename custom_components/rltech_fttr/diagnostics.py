"""Diagnostics for RLTech FTTR."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

DOMAIN = "rltech_fttr"
CONF_STATION_STALE_AFTER = "station_stale_after"

REDACTED = "***REDACTED***"
REDACT_KEYS = {
    "password",
    "username",
    "legacy_username",
    "legacy_password",
    "ap_username",
    "ap_password",
    "mqtt_username",
    "mqtt_password",
    "mqtt_psk_identity",
    "mqtt_psk",
    "mqtt_host",
    "legacy_hosts",
    "base_url",
    "ecnttoken",
    "token",
    "cookie",
    "cookies",
    "headers",
    "raw_html",
    "html",
    "mac",
    "ip",
    "hostname",
    "ssid",
    "bssid_24",
    "bssid_5",
    "sn",
    "dev_sn",
    "serial_number",
}


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: REDACTED if str(key).lower() in REDACT_KEYS else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


async def async_get_config_entry_diagnostics(
    hass: "HomeAssistant", entry: "ConfigEntry"
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    data = coordinator.data if coordinator is not None else None
    mqtt_summary = (
        coordinator.mqtt_stats.as_dict()
        if coordinator is not None and hasattr(coordinator, "mqtt_stats")
        else None
    )
    summary = None
    dhcp_summary = None
    if data is not None:
        try:
            from .hostname_enrichment import dhcp_match_summary

            dhcp_summary = dhcp_match_summary(hass, data.stations.values())
        except Exception as err:  # pragma: no cover - defensive around HA internals
            dhcp_summary = {"error": str(err)}
        ap_details = {
            ap.mac: detail
            for ap in data.aps.values()
            if (detail := data.ap_detail(ap)) is not None
        }
        summary = {
            "ap_count": len(data.aps),
            "ap_detail_count": len(ap_details),
            "ap_missing_detail_count": sum(
                1 for mac in data.aps if mac not in ap_details
            ),
            "ap_detail_missing_optical_count": sum(
                1
                for ap in data.aps.values()
                if ap.online is True
                and (
                    (onu := data.onu_for_ap(ap)) is None
                    or onu.optical_rx_power is None
                    or onu.optical_tx_power is None
                )
            ),
            "online_ap_count": sum(1 for ap in data.aps.values() if ap.online),
            "station_count": len(data.stations),
            "station_stale_after": entry.data.get(CONF_STATION_STALE_AFTER),
            "station_active_count": sum(
                1 for station in data.stations.values() if station.reported_online
            ),
            "station_inactive_count": sum(
                1 for station in data.stations.values() if not station.reported_online
            ),
            "station_oldest_last_seen": (
                min(
                    station.last_seen
                    for station in data.stations.values()
                    if station.last_seen is not None
                ).isoformat()
                if any(
                    station.last_seen is not None
                    for station in data.stations.values()
                )
                else None
            ),
            "station_http_polling_active": getattr(
                coordinator, "station_http_polling_active", None
            ),
            "station_http_polling_reason": getattr(
                coordinator, "station_http_polling_reason", None
            ),
            "lan_port_count": len(data.lan_ports),
            "lanpon_port_count": len(data.lanpon_ports),
            "legacy_source_count": len(data.legacy_sources),
            "legacy_sources": {
                host: {
                    "olt_status_present": source.olt_status is not None,
                    "lan_port_count": len(source.lan_ports),
                    "lanpon_port_count": len(source.lanpon_ports),
                    "last_success": source.last_success.isoformat()
                    if source.last_success
                    else None,
                }
                for host, source in data.legacy_sources.items()
            },
            "reported_station_count": sum(
                1 for station in data.stations.values() if station.reported_online
            ),
            "last_success": data.last_success.isoformat()
            if data.last_success
            else None,
            "last_success_8080": data.last_success_8080.isoformat()
            if data.last_success_8080
            else None,
            "last_success_80": data.last_success_80.isoformat()
            if data.last_success_80
            else None,
            "poll_duration_ms": data.poll_duration_ms,
            "olt_status_present": data.olt_status is not None,
            "olt_status_fields": sorted(
                key
                for key, value in vars(data.olt_status).items()
                if value is not None
            )
            if data.olt_status is not None
            else [],
            "ap_detail_fields": sorted(
                {
                    key
                    for detail in ap_details.values()
                    for key, value in vars(detail).items()
                    if value is not None
                    and key
                    not in {
                        "mac",
                        "ip",
                        "hostname",
                        "sn",
                        "dev_sn",
                        "pon_sn",
                        "sn_address",
                    }
                }
            ),
        }
    return _redact(
        {
            "entry": {
                "base_url": entry.data.get("base_url"),
                "username": entry.data.get("username"),
                "scan_interval": entry.data.get("scan_interval"),
                "station_retention": entry.data.get("station_retention"),
                "station_stale_after": entry.data.get(CONF_STATION_STALE_AFTER),
                "enable_ap_polling": entry.data.get("enable_ap_polling"),
                "enable_station_polling": entry.data.get("enable_station_polling"),
                "enable_hardware_status": entry.data.get("enable_hardware_status"),
                "enable_mqtt": entry.data.get("enable_mqtt"),
                "mqtt_host": entry.data.get("mqtt_host"),
                "mqtt_port": entry.data.get("mqtt_port"),
                "mqtt_username": entry.data.get("mqtt_username"),
                "mqtt_password": entry.data.get("mqtt_password"),
                "mqtt_psk_identity": entry.data.get("mqtt_psk_identity"),
                "mqtt_psk": entry.data.get("mqtt_psk"),
                "legacy_username": entry.data.get("legacy_username"),
                "legacy_hosts": entry.data.get("legacy_hosts"),
                "ap_username": entry.data.get("ap_username"),
                "password": entry.data.get("password"),
                "legacy_password": entry.data.get("legacy_password"),
                "ap_password": entry.data.get("ap_password"),
            },
            "summary": summary,
            "mqtt": mqtt_summary,
            "dhcp_hostname_enrichment": dhcp_summary,
        }
    )
