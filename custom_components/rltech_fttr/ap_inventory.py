"""Access point and ONU inventory serialization for RLTech FTTR."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from .models import (
    MQTT_AP_HEALTH_KEYS,
    RltechAp,
    RltechApDetail,
    RltechData,
    count_ap_serials,
    normalize_sn,
)

AP_HEARTBEAT_TIMEOUT = timedelta(minutes=3)
AP_STATE_ORDER = {"offline": 0, "link_up": 1, "unknown": 2, "online": 3}


def _onu_link_state(detail: RltechApDetail | None) -> str:
    status = (detail.onu_status or "").strip().casefold() if detail else ""
    if status == "online":
        return "link_up"
    if status == "offline":
        return "offline"
    return "unknown"


def update_ap_reachability(
    data: RltechData, *, now: datetime, scan_interval: int,
) -> RltechData:
    """Resolve MQTT-enabled AP status independently of the reported AP online bit."""
    onu_timeout = max(AP_HEARTBEAT_TIMEOUT, timedelta(seconds=scan_interval * 2))
    states = {}
    for mac, ap in data.aps.items():
        health = data.ap_details.get(mac)
        heartbeat = health.mqtt_heartbeat_at if health else None
        if heartbeat is not None and now - heartbeat < AP_HEARTBEAT_TIMEOUT:
            states[mac] = "online"
            continue
        onu = data.onu_for_ap(ap)
        if onu is not None and onu.last_update is not None and now - onu.last_update < onu_timeout:
            states[mac] = _onu_link_state(onu)
        else:
            states[mac] = "unknown"
    return replace(data, ap_states=states) if states != data.ap_states else data


def _detail_fields(
    detail: RltechApDetail | None, *, online: bool | None
) -> dict[str, Any]:
    if detail is None:
        return {}
    fields = {
        "detail_last_update": detail.last_update.isoformat() if detail.last_update else None,
        "optical_rx_power": detail.optical_rx_power,
        "optical_tx_power": detail.optical_tx_power,
        "cpu_usage": detail.cpu_usage,
        "cpu_temperature": detail.cpu_temperature,
        "memory_usage": detail.memory_usage,
        "flash_usage": detail.flash_usage,
        "last_boot": detail.last_boot.isoformat() if detail.last_boot else None,
        "reg_off_time": detail.reg_off_time.isoformat() if detail.reg_off_time else None,
        "last_down_cause": detail.last_down_cause,
        "onu_status": detail.onu_status,
        "interface": detail.interface,
        "source_host": detail.source_host,
    }
    if online is False:
        for key in MQTT_AP_HEALTH_KEYS:
            fields[key] = None
    return fields


def ap_to_row(
    ap: RltechAp,
    registry_info: dict[str, Any] | None = None,
    detail: RltechApDetail | None = None,
) -> dict[str, Any]:
    """Return one AP row for UI/service use."""
    registry_info = registry_info or {}
    return {
        "device_id": registry_info.get("device_id"),
        "hardware_id": ap.sn,
        "mac": ap.mac,
        "alias": ap.alias,
        "ip": ap.ip,
        "online": ap.online,
        "model": ap.model,
        "version": ap.version,
        "profile": ap.profile,
        "profile_idx": ap.profile_idx,
        "channel_24": ap.channel_24,
        "channel_5": ap.channel_5,
        "bssid_24": ap.bssid_24,
        "bssid_5": ap.bssid_5,
        "assoc_count": ap.assoc_count,
        "uplink": ap.uplink,
        "uplink_port": ap.uplink_port,
        "sn": ap.sn,
        "dev_sn": ap.dev_sn,
        "upgrade_flag": ap.upgrade_flag,
        "entities": registry_info.get("entities") or {},
        **_detail_fields(detail, online=ap.online),
    }


def ap_rows(
    data: RltechData | None,
    registry_info: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return one row per managed AP or standalone ONU."""
    if data is None:
        return []
    counts = count_ap_serials(data.aps.values())
    rows = [
        ap_to_row(ap, (registry_info or {}).get(ap.mac), data.ap_detail(ap))
        for ap in sorted(
            data.aps.values(), key=lambda item: ((item.alias or "").lower(), item.mac)
        )
        if (serial := normalize_sn(ap.sn)) is None or counts[serial] == 1
    ]
    for row in rows:
        state = data.ap_states.get(row["mac"])
        if state is not None:
            row["state"] = state
    for serial in sorted(data.onu_only_serials()):
        info = (registry_info or {}).get(serial, {})
        rows.append({
            "alias": info.get("saved_ap_label") or f"ONU {serial}",
            "hardware_id": serial,
            "sn": serial,
            "online": None,
            "device_id": info.get("device_id"),
            "entities": info.get("entities") or {},
            **_detail_fields(data.onu_by_serial[serial], online=None),
        })
    return rows
