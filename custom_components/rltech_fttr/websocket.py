"""Websocket API for RLTech FTTR."""

from __future__ import annotations

from functools import cmp_to_key
from ipaddress import ip_address
from typing import Any, Callable

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_STATIONS_CHANGED
from .ap_inventory import AP_STATE_ORDER, ap_rows
from .ethernet_sightings import ethernet_sighting_rows
from .identifiers import (
    AP_SENSOR_KEYS,
    ChildDeviceIdentities,
    child_device_identifier,
    child_entity_unique_id,
)
from .models import RltechData
from .station_inventory import station_rows

_PAGE_SIZE_MAX = 1000


def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register RLTech FTTR websocket commands."""
    websocket_api.async_register_command(hass, websocket_get_entries)
    websocket_api.async_register_command(hass, websocket_get_stations)
    websocket_api.async_register_command(hass, websocket_subscribe_station_changes)
    websocket_api.async_register_command(hass, websocket_get_access_points)
    websocket_api.async_register_command(hass, websocket_get_ethernet_sightings)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "rltech_fttr/get_entries",
    }
)
@websocket_api.async_response
async def websocket_get_entries(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Return loaded RLTech FTTR config entries for card auto-configuration."""
    coordinators = hass.data.get(DOMAIN, {})
    entries = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id not in coordinators:
            continue
        entries.append(
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
            }
        )

    connection.send_result(msg["id"], {"entries": entries})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "rltech_fttr/get_stations",
        vol.Required("entry_id"): str,
        vol.Optional("page", default=0): vol.Coerce(int),
        vol.Optional("page_size", default=0): vol.Coerce(int),
        vol.Optional("search", default=""): str,
        vol.Optional("sort_key", default="mac"): str,
        vol.Optional("sort_dir", default=1): vol.In([1, -1]),
        vol.Optional("filters", default={}): dict,
    }
)
@websocket_api.async_response
async def websocket_get_stations(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Return latest station inventory rows for one config entry."""
    entry_id = msg["entry_id"]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "Unknown RLTech FTTR config entry"
        )
        return

    rows = station_rows(coordinator.data, conflicted_ips=coordinator.conflicted_ap_ips)
    result = _table_result(
        rows,
        search=msg["search"],
        filters=msg["filters"],
        sort_key=msg["sort_key"],
        sort_dir=msg["sort_dir"],
        page=msg["page"],
        page_size=msg["page_size"],
        filter_specs={
            "ssid": ("SSID", lambda row: row.get("ssid")),
            "ap": ("AP", lambda row: row.get("ap_alias") or row.get("ap_mac")),
            "vlan": ("VLAN", lambda row: row.get("vlan")),
            "band": ("Band", lambda row: row.get("band")),
        },
        filter_predicates={
            "ssid": lambda row, value: row.get("ssid") == value,
            "ap": lambda row, value: (
                row.get("ap_alias") or row.get("ap_mac") or ""
            )
            == value,
            "vlan": lambda row, value: str(
                row.get("vlan") if row.get("vlan") is not None else ""
            )
            == value,
            "band": lambda row, value: row.get("band") == value,
            "online": lambda row, value: (
                "active" if row.get("reported_online") else "inactive"
            )
            == value,
        },
        sort_values={
            "reported_online": lambda row: "active"
            if row.get("reported_online")
            else "inactive",
        },
    )
    connection.send_result(
        msg["id"],
        {
            "entry_id": entry_id,
            "stations": result["rows"],
            **{key: value for key, value in result.items() if key != "rows"},
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "rltech_fttr/subscribe_station_changes",
        vol.Required("entry_id"): str,
    }
)
@websocket_api.async_response
async def websocket_subscribe_station_changes(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Subscribe to tiny station-inventory changed events for one config entry."""
    entry_id = msg["entry_id"]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "Unknown RLTech FTTR config entry"
        )
        return

    @callback
    def forward_station_change(changed_at) -> None:
        connection.send_event(
            msg["id"],
            {
                "entry_id": entry_id,
                "changed_at": changed_at.isoformat() if changed_at else None,
            },
        )

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(
        hass,
        f"{SIGNAL_STATIONS_CHANGED}_{entry_id}",
        forward_station_change,
    )
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "rltech_fttr/get_access_points",
        vol.Required("entry_id"): str,
        vol.Optional("page", default=0): vol.Coerce(int),
        vol.Optional("page_size", default=0): vol.Coerce(int),
        vol.Optional("search", default=""): str,
        vol.Optional("sort_key", default="online"): str,
        vol.Optional("sort_dir", default=1): vol.In([1, -1]),
        vol.Optional("filters", default={}): dict,
    }
)
@websocket_api.async_response
async def websocket_get_access_points(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Return latest AP inventory rows for one config entry."""
    entry_id = msg["entry_id"]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "Unknown RLTech FTTR config entry"
        )
        return

    rows = ap_rows(
        coordinator.data,
        _ap_registry_info(hass, entry_id, coordinator.data, coordinator.child_identities),
    )
    result = _table_result(
        rows,
        search=msg["search"],
        filters=msg["filters"],
        sort_key=msg["sort_key"],
        sort_dir=msg["sort_dir"],
        page=msg["page"],
        page_size=msg["page_size"],
        filter_specs={
            "profile": ("Profile", lambda row: row.get("profile")),
            "model": ("Model", lambda row: row.get("model")),
            "uplink": ("Uplink", _uplink_label),
        },
        filter_predicates={
            "state": lambda row, value: _ap_row_state(row) == value,
            "profile": lambda row, value: row.get("profile") == value,
            "model": lambda row, value: row.get("model") == value,
            "uplink": lambda row, value: _uplink_label(row) == value,
        },
        sort_values={
            "online": lambda row: AP_STATE_ORDER[_ap_row_state(row)],
            "uplink_label": _uplink_label,
        },
    )
    connection.send_result(
        msg["id"],
        {
            "entry_id": entry_id,
            "access_points": result["rows"],
            **{key: value for key, value in result.items() if key != "rows"},
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "rltech_fttr/get_ethernet_sightings",
        vol.Required("entry_id"): str,
        vol.Optional("page", default=0): vol.Coerce(int),
        vol.Optional("page_size", default=25): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional("search", default=""): str,
        vol.Optional("sort_key", default="seen_at"): vol.In(
            ["mac", "ip", "hostname", "vendor", "ap_alias", "port", "seen_at"],
        ),
        vol.Optional("sort_dir", default=-1): vol.In([1, -1]),
    }
)
@websocket_api.async_response
async def websocket_get_ethernet_sightings(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Return the latest Ethernet sighting at each client location for one OLT entry."""
    coordinator = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if coordinator is None:
        connection.send_error(msg["id"], "not_found", "Unknown RLTech FTTR config entry")
        return

    sightings = coordinator.ethernet_sightings.async_rows(dt_util.utcnow())
    result = _table_result(
        ethernet_sighting_rows(hass, sightings),
        search=msg["search"],
        filters={},
        sort_key=msg["sort_key"],
        sort_dir=msg["sort_dir"],
        page=msg["page"],
        page_size=msg["page_size"],
        filter_specs={},
        filter_predicates={},
        sort_values={
            "ip": _ethernet_ip_sort_value,
            "ap_alias": lambda row: row.get("ap_alias") or row.get("ap_mac"),
        },
    )
    connection.send_result(msg["id"], {**result, "mqtt_enabled": coordinator.mqtt_stats.enabled})


def _ethernet_ip_sort_value(row: dict[str, Any]) -> str | None:
    """Sort numeric IP addresses by family and address without losing IPv6 precision."""
    value = row.get("ip")
    if not value:
        return None
    try:
        address = ip_address(value)
    except ValueError:
        return value
    return f"{address.version}:{address.packed.hex()}"


def _table_result(
    rows: list[dict[str, Any]],
    *,
    search: str,
    filters: dict[str, Any],
    sort_key: str,
    sort_dir: int,
    page: int,
    page_size: int,
    filter_specs: dict[str, tuple[str, Callable[[dict[str, Any]], Any]]],
    filter_predicates: dict[str, Callable[[dict[str, Any], str], bool]],
    sort_values: dict[str, Callable[[dict[str, Any]], Any]] | None = None,
) -> dict[str, Any]:
    """Return filtered, sorted, paginated table rows and filter options."""
    sort_values = sort_values or {}
    search_text = search.strip().lower()
    active_filters = {
        key: str(value)
        for key, value in filters.items()
        if value is not None and str(value) != ""
    }

    filtered = [
        row
        for row in rows
        if _matches_search(row, search_text)
        and all(
            filter_predicates[key](row, value)
            for key, value in active_filters.items()
            if key in filter_predicates
        )
    ]
    sort_value = sort_values.get(sort_key, lambda item: item.get(sort_key))
    filtered.sort(
        key=cmp_to_key(
            lambda left, right: _compare_sort_values(
                sort_value(left),
                sort_value(right),
                sort_dir,
            )
        )
    )

    page_size = max(0, min(_PAGE_SIZE_MAX, page_size))
    page = max(0, page)
    if page_size:
        page_count = max(1, (len(filtered) + page_size - 1) // page_size)
        page = min(page, page_count - 1)
        start = page * page_size
        paged = filtered[start : start + page_size]
    else:
        page_count = 1
        start = 0
        paged = filtered

    return {
        "rows": paged,
        "total": len(rows),
        "filtered": len(filtered),
        "page": page,
        "page_size": page_size,
        "page_count": page_count,
        "filter_options": _filter_options(rows, filter_specs),
    }


def _matches_search(row: dict[str, Any], search: str) -> bool:
    """Return whether a row matches free-text search."""
    if not search:
        return True
    haystack = " ".join(
        str(value)
        for value in row.values()
        if value is not None and not isinstance(value, dict)
    ).lower()
    return search in haystack


def _filter_options(
    rows: list[dict[str, Any]],
    specs: dict[str, tuple[str, Callable[[dict[str, Any]], Any]]],
) -> dict[str, list[Any]]:
    """Return distinct filter option values."""
    return {
        key: sorted(
            {
                value
                for row in rows
                if (value := value_fn(row)) is not None and value != ""
            },
            key=lambda value: str(value).lower(),
        )
        for key, (_label, value_fn) in specs.items()
    }


def _compare_sort_values(left: Any, right: Any, sort_dir: int) -> int:
    """Compare sort values while keeping empty values last."""
    left_empty = _is_empty_sort_value(left)
    right_empty = _is_empty_sort_value(right)
    if left_empty and right_empty:
        return 0
    if left_empty:
        return 1
    if right_empty:
        return -1

    left_key = _sort_key(left)
    right_key = _sort_key(right)
    if left_key == right_key:
        return 0
    result = -1 if left_key < right_key else 1
    return result * sort_dir


def _is_empty_sort_value(value: Any) -> bool:
    """Return whether a table sort value should always sort last."""
    return value is None or value == ""


def _sort_key(value: Any) -> tuple[int, Any]:
    """Normalize non-empty sort values."""
    if value is None or value == "":
        return (1, "")
    if isinstance(value, bool):
        return (0, int(value))
    try:
        return (0, float(value))
    except (TypeError, ValueError):
        return (1, str(value).lower())


def _uplink_label(row: dict[str, Any]) -> str:
    """Return AP uplink label for filtering and sorting."""
    uplink = row.get("uplink")
    if uplink is None:
        return ""
    port = "" if row.get("uplink_port") is None else f" {row['uplink_port']}"
    if uplink == 0:
        return f"LAN{port}"
    if uplink == 2:
        return f"LAN-PON{port}"
    return f"Uplink {uplink}{port}"


def _ap_row_state(row: dict[str, Any]) -> str:
    """Return the badge value used by the AP table and its filters."""
    if state := row.get("state"):
        return state
    if row.get("online") is True:
        return "online"
    if (row.get("onu_status") or "").strip().casefold() == "online":
        return "link_up"
    return "offline"


def _ap_registry_info(
    hass: HomeAssistant,
    entry_id: str,
    data: RltechData | None,
    child_identities: ChildDeviceIdentities,
) -> dict[str, dict[str, object]]:
    """Return registry links keyed by AP MAC or standalone ONU serial."""
    if data is None:
        return {}

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    entity_lookup = {
        entry.unique_id: entry.entity_id
        for entry in er.async_entries_for_config_entry(entity_registry, entry_id)
        if entry.domain == "sensor" and entry.platform == DOMAIN and entry.unique_id
    }
    device_lookup = {}
    for device in dr.async_entries_for_config_entry(device_registry, entry_id):
        for domain, identifier in device.identifiers:
            if domain == DOMAIN:
                device_lookup[identifier] = device

    result: dict[str, dict[str, object]] = {}
    hardware_ids = {
        ap.mac: hardware_id
        for hardware_id, ap in child_identities.managed_aps(data.aps).items()
    }
    hardware_ids.update({
        sn: child_identities.resolve(sn)
        for sn in data.onu_only_serials()
    })
    for row_key, hardware_id in hardware_ids.items():
        if hardware_id is None:
            continue
        entities: dict[str, str] = {}
        identifier = child_device_identifier(entry_id, hardware_id)
        for key in AP_SENSOR_KEYS:
            unique_id = child_entity_unique_id(entry_id, hardware_id, key)
            entity_id = entity_lookup.get(unique_id)
            if entity_id:
                entities[key] = entity_id
        device = device_lookup.get(identifier)
        result[row_key] = {
            "device_id": device.id if device is not None else None,
            "entities": entities,
        }
        if device is not None and "online" in entities:
            result[row_key]["saved_ap_label"] = (
                device.name_by_user or (device.name or "").removeprefix("RLTech AP ")
            )
    return result
