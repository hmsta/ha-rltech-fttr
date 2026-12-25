"""RLTech OLT Web UI client and parsers."""

from __future__ import annotations

import asyncio
import ast
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
import html
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit
import zlib

try:
    import aiohttp
except ModuleNotFoundError:
    aiohttp = None  # type: ignore[assignment]

from .models import (
    RltechAp,
    RltechApDetail,
    RltechData,
    RltechLegacyOltSource,
    RltechLanPonPort,
    RltechLanPort,
    RltechOltStatus,
    RltechStation,
    is_discoverable_onu_serial,
    normalize_last_down_cause,
    normalize_sn,
)

_LOGGER = logging.getLogger(__name__)

STA_RE = re.compile(r"var\s+STA_manage\s*=\s*'((?:\\'|[^'])*)'", re.S)
AP_RE = re.compile(r"var\s+AP_manage\s*=\s*'((?:\\'|[^'])*)'", re.S)
JS_SINGLE_QUOTED_RE = r"((?:\\'|[^'])*)"

BANDWIDTH_MAP = {
    1: "20 MHz",
    2: "40 MHz",
    3: "20/40 MHz",
    4: "20/40/80 MHz",
    5: "20/40/80/160 MHz",
}
_BOOT_TIME_DRIFT_GRACE = timedelta(minutes=2)
# The OLT can truncate the embedded JSON when too many stations are requested.
_STATION_PAGE_SIZE = 50
ROMFILE_EXPORTS = frozenset({"romfile.cfg", "romfile_encode.cfg", "romfile_encrypt.cfg"})
_MAX_BACKUP_DOWNLOAD = 32 * 1024 * 1024


def _client_timeout(seconds: int) -> Any:
    if aiohttp is None:
        return None
    return aiohttp.ClientTimeout(total=seconds)


class RltechError(Exception):
    """Base integration API error."""


class AuthenticationError(RltechError):
    """The device rejected credentials or locked login."""


class AccountBusyError(RltechError):
    """The single Web UI account/session is already in use."""


class SessionExpired(RltechError):
    """Authenticated page access failed."""


class UnexpectedResponse(RltechError):
    """The device returned an unexpected response."""


class LegacyAuthenticationError(RltechError):
    """The legacy port-80 UI rejected credentials."""


def _backup_exports(page: str) -> list[str]:
    """Read the named exports from the authenticated upgrade page."""
    match = re.search(r"\bfunction\s+backup_settings\s*\([^)]*\)\s*\{([^}]+)\}", page)
    romfiles = (
        set(re.findall(r'''["']/([^/'"]+)["']''', match[1])) & ROMFILE_EXPORTS
        if match else set()
    )
    if len(romfiles) != 1:
        raise UnexpectedResponse("Upgrade page did not advertise one supported ROMFILE export")
    exports = [romfiles.pop()]
    if re.search(r"\bfunction\s+backup_acap_db\s*\(", page):
        exports.append("acap.db")
    return exports


def eboo_value(fields: Sequence[tuple[str, str]]) -> str:
    """Return the RLTech EBOOVALUE CRC for decoded ordered form fields."""
    cleartext = "".join(name + value for name, value in fields)
    return format(zlib.crc32(cleartext.encode("utf-8")) & 0xFFFFFFFF, "x")


def extract_embedded_json(page: str, variable: str) -> dict[str, Any]:
    """Extract and decode a Web UI JSON object embedded in a JS string."""
    regex = AP_RE if variable == "AP_manage" else STA_RE if variable == "STA_manage" else None
    if regex is None:
        regex = re.compile(rf"var\s+{re.escape(variable)}\s*=\s*'((?:\\'|[^'])*)'", re.S)
    match = regex.search(page)
    if match is None:
        raise SessionExpired(f"{variable} missing from response")
    payload = html.unescape(match.group(1)).replace("\\'", "'")
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise UnexpectedResponse(f"{variable} contains invalid JSON") from exc


def _extract_js_string(page: str, variable: str) -> str:
    """Extract a JavaScript single-quoted string assigned by var/let/const."""
    match = re.search(
        rf"(?:var|let|const)\s+{re.escape(variable)}\s*=\s*'{JS_SINGLE_QUOTED_RE}'",
        page,
        re.S,
    )
    if match is None:
        raise SessionExpired(f"{variable} missing from response")
    return html.unescape(match.group(1)).replace("\\'", "'")


def _extract_json_from_js_string(page: str, variable: str) -> dict[str, Any]:
    """Extract JSON from a JavaScript single-quoted string assignment."""
    payload = _extract_js_string(page, variable)
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise UnexpectedResponse(f"{variable} contains invalid JSON") from exc


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _none_if_na(value: Any) -> str | None:
    text = _text(value)
    if text is None or text.upper() == "N/A":
        return None
    return text


def _int(value: Any) -> int | None:
    text = _text(value)
    if text is None:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    text = _text(value)
    if text is None:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _bool_status(value: Any) -> bool | None:
    text = _text(value)
    if text is None:
        return None
    if text == "1":
        return True
    if text == "0":
        return False
    return None


def normalize_mac(value: Any) -> str | None:
    """Normalize a MAC address to colon-separated uppercase text."""
    text = _text(value)
    if text is None:
        return None
    clean = re.sub(r"[^0-9A-Fa-f]", "", text)
    if len(clean) != 12:
        return None
    return ":".join(clean[i : i + 2] for i in range(0, 12, 2)).upper()


def _channel_band(channel: int | None) -> str | None:
    if channel is None or channel <= 0:
        return None
    return "2.4 GHz" if channel <= 14 else "5 GHz"


def _bandwidth(value: Any) -> str | None:
    return BANDWIDTH_MAP.get(_int(value))


def _payload_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    code = str(payload.get("respCode", "0"))
    if code == "3":
        return []
    if code != "0":
        raise UnexpectedResponse(f"unexpected respCode {code}")
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    rows = data.get("list")
    return rows if isinstance(rows, list) else []


def _payload_total(payload: dict[str, Any]) -> int:
    return _int(payload.get("total")) or 0


def _normalize_ap_payloads(ap_payloads: Iterable[dict[str, Any]]) -> dict[str, RltechAp]:
    """Normalize AP payload pages into an AP map."""
    aps: dict[str, RltechAp] = {}
    conflicting_macs: set[str] = set()
    for payload in ap_payloads:
        for row in _payload_rows(payload):
            ap = normalize_ap(row)
            if ap is None or ap.mac in conflicting_macs:
                continue
            previous = aps.get(ap.mac)
            if previous is not None and normalize_sn(previous.sn) != normalize_sn(ap.sn):
                if previous.sn and ap.sn:
                    conflicting_macs.add(ap.mac)
                    del aps[ap.mac]
                    continue
                if not ap.sn:
                    continue
            aps[ap.mac] = ap
    return aps


def normalize_ap(row: dict[str, Any]) -> RltechAp | None:
    """Normalize one managed AP row."""
    mac = normalize_mac(row.get("Mac"))
    if mac is None:
        return None
    return RltechAp(
        mac=mac,
        ip=_text(row.get("IP")),
        model=_text(row.get("Model")),
        version=_text(row.get("Version")),
        online=_bool_status(row.get("Status")),
        profile=_text(row.get("Profile")),
        profile_idx=_text(row.get("ProfileIdx")),
        channel_24=_int(row.get("ChannelG24")),
        channel_5=_int(row.get("ChannelG5")),
        bssid_24=normalize_mac(row.get("BssidG24")),
        bssid_5=normalize_mac(row.get("BssidG5")),
        assoc_count=_int(row.get("Assoc")),
        alias=_text(row.get("Alias")),
        uplink=_int(row.get("Uplink")),
        uplink_port=_int(row.get("UplinkPort")),
        sn=_text(row.get("SN")),
        dev_sn=_text(row.get("DevSN")),
        upgrade_flag=_text(row.get("UpgradeFlag")),
    )


def parse_ap_detail(text: str) -> RltechApDetail:
    """Parse ap_online_detail.asp embedded AP and PON detail JSON."""
    ap_payload = _extract_json_from_js_string(text, "list_ap")
    ap_data = ap_payload.get("data")
    if not isinstance(ap_data, dict):
        raise UnexpectedResponse("list_ap missing data object")

    pon_payload = _extract_json_from_js_string(text, "list_pon")
    pon_data_raw = pon_payload.get("data")
    pon_data: dict[str, Any] = {}
    if isinstance(pon_data_raw, str) and pon_data_raw.strip():
        try:
            decoded = json.loads(pon_data_raw)
        except json.JSONDecodeError as exc:
            raise UnexpectedResponse("list_pon data contains invalid JSON") from exc
        if isinstance(decoded, dict):
            pon_data = decoded
    elif isinstance(pon_data_raw, dict):
        pon_data = pon_data_raw

    return RltechApDetail(
        mac=normalize_mac(ap_data.get("Mac")),
        ip=_text(ap_data.get("IP")),
        model=_text(ap_data.get("Model")),
        version=_text(ap_data.get("Version")),
        online=_bool_status(ap_data.get("Status")),
        profile=_text(ap_data.get("Profile")),
        alias=_text(ap_data.get("Alias")),
        sn=_text(ap_data.get("SN")),
        dev_sn=_text(ap_data.get("DevSN")),
        uplink=_int(ap_data.get("Uplink")),
        uplink_port=_int(ap_data.get("UplinkPort")),
        assoc_count=_int(ap_data.get("Assoc")),
        channel_24=_int(ap_data.get("ChannelG24")),
        channel_5=_int(ap_data.get("ChannelG5")),
        bssid_24=normalize_mac(ap_data.get("BssidG24")),
        bssid_5=normalize_mac(ap_data.get("BssidG5")),
        hostname=_text(ap_data.get("DevName")),
        sys_duration=_int(ap_data.get("SysDuration")),
        ram_size=_int(ap_data.get("RamSize")),
        flash_size=_int(ap_data.get("FlashSize")),
        cpu_usage=_float(ap_data.get("CPUUsage")),
        cpu_temperature=_float(ap_data.get("CPUTemp")),
        memory_usage=_float(ap_data.get("MEMUsage")),
        flash_usage=_float(ap_data.get("FlashUsage")),
        pon_id=_int(pon_data.get("pon_id")),
        onu_id=_int(pon_data.get("onu_id")),
        pon_sn=_text(pon_data.get("pon_sn")),
        onu_status=_text(pon_data.get("onu_status")),
        ont_distance=_int(pon_data.get("ont_distance")),
        optical_temperature=_float(pon_data.get("opt_temperature")),
        optical_current=_float(pon_data.get("opt_current")),
        optical_voltage=_float(pon_data.get("opt_voltage")),
        optical_tx_power=_float(pon_data.get("opt_tx_power")),
        optical_rx_power=_float(pon_data.get("opt_rx_power")),
        downstream_optical_rx_power=_float(pon_data.get("dnopt_rx_power")),
        optical_error_status=_int(pon_data.get("opt_err_status")),
        active=_bool_status(pon_data.get("active")),
        last_up_time=_text(pon_data.get("last_up_time")),
        last_down_time=_text(pon_data.get("last_down_time")),
        last_dying_gasp_time=_text(pon_data.get("last_dying_gasptime")),
        last_down_cause=normalize_last_down_cause(
            _text(pon_data.get("last_down_cause"))
        ),
        identify_vendor=_text(pon_data.get("identify_vendor")),
        equipment_id=_text(pon_data.get("equipment_id")),
        sn_address=_text(pon_data.get("sn_address")),
        hardware_version=_none_if_na(pon_data.get("hardware_version")),
        software_version=_none_if_na(pon_data.get("software_version")),
        firmware_version=_none_if_na(pon_data.get("fireware_version")),
    )


def normalize_station(
    row: dict[str, Any],
    *,
    now: datetime,
    aps: dict[str, RltechAp],
) -> RltechStation | None:
    """Normalize one station row."""
    mac = normalize_mac(row.get("Mac"))
    if mac is None:
        return None
    channel = _int(row.get("Channel"))
    ap_mac = normalize_mac(row.get("APMac"))
    ap = aps.get(ap_mac or "")
    reported_online = _bool_status(row.get("Status")) is not False
    return RltechStation(
        mac=mac,
        id=_text(row.get("ID")),
        reported_online=reported_online,
        home=reported_online,
        last_seen=now if reported_online else None,
        first_seen=now,
        ip=_text(row.get("IP")),
        hostname=_text(row.get("HostName")),
        ssid=_text(row.get("SSID")),
        ap_mac=ap_mac,
        ap_alias=ap.alias if ap else None,
        rssi=_int(row.get("RSSI")),
        rx_rate=_float(row.get("RxRate")),
        tx_rate=_float(row.get("TxRate")),
        rx_nego_rate=_float(row.get("RxNegoRate")),
        tx_nego_rate=_float(row.get("TxNegoRate")),
        uptime=_int(row.get("UpTime")),
        channel=channel,
        band=_channel_band(channel),
        bandwidth=_bandwidth(row.get("Bandwidth")),
        vlan=_int(row.get("Vlan")),
        total_count=_text(row.get("ToTalcnt")),
        update_time=_int(row.get("UpDateTime")),
    )


def _js_string(text: str, name: str) -> str | None:
    patterns = [
        rf"var\s+{re.escape(name)}\s*=\s*['\"]([^'\"]*)['\"]",
        rf"this\.{re.escape(name)}\s*=\s*['\"]([^'\"]*)['\"]",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.S)
        if match:
            return html.unescape(match.group(1).strip())
    return None


def _hidden_value(text: str, element_id: str) -> str | None:
    match = re.search(
        rf"id=['\"]{re.escape(element_id)}['\"][^>]*value=['\"]([^'\"]*)['\"]",
        text,
        re.I | re.S,
    )
    return html.unescape(match.group(1).strip()) if match else None


def _field_literal(text: str, name: str) -> str | None:
    patterns = [
        rf"{re.escape(name)}\s*[:=]\s*['\"]([^'\"]*)['\"]",
        rf"{re.escape(name)}['\"]?\s*,\s*['\"]([^'\"]*)['\"]",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.I | re.S)
        if match:
            return html.unescape(match.group(1).strip())
    return None


def _field_number(text: str, name: str) -> float | None:
    literal = _field_literal(text, name)
    if literal is not None:
        return _float(literal)
    match = re.search(rf"{re.escape(name)}\D+(-?\d+(?:\.\d+)?)", text, re.I | re.S)
    return _float(match.group(1)) if match else None


def _table_value(text: str, label: str) -> str | None:
    match = re.search(
        rf"<td[^>]*>\s*{re.escape(label)}:\s*</td>\s*<td[^>]*>(.*?)</td>",
        text,
        re.I | re.S,
    )
    if not match:
        return None
    value = match.group(1)
    script_literal = re.search(
        r"document\.write\(\s*['\"]([^'\"]*)['\"]\s*\)", value, re.I | re.S
    )
    if script_literal:
        return _none_if_na(html.unescape(script_literal.group(1).strip()))
    value = re.sub(r"<script\b.*?</script>", "", value, flags=re.I | re.S)
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value).replace("\xa0", " ")
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


def _table_number(text: str, label: str) -> float | None:
    value = _table_value(text, label)
    if value is None:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", value)
    return _float(match.group(0)) if match else None


def _duration(value: str | None) -> timedelta | None:
    """Parse vendor duration text such as '18 Days 20 Hour 37 Min 46 Sec'."""
    if value is None:
        return None
    total = 0
    for number, unit in re.findall(
        r"(\d+)\s*(days?|d|hours?|h|mins?|minutes?|m|secs?|seconds?|s)\b",
        value,
        re.I,
    ):
        amount = int(number)
        unit = unit.lower()
        if unit.startswith("d"):
            total += amount * 86400
        elif unit.startswith("h"):
            total += amount * 3600
        elif unit.startswith("m"):
            total += amount * 60
        elif unit.startswith("s"):
            total += amount
    return timedelta(seconds=total) if total else None


def _duration_text(duration: timedelta) -> str:
    """Format a duration in the same unit names used by the vendor UI."""
    total = max(0, int(duration.total_seconds()))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} Days")
    if hours or parts:
        parts.append(f"{hours} Hour")
    if minutes or parts:
        parts.append(f"{minutes} Min")
    parts.append(f"{seconds} Sec")
    return " ".join(parts)


def _function_var_literal(text: str, function_name: str, var_name: str) -> str | None:
    """Return a JavaScript var literal from a named function body."""
    match = re.search(rf"function\s+{re.escape(function_name)}\s*\(", text)
    if not match:
        return None
    body = text[match.end() : match.end() + 4000]
    var_match = re.search(
        rf"\bvar\s+{re.escape(var_name)}\s*=\s*['\"]([^'\"]*)['\"]",
        body,
    )
    return html.unescape(var_match.group(1).strip()) if var_match else None


def _script_wan_link_uptime(text: str) -> str | None:
    """Parse WAN link uptime rendered by sta-device.asp JavaScript."""
    is_wan_up = _function_var_literal(text, "wanUpTime", "IsWanUp")
    if is_wan_up in {"0", "N/A"}:
        return None
    cur_time = _int(_function_var_literal(text, "wanUpTime", "curTime"))
    wan_up_time = _int(_function_var_literal(text, "wanUpTime", "WanUpTime"))
    if cur_time is None or wan_up_time is None or cur_time < wan_up_time:
        return None
    return _duration_text(timedelta(seconds=cur_time - wan_up_time))


def parse_olt_status(text: str, *, now: datetime | None = None) -> RltechOltStatus:
    """Parse optional OLT/controller status values from sta-device.asp."""
    now = now or datetime.now(UTC)
    link_state = _int(_js_string(text, "LinkSta"))
    system_uptime = _table_value(text, "Run Time") or _field_literal(text, "sysUpTime")
    wan_table_value = _table_value(text, "WAN Link Up Time")
    wan_literal_value = _field_literal(text, "WanUpTime")
    wan_link_uptime = (
        wan_table_value
        if _duration(wan_table_value) is not None
        else _script_wan_link_uptime(text)
        or (
            wan_literal_value
            if wan_literal_value is not None and _duration(wan_literal_value) is not None
            else None
        )
    )
    system_duration = _duration(system_uptime)
    wan_duration = _duration(wan_link_uptime)
    return RltechOltStatus(
        pon_link_state=link_state,
        fec_state=(
            _int(_js_string(text, "fecState")) == 1
            if _js_string(text, "fecState") is not None
            else None
        ),
        pon_tx_frames=_int(_js_string(text, "PonSendPkt")),
        pon_rx_frames=_int(_js_string(text, "PonRecvPkt")),
        pon_up_since=_js_string(text, "ponuptime") or _hidden_value(text, "Uptime"),
        current_time=_none_if_na(_js_string(text, "curtime")),
        system_uptime=system_uptime,
        wan_link_uptime=wan_link_uptime,
        last_boot=now - system_duration if system_duration is not None else None,
        wan_link_up_since=now - wan_duration if wan_duration is not None else None,
        device_type=_table_value(text, "Device Type") or _field_literal(text, "DeviceType"),
        gateway_type=_table_value(text, "Gateway Type") or _field_literal(text, "ModelName"),
        cpu_temperature=_table_number(text, "CPU Temperature") or _field_number(text, "CpuTemp"),
        cpu_usage=_field_number(text, "CpuUsage"),
        memory_usage=_field_number(text, "MemoryUsage"),
        flash_usage=_field_number(text, "FlashUsage"),
        manufacturer=_table_value(text, "Manufacturer") or _field_literal(text, "Manufacturer"),
        serial_number=_table_value(text, "Serial Number") or _field_literal(text, "SerialNum"),
        hardware_version=_table_value(text, "Hardware Version") or _field_literal(text, "CustomerHWVersion"),
        software_version=_table_value(text, "Software Version") or _field_literal(text, "CustomerSWVersion"),
    )


def _stable_datetime(
    new_value: datetime | None,
    old_value: datetime | None,
    *,
    grace: timedelta = _BOOT_TIME_DRIFT_GRACE,
) -> datetime | None:
    """Keep derived timestamps stable across small uptime/poll timing drift."""
    if new_value is None or old_value is None:
        return new_value
    if abs(new_value - old_value) <= grace:
        return old_value
    return new_value


def _stabilize_olt_status(
    status: RltechOltStatus | None, previous: RltechData | None
) -> RltechOltStatus | None:
    """Preserve prior OLT boot/link timestamps when only parser drift changed."""
    return _stabilize_olt_status_against(
        status,
        previous.olt_status if previous is not None else None,
    )


def _stabilize_olt_status_against(
    status: RltechOltStatus | None,
    previous_status: RltechOltStatus | None,
) -> RltechOltStatus | None:
    """Stabilize derived OLT timestamps against one source's prior status."""
    if status is None or previous_status is None:
        return status
    return replace(
        status,
        last_boot=_stable_datetime(status.last_boot, previous_status.last_boot),
        wan_link_up_since=_stable_datetime(
            status.wan_link_up_since, previous_status.wan_link_up_since
        ),
    )


def parse_lan_ports(text: str) -> dict[int, RltechLanPort]:
    """Parse LAN Ethernet port rows from sta-user.asp."""
    try:
        payload = _extract_json_from_js_string(text, "lancntvalue")
    except SessionExpired:
        payload = None
    if payload is not None:
        rows = payload.get("data")
        ports: dict[int, RltechLanPort] = {}
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                port = _int(row.get("Port"))
                if port is None:
                    continue
                connected = _bool_status(row.get("LanState"))
                label = f"LANPON{port - 4}" if port > 4 else f"LAN-{port}"
                mode = _none_if_na(row.get("Mode"))
                if mode == "Full":
                    mode = "Full-Duplex"
                elif mode == "Half":
                    mode = "Half-Duplex"
                ports[port] = RltechLanPort(
                    port=port,
                    label=label,
                    status="connected"
                    if connected
                    else "disconnected"
                    if connected is False
                    else None,
                    connected=connected,
                    rate=_none_if_na(row.get("Negoration")),
                    mode=mode,
                )
        return ports

    match = re.search(r"Ethernet\s*=\s*(\[.*?\])\s*(?:;|\n)", text, re.S)
    if not match:
        return {}
    raw = re.sub(r",\s*null\s*(?=\])", "", match.group(1))
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UnexpectedResponse("Ethernet array contains invalid JSON") from exc

    ports: dict[int, RltechLanPort] = {}
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, list) or len(row) < 10:
            continue
        path = _text(row[0])
        port = _int(path.rsplit(".", 1)[-1]) if path and "." in path else index
        ports[port or index] = RltechLanPort(
            port=port or index,
            label=f"LAN-{port or index}",
            path=path,
            status=_none_if_na(row[1]),
            connected=(_none_if_na(row[1]) or "").lower() == "up",
            tx_bytes=_int(row[2]),
            tx_packets=_int(row[3]),
            tx_errors=_int(row[4]),
            tx_drops=_int(row[5]),
            rx_bytes=_int(row[6]),
            rx_packets=_int(row[7]),
            rx_errors=_int(row[8]),
            rx_drops=_int(row[9]),
        )
    return ports


def parse_lanpon_ports(text: str) -> dict[int, RltechLanPonPort]:
    """Parse LAN-PON port rows from sta-user.asp."""
    try:
        payload = extract_embedded_json(text, "ponport_info")
    except SessionExpired:
        return {}
    rows = payload.get("list")
    if not isinstance(rows, list):
        return {}

    ports: dict[int, RltechLanPonPort] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        ponid = _int(row.get("ponid"))
        if ponid is None:
            continue
        ports[ponid] = RltechLanPonPort(
            ponid=ponid,
            status=_none_if_na(row.get("status")),
            active=_none_if_na(row.get("active")),
            fec=_none_if_na(row.get("fec")),
            autoregister=_none_if_na(row.get("autoregister")),
            tx_power=_float(row.get("tx_power")),
            rx_power=_float(row.get("rx_power")),
            temperature=_float(row.get("temp")),
            voltage=_float(row.get("voltage")),
            current=_float(row.get("current")),
        )
    return ports


def _parse_js_call_args(text: str, function_name: str) -> list[tuple[Any, ...]]:
    """Parse simple JavaScript function call argument lists."""
    rows: list[tuple[Any, ...]] = []
    for args_text in re.findall(
        rf"(?<!function\s)\b{re.escape(function_name)}\s*\((.*?)\)\s*;",
        text,
        re.S,
    ):
        try:
            parsed = ast.literal_eval("(" + args_text.strip() + ",)")
        except (SyntaxError, ValueError):
            continue
        if isinstance(parsed, tuple):
            rows.append(parsed)
    return rows


def parse_legacy_runinfo(text: str, *, now: datetime | None = None) -> RltechOltStatus:
    """Parse OLT hardware status from the legacy runinfo.asp page."""
    now = now or datetime.now(UTC)
    for row in _parse_js_call_args(text, "X"):
        if len(row) != 12 or str(row[0]) == "ProName":
            continue
        system_uptime = _none_if_na(row[8])
        duration = _duration(system_uptime)
        return RltechOltStatus(
            system_uptime=system_uptime,
            last_boot=now - duration if duration is not None else None,
            gateway_type=_none_if_na(row[0]),
            cpu_usage=_float(row[9]),
            memory_usage=_float(row[10]),
            manufacturer="RLTech",
            serial_number=_none_if_na(row[11]),
            software_version=_none_if_na(row[1]),
        )
    raise UnexpectedResponse("runinfo.asp contains no OLT status row")


def parse_legacy_lan_ports(text: str) -> dict[int, RltechLanPort]:
    """Parse LAN link rows from the legacy lan_info.asp page."""
    ports: dict[int, RltechLanPort] = {}
    for row in _parse_js_call_args(text, "showPortInfo"):
        if len(row) != 6:
            continue
        label = _none_if_na(row[0])
        if label is None:
            continue
        port = _legacy_port_number(label)
        connected = str(row[1]).strip() == "1"
        mode = _none_if_na(row[2])
        if mode == "Full":
            mode = "Full-Duplex"
        elif mode == "Half":
            mode = "Half-Duplex"
        ports[port] = RltechLanPort(
            port=port,
            label=label,
            status="connected" if connected else "disconnected",
            connected=connected,
            rate=_none_if_na(row[3]),
            mode=mode,
            tx_bytes=_int(row[4]),
            rx_bytes=_int(row[5]),
        )
    return ports


def parse_legacy_lanpon_ports(text: str) -> dict[int, RltechLanPonPort]:
    """Parse LAN-PON optical rows from the legacy lanpon_info.asp page."""
    ports: dict[int, RltechLanPonPort] = {}
    for row in _parse_js_call_args(text, "showLANPonInfo"):
        if len(row) != 10:
            continue
        label = _none_if_na(row[0])
        if label is None:
            continue
        ponid = _legacy_pon_number(label)
        if ponid is None:
            continue
        ports[ponid] = RltechLanPonPort(
            ponid=ponid,
            status=_none_if_na(row[4]),
            active=_none_if_na(row[2]),
            fec=_none_if_na(row[1]),
            autoregister=_none_if_na(row[3]),
            tx_power=_float(_strip_units(row[5])),
            rx_power=_float(_strip_units(row[6])),
            temperature=_float(_strip_units(row[7])),
            voltage=_float(_strip_units(row[8])),
            current=_float(_strip_units(row[9])),
        )
    return ports


_LEGACY_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _parse_legacy_datetime(
    value: Any,
    *,
    local_timezone: tzinfo = UTC,
) -> datetime | None:
    """Parse legacy OLT timestamps such as 'Fri Aug 21 06:12:26 2026'."""
    text = _none_if_na(value)
    if text is None:
        return None
    match = re.fullmatch(
        r"[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+"
        r"(\d{1,2}):(\d{2}):(\d{2})\s+(\d{4})",
        text,
    )
    if not match:
        return None
    month = _LEGACY_MONTHS.get(match.group(1).lower())
    if month is None:
        return None
    try:
        return datetime(
            int(match.group(6)),
            month,
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
            int(match.group(5)),
            tzinfo=local_timezone,
        )
    except ValueError:
        return None


def parse_legacy_onu_mgmt(
    text: str,
    *,
    source_host: str | None = None,
    local_timezone: tzinfo = UTC,
) -> dict[str, list[RltechApDetail]]:
    """Parse AP/ONU optical rows from the legacy onu_mgmt.asp page."""
    rows: dict[str, list[RltechApDetail]] = defaultdict(list)
    for row in _parse_js_call_args(text, "R"):
        if len(row) != 8:
            continue
        sn = normalize_sn(row[1])
        if sn is None:
            continue
        tx_power, rx_power = _legacy_optical_pair(row[3])
        interface = _none_if_na(row[0])
        pon_id = onu_id = None
        if interface:
            parts = [_int(part) for part in interface.split("/")]
            if len(parts) > 1:
                pon_id = parts[1]
            if len(parts) > 2:
                onu_id = parts[2]
        rows[sn].append(RltechApDetail(
            sn=sn,
            pon_sn=sn,
            interface=interface,
            pon_id=pon_id,
            onu_id=onu_id,
            optical_tx_power=tx_power,
            optical_rx_power=rx_power,
            onu_status=_none_if_na(row[4]),
            register_status=_none_if_na(row[5]),
            reg_off_time=_parse_legacy_datetime(
                row[2],
                local_timezone=local_timezone,
            ),
            last_down_cause=normalize_last_down_cause(_none_if_na(row[7])),
            source_host=source_host,
        ))
    return dict(rows)


def _legacy_port_number(label: str) -> int:
    if match := re.fullmatch(r"LANPON(\d+)", label, re.I):
        return 4 + int(match.group(1))
    if match := re.fullmatch(r"LAN-(\d+)", label, re.I):
        return int(match.group(1))
    return _int(label) or 0


def _legacy_pon_number(label: str) -> int | None:
    if match := re.fullmatch(r"LANPON(\d+)", label, re.I):
        return int(match.group(1))
    return _int(label)


def _strip_units(value: Any) -> str | None:
    text = _text(value)
    if text is None:
        return None
    return (
        text.replace("dBm", "")
        .replace("℃", "")
        .replace("mA", "")
        .replace("V", "")
        .strip()
    )


def _legacy_optical_pair(value: Any) -> tuple[float | None, float | None]:
    text = _text(value)
    if text is None or "/" not in text or text.upper() == "N/A":
        return None, None
    tx_text, rx_text = text.split("/", 1)
    return _float(_strip_units(tx_text)), _float(_strip_units(rx_text))


def normalize_snapshot(
    ap_payloads: Iterable[dict[str, Any]],
    station_payloads: Iterable[dict[str, Any]],
    *,
    olt_html: str | None,
    user_html: str | None = None,
    previous: RltechData | None = None,
    now: datetime | None = None,
    station_retention: int = 3600,
    poll_duration_ms: int | None = None,
    ap_details: dict[str, RltechApDetail] | None = None,
) -> RltechData:
    """Normalize AP, station, and optional OLT responses into HA-friendly data."""
    now = now or datetime.now(UTC)

    aps = _normalize_ap_payloads(ap_payloads)

    stations: dict[str, RltechStation] = {}
    for payload in station_payloads:
        for row in _payload_rows(payload):
            station = normalize_station(row, now=now, aps=aps)
            if station is not None:
                if previous is not None and station.mac in previous.stations:
                    station = replace(
                        station,
                        first_seen=previous.stations[station.mac].first_seen
                        or station.first_seen,
                    )
                stations[station.mac] = station

    if previous is not None:
        for mac, old in previous.stations.items():
            if mac in stations:
                continue
            if old.last_seen is not None:
                age = (now - old.last_seen).total_seconds()
                if age >= station_retention:
                    continue
                stations[mac] = old

    olt_status = parse_olt_status(olt_html, now=now) if olt_html is not None else None

    if ap_details is None and previous is not None:
        ap_details = {
            mac: detail for mac, detail in previous.ap_details.items()
            if mac in aps and mac in previous.aps
            and normalize_sn(aps[mac].sn) == normalize_sn(previous.aps[mac].sn)
        }

    return RltechData(
        aps=aps,
        ap_details=ap_details or {},
        stations=stations,
        olt_status=_stabilize_olt_status(olt_status, previous),
        lan_ports=parse_lan_ports(user_html) if user_html is not None else {},
        lanpon_ports=parse_lanpon_ports(user_html) if user_html is not None else {},
        last_success=now,
        last_success_8080=now,
        poll_duration_ms=poll_duration_ms,
    )


def _onu_registration_priority(
    detail: RltechApDetail, previous: RltechApDetail | None,
) -> tuple[int, datetime, bool, str, str]:
    """Prefer a live registration, then the most recent event across PON ports."""
    status = (detail.onu_status or "").strip().casefold()
    return (
        {"online": 2, "offline": 1}.get(status, 0),
        detail.reg_off_time or datetime.min.replace(tzinfo=UTC),
        previous is not None
        and detail.source_host == previous.source_host
        and detail.interface == previous.interface,
        detail.source_host or "",
        detail.interface or "",
    )


def _merge_legacy_onu_readings(
    aps: dict[str, RltechAp],
    details_by_sn: dict[str, list[RltechApDetail]],
    previous: RltechData | None,
    *,
    now: datetime,
    successful_hosts: set[str],
) -> dict[str, RltechApDetail]:
    """Refresh AP and standalone ONU readings from the configured OLTs."""
    ap_serials = {normalize_sn(ap.sn) for ap in aps.values()}
    previous_details = previous.onu_by_serial if previous is not None else {}
    readings = {
        sn: detail for sn, detail in previous_details.items()
        if sn in ap_serials or detail.source_host not in successful_hosts
    }
    for sn, observations in details_by_sn.items():
        if sn not in ap_serials and not is_discoverable_onu_serial(sn):
            continue
        candidates = {
            (detail.source_host, detail.interface): detail for detail in observations
        }
        if not candidates:
            continue
        previous_detail = previous_details.get(sn)
        candidate = max(
            candidates.values(),
            key=lambda detail: _onu_registration_priority(detail, previous_detail),
        )
        if (
            previous_detail is not None
            and previous_detail.source_host != candidate.source_host
            and previous_detail.source_host not in successful_hosts
            and (candidate.onu_status or "").strip().casefold() != "online"
        ):
            # An offline record on another OLT cannot establish a move.
            continue
        readings[sn] = replace(candidate, last_update=now)
    return readings


class RltechClient:
    """Minimal async client for the RLTech OLT Web UI."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        legacy_base_urls: Sequence[str] | None = None,
        legacy_username: str | None = None,
        legacy_password: str | None = None,
        ap_username: str | None = None,
        ap_password: str | None = None,
        timeout: int = 10,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.legacy_base_urls = [url.rstrip("/") for url in legacy_base_urls or []]
        self.legacy_username = legacy_username or ""
        self.legacy_password = legacy_password or ""
        self.ap_username = ap_username or username
        self.ap_password = ap_password or password
        self.timeout = timeout
        self.token: str | None = None
        self._lock = asyncio.Lock()
        self._ap_detail_cursor = 0

    async def _login_to_base_url(
        self,
        session: Any,
        base_url: str,
        username: str,
        password: str,
    ) -> str:
        """Authenticate to one ecntToken Web UI base URL and return its token."""
        base_url = base_url.rstrip("/")
        fields = [
            ("username", username),
            ("password", password),
            ("Language_Flag", "0"),
            ("selectLanguage", "English"),
        ]
        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Cookie": "EBOOVALUE=ecntBaorga; loginTimes=0",
            "Origin": base_url,
            "Referer": f"{base_url}/cgi-bin/login.asp",
            "X-Requested-With": "XMLHttpRequest",
        }
        async with session.post(
            f"{base_url}/cgi-bin/check_auth.json",
            data=fields,
            headers=headers,
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text()
            if response.status != 200:
                raise AuthenticationError(f"login HTTP status {response.status}")
        try:
            result = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AuthenticationError("login did not return JSON") from exc

        if str(result.get("Locked", "0")) == "1":
            raise AuthenticationError("Web login is locked")
        if str(result.get("Logged", "0")) != "0":
            raise AccountBusyError("account is already logged into the Web UI")
        if str(result.get("Privilege", "0")) == "0":
            raise AuthenticationError("invalid username/password or no privilege")
        if str(result.get("Active", "0")) != "1":
            raise AuthenticationError("account is not active")

        token = str(result.get("ecntToken", ""))
        if not token or set(token) == {"0"}:
            raise AuthenticationError("login returned no usable token")
        return token

    async def login(self, session: Any) -> None:
        """Authenticate and retain the returned token."""
        self.token = await self._login_to_base_url(
            session,
            self.base_url,
            self.username,
            self.password,
        )

    async def logout(self, session: Any) -> None:
        """Log out the retained Web UI token."""
        if self.token is None:
            return
        token = self.token
        headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Cookie": f"ecntToken={token}",
            "Referer": f"{self.base_url}/cgi-bin/sta-device.asp",
        }
        async with session.get(
            f"{self.base_url}/cgi-bin/logout.cgi",
            headers=headers,
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            await response.read()
            if response.status != 200:
                raise UnexpectedResponse(f"logout HTTP status {response.status}")
        self.token = None

    async def validate_credentials(self, session: Any, username: str, password: str) -> None:
        """Test credentials without competing with this client's normal requests."""
        async with self._lock:
            await self.logout(session)
            self.token = await self._login_to_base_url(session, self.base_url, username, password)
            await self.logout(session)

    async def close_session(self, session: Any) -> None:
        """Close the retained session after any ongoing request finishes."""
        async with self._lock:
            await self.logout(session)

    def _require_token(self) -> str:
        if self.token is None:
            raise SessionExpired("not authenticated")
        return self.token

    async def fetch_config_backup(self, session: Any) -> dict[str, bytes]:
        """Download the controller's read-only exports in one serialized login."""
        async with self._lock:
            await self.logout(session)
            try:
                await self.login(session)
                page = await self._fetch_backup_resource(session, "/cgi-bin/upgrade.asp")
                exports = _backup_exports(page.decode("utf-8", errors="replace"))
                return {
                    filename: await self._fetch_backup_resource(session, f"/{filename}")
                    for filename in exports
                }
            finally:
                try:
                    await self.logout(session)
                except Exception:  # noqa: BLE001 - keep the token for a later cleanup attempt
                    _LOGGER.warning("RLTech could not log out after the configuration backup")

    async def _fetch_backup_resource(self, session: Any, path: str) -> bytes:
        """Read a bounded response without following login redirects."""
        page = f"{self.base_url}/cgi-bin/upgrade.asp"
        async with session.get(
            f"{self.base_url}{path}",
            headers={"Cookie": f"ecntToken={self._require_token()}", "Referer": page},
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            if response.status != 200:
                raise UnexpectedResponse(f"Backup resource {path} returned HTTP {response.status}")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > _MAX_BACKUP_DOWNLOAD:
                    raise UnexpectedResponse(f"Backup resource {path} exceeded the size limit")
            if path != "/cgi-bin/upgrade.asp":
                content_type = response.headers.get("Content-Type", "").lower()
                if content_type.startswith(("text/html", "application/xhtml+xml")):
                    raise UnexpectedResponse(f"Backup resource {path} returned a web page")
        return bytes(data)

    async def fetch_device_html(self, session: Any) -> str:
        """Fetch the optional OLT/controller status page."""
        token = self._require_token()
        url = f"{self.base_url}/cgi-bin/sta-device.asp"
        async with session.get(
            url,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Cookie": f"ecntToken={token}",
                "Referer": url,
            },
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            if 300 <= response.status < 400:
                raise SessionExpired("device-status request redirected")
            if response.status != 200:
                raise UnexpectedResponse(f"device-status HTTP status {response.status}")
        if "check_auth.json" in text and "username" in text:
            raise SessionExpired("device-status request returned login page")
        return text

    async def fetch_user_html(self, session: Any) -> str:
        """Fetch LAN and LAN-PON status from sta-user.asp."""
        token = self._require_token()
        url = f"{self.base_url}/cgi-bin/sta-user.asp"
        async with session.get(
            url,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Cookie": f"ecntToken={token}",
                "Referer": url,
            },
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            if 300 <= response.status < 400:
                raise SessionExpired("user-status request redirected")
            if response.status != 200:
                raise UnexpectedResponse(f"user-status HTTP status {response.status}")
        if "check_auth.json" in text and "username" in text:
            raise SessionExpired("user-status request returned login page")
        return text

    async def fetch_station_page(
        self,
        session: Any,
        *,
        page: int = 1,
        page_size: int = _STATION_PAGE_SIZE,
    ) -> dict[str, Any]:
        """Fetch one station-list page."""
        token = self._require_token()
        fields = [
            ("pageidx_rows", f"{page},{page_size}"),
            ("filterkey_value", "Mac,"),
            ("search_item", "0"),
            ("search_condition", ""),
            ("auto_refresh", "0"),
            ("txtMaxRows", str(page_size)),
            ("txtCurPageIndex", str(page)),
            ("rebootToChangeMode", "Yes"),
        ]
        url = f"{self.base_url}/cgi-bin/ap_wlan_ac_client_list.asp"
        async with session.post(
            url,
            data=fields,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": f"ecntToken={token}; EBOOVALUE={eboo_value(fields)}",
                "Origin": self.base_url,
                "Referer": url,
            },
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            if 300 <= response.status < 400:
                raise SessionExpired("station request redirected")
            if response.status != 200:
                raise UnexpectedResponse(f"station HTTP status {response.status}")
        payload = extract_embedded_json(text, "STA_manage")
        if not isinstance(payload, dict):
            raise UnexpectedResponse("station response is not an object")
        if any(not isinstance(row, dict) for row in _payload_rows(payload)):
            raise UnexpectedResponse("station list contains a non-object row")
        return payload

    async def fetch_ap_page(
        self,
        session: Any,
        *,
        page: int = 1,
        page_size: int = 10000,
    ) -> dict[str, Any]:
        """Fetch one managed-AP inventory page."""
        token = self._require_token()
        fields = [
            ("pageidx_rows", f"{page},{page_size}"),
            ("filtervalue", ""),
            ("filterkey_value", ""),
            ("upgrade_mac", "0"),
            ("upgrade_action", ""),
            ("delete", "0"),
            ("search_item", "0"),
            ("search_condition", ""),
            ("auto_refresh", "0"),
            ("txtMaxRows", str(page_size)),
            ("txtCurPageIndex", str(page)),
            ("get_value", "0"),
            ("save_value", "0"),
            ("click_num", "0"),
            ("rebootToChangeMode", "Yes"),
        ]
        url = f"{self.base_url}/cgi-bin/ap_online_list.asp"
        async with session.post(
            url,
            data=fields,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": f"ecntToken={token}; EBOOVALUE={eboo_value(fields)}",
                "Origin": self.base_url,
                "Referer": url,
            },
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            if 300 <= response.status < 400:
                raise SessionExpired("AP inventory request redirected")
            if response.status != 200:
                raise UnexpectedResponse(f"AP inventory HTTP status {response.status}")
        return extract_embedded_json(text, "AP_manage")

    async def fetch_ap_detail_html(self, session: Any, ap: RltechAp) -> str:
        """Fetch one managed-AP detail page."""
        token = self._require_token()
        if not ap.sn:
            raise UnexpectedResponse("AP detail request needs AP SN")
        mac_key = re.sub(r"[^0-9A-Fa-f]", "", ap.mac).upper()
        param1 = f"{mac_key}_{ap.sn}"
        url = f"{self.base_url}/cgi-bin/ap_online_detail.asp"
        async with session.get(
            f"{url}?param1={param1}&param2={ap.sn}",
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Cookie": f"ecntToken={token}",
                "Referer": f"{self.base_url}/cgi-bin/ap_online_list.asp",
            },
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            if 300 <= response.status < 400:
                raise SessionExpired("AP detail request redirected")
            if response.status != 200:
                raise UnexpectedResponse(f"AP detail HTTP status {response.status}")
        if "check_auth.json" in text and "username" in text:
            raise SessionExpired("AP detail request returned login page")
        return text

    async def reboot_ap(self, session: Any, ap: RltechAp) -> None:
        """Reboot one managed AP through its direct Web UI."""
        if not ap.ip:
            raise UnexpectedResponse("AP reboot needs AP IP address")
        base_url = urlunsplit(("http", ap.ip, "", "", ""))
        fields = [
            ("rebootflag", "1"),
            ("restoreFlag", "1"),
            ("isCUCSupport", "0"),
        ]
        async with self._lock:
            token = await self._login_to_base_url(
                session,
                base_url,
                self.ap_username,
                self.ap_password,
            )
            url = f"{base_url}/cgi-bin/mag-reset.asp"
            async with session.post(
                url,
                data=fields,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": f"ecntToken={token}; EBOOVALUE={eboo_value(fields)}",
                    "Origin": base_url,
                    "Referer": url,
                },
                allow_redirects=False,
                timeout=_client_timeout(self.timeout),
            ) as response:
                await response.read()
                if response.status not in {200, 204, 302, 303}:
                    raise UnexpectedResponse(f"AP reboot HTTP status {response.status}")

    async def _fetch_all(
        self,
        fetch_page: Any,
        session: Any,
        *,
        page_size: int = 10000,
    ) -> list[dict[str, Any]]:
        pages = []
        page = 1
        seen = 0
        while True:
            payload = await fetch_page(session, page=page, page_size=page_size)
            pages.append(payload)
            rows = _payload_rows(payload)
            seen += len(rows)
            total = _payload_total(payload)
            if not rows or seen >= total:
                return pages
            page += 1

    def _ap_detail_due(
        self,
        aps: dict[str, RltechAp],
        previous: RltechData | None,
        *,
        now: datetime,
        scan_interval: int,
        detail_interval: int,
    ) -> list[RltechAp]:
        """Return APs due for slow detail polling with a stable jitter."""
        if detail_interval <= 0:
            return []
        previous_details = previous.ap_details if previous is not None else {}
        polls_per_detail_interval = max(1, detail_interval // max(1, scan_interval))
        max_per_poll = max(
            1, (len(aps) + polls_per_detail_interval - 1) // polls_per_detail_interval
        )
        ordered_aps = sorted(
            (ap for ap in aps.values() if ap.sn),
            key=lambda ap: (
                zlib.crc32((ap.sn or ap.mac).encode("utf-8")),
                ap.sn or ap.mac,
            ),
        )
        missing = [
            ap
            for ap in ordered_aps
            if previous_details.get(ap.mac) is None
            or previous_details[ap.mac].last_update is None
        ]
        if missing:
            return self._ap_detail_batch(missing, max_per_poll)

        due: list[tuple[float, str, RltechAp]] = []
        for ap in ordered_aps:
            detail = previous_details.get(ap.mac)
            if detail is not None and detail.last_update is not None:
                age = (now - detail.last_update).total_seconds()
                if age < detail_interval:
                    continue
                priority = age
            else:
                priority = float(detail_interval)
            due.append((priority, ap.sn, ap))

        due.sort(key=lambda item: (-item[0], item[1]))
        return [ap for _, _, ap in due[:max_per_poll]]

    def _ap_detail_batch(self, aps: list[RltechAp], limit: int) -> list[RltechAp]:
        """Return a rotating AP detail batch."""
        if not aps or limit <= 0:
            return []
        start = self._ap_detail_cursor % len(aps)
        count = min(limit, len(aps))
        batch = [aps[(start + offset) % len(aps)] for offset in range(count)]
        self._ap_detail_cursor = (start + count) % len(aps)
        return batch

    async def _fetch_due_ap_details(
        self,
        session: Any,
        aps: dict[str, RltechAp],
        previous: RltechData | None,
        *,
        now: datetime,
        scan_interval: int,
        detail_interval: int,
    ) -> dict[str, RltechApDetail]:
        """Fetch due AP detail pages and preserve last good detail values."""
        details = {
            mac: detail
            for mac, detail in (previous.ap_details if previous is not None else {}).items()
            if mac in aps
        }
        for ap in self._ap_detail_due(
            aps,
            previous,
            now=now,
            scan_interval=scan_interval,
            detail_interval=detail_interval,
        ):
            try:
                detail = parse_ap_detail(await self.fetch_ap_detail_html(session, ap))
            except Exception as err:  # noqa: BLE001 - keep polling other APs
                _LOGGER.debug("Unable to fetch AP detail for %s: %s", ap.mac, err)
                continue
            details[ap.mac] = replace(detail, last_update=now)
        return details

    async def legacy_login(self, session: Any, base_url: str, ltime: int) -> None:
        """Log into the legacy port-80 UI."""
        fields = {
            "ltime": str(ltime),
            "interval": "0",
            "lang": "en",
            "role": "15",
            "word": self.legacy_username,
            "code": self.legacy_password,
        }
        async with session.post(
            f"{base_url}/goform/setLoginCfg",
            data=fields,
            headers=self._legacy_headers(base_url, ltime, f"{base_url}/login_en.asp"),
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            location = response.headers.get("Location", "")
            if response.status not in {200, 302}:
                raise LegacyAuthenticationError(f"legacy login HTTP status {response.status}")
            if "error=1" in location or "error=1" in text:
                raise LegacyAuthenticationError("legacy username/password rejected")

    async def legacy_logout(self, session: Any, base_url: str, ltime: int) -> None:
        """Log out of the legacy port-80 UI."""
        fields = {
            "ltime": str(ltime),
            "language": "en",
        }
        async with session.post(
            f"{base_url}/goform/setLogoutCfg",
            data=fields,
            headers=self._legacy_headers(base_url, ltime, f"{base_url}/top.asp?ltime={ltime}"),
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            await response.read()

    async def legacy_fetch_html(
        self,
        session: Any,
        base_url: str,
        ltime: int,
        path: str,
    ) -> str:
        """Fetch one legacy port-80 page."""
        async with session.get(
            f"{base_url}{path}",
            headers=self._legacy_headers(base_url, ltime, f"{base_url}/index.asp"),
            allow_redirects=False,
            timeout=_client_timeout(self.timeout),
        ) as response:
            text = await response.text(errors="replace")
            if 300 <= response.status < 400:
                raise SessionExpired(
                    f"legacy request redirected to {response.headers.get('Location')}"
                )
            if response.status != 200:
                raise UnexpectedResponse(f"legacy HTTP status {response.status}")
        return text

    def _legacy_headers(self, base_url: str, ltime: int, referer: str) -> dict[str, str]:
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": f"ltime={ltime}; interval=0; role=15",
            "Origin": base_url,
            "Referer": referer,
            "User-Agent": "Mozilla/5.0",
        }

    async def _fetch_legacy_source(
        self,
        session: Any,
        base_url: str,
        *,
        now: datetime,
        local_timezone: tzinfo = UTC,
    ) -> tuple[
        RltechOltStatus, dict[int, RltechLanPort], dict[int, RltechLanPonPort],
        dict[str, list[RltechApDetail]],
    ]:
        """Fetch one complete legacy port-80 source."""
        ltime = int(time.time())
        await self.legacy_login(session, base_url, ltime)
        try:
            runinfo_html = await self.legacy_fetch_html(
                session, base_url, ltime, f"/runinfo.asp?ltime={ltime}"
            )
            lan_html = await self.legacy_fetch_html(
                session, base_url, ltime, f"/lan_info.asp?ltime={ltime}"
            )
            lanpon_html = await self.legacy_fetch_html(
                session, base_url, ltime, f"/lanpon_info.asp?ltime={ltime}"
            )
            onu_details = await self._fetch_legacy_onu_details(
                session,
                base_url,
                ltime,
                local_timezone=local_timezone,
            )
            return (
                parse_legacy_runinfo(runinfo_html, now=now),
                parse_legacy_lan_ports(lan_html),
                parse_legacy_lanpon_ports(lanpon_html),
                onu_details,
            )
        finally:
            try:
                await asyncio.shield(self.legacy_logout(session, base_url, ltime))
            except Exception as err:  # noqa: BLE001 - legacy logout should not poison data
                _LOGGER.warning("RLTech legacy logout cleanup failed for %s: %s", base_url, err)

    async def _fetch_legacy_onu_details(
        self,
        session: Any,
        base_url: str,
        ltime: int,
        *,
        local_timezone: tzinfo = UTC,
    ) -> dict[str, list[RltechApDetail]]:
        """Fetch all legacy ONU pages from one source."""
        details: dict[str, list[RltechApDetail]] = defaultdict(list)
        for page in range(1, 21):
            html_text = await self.legacy_fetch_html(
                session,
                base_url,
                ltime,
                f"/onu_mgmt.asp?{urlencode({'page': page, 'port_id': 0, 'ltime': ltime})}",
            )
            page_details = parse_legacy_onu_mgmt(
                html_text,
                source_host=urlsplit(base_url).hostname or base_url,
                local_timezone=local_timezone,
            )
            if not page_details:
                break
            for sn, observations in page_details.items():
                details[sn].extend(observations)
        return details

    async def _fetch_legacy_snapshot(
        self,
        session: Any,
        aps: dict[str, RltechAp],
        previous: RltechData | None,
        *,
        now: datetime,
        local_timezone: tzinfo = UTC,
    ) -> tuple[
        RltechOltStatus | None,
        dict[int, RltechLanPort],
        dict[int, RltechLanPonPort],
        dict[str, RltechApDetail],
        dict[str, RltechLegacyOltSource],
    ]:
        """Fetch and merge all configured legacy port-80 sources."""
        if not self.legacy_base_urls:
            return None, {}, {}, {}, {}
        olt_status = None
        lan_ports: dict[int, RltechLanPort] = {}
        lanpon_ports: dict[int, RltechLanPonPort] = {}
        by_sn: dict[str, list[RltechApDetail]] = defaultdict(list)
        sources: dict[str, RltechLegacyOltSource] = {}
        source_error = False
        for index, base_url in enumerate(self.legacy_base_urls):
            host = urlsplit(base_url).hostname or base_url
            try:
                source_status, source_lan, source_lanpon, source_onus = (
                    await self._fetch_legacy_source(
                        session,
                        base_url,
                        now=now,
                        local_timezone=local_timezone,
                    )
                )
            except Exception as err:  # noqa: BLE001 - keep other source / last good values
                source_error = True
                _LOGGER.warning("Unable to fetch RLTech legacy status from %s: %s", base_url, err)
                continue
            previous_source = (
                previous.legacy_sources.get(host) if previous is not None else None
            )
            source_status = _stabilize_olt_status_against(
                source_status,
                previous_source.olt_status if previous_source is not None else None,
            )
            if index == 0:
                olt_status = source_status
                lan_ports = source_lan
                lanpon_ports = source_lanpon
            sources[host] = RltechLegacyOltSource(
                host=host,
                base_url=base_url,
                olt_status=source_status,
                lan_ports=source_lan,
                lanpon_ports=source_lanpon,
                last_success=now,
            )
            for sn, observations in source_onus.items():
                by_sn[sn].extend(observations)

        successful_hosts = set(sources)
        if source_error and previous is not None:
            olt_status = olt_status or previous.olt_status
            if not lan_ports:
                lan_ports = previous.lan_ports
            if not lanpon_ports:
                lanpon_ports = previous.lanpon_ports
            for host, source in previous.legacy_sources.items():
                sources.setdefault(host, source)

        onu_by_serial = _merge_legacy_onu_readings(
            aps, by_sn, previous, now=now, successful_hosts=successful_hosts,
        )
        return olt_status, lan_ports, lanpon_ports, onu_by_serial, sources

    async def fetch_snapshot(
        self,
        session: Any,
        *,
        previous: RltechData | None = None,
        station_retention: int = 3600,
        include_ap_inventory: bool = True,
        include_station_inventory: bool = True,
        include_hardware_status: bool = True,
        scan_interval: int = 60,
        local_timezone: tzinfo = UTC,
    ) -> RltechData:
        """Fetch one snapshot, keeping 8080 inventory and port-80 status independent."""
        async with self._lock:
            started = time.monotonic()
            now = datetime.now(UTC)
            ap_pages: list[dict[str, Any]] = []
            station_pages: list[dict[str, Any]] = []
            primary_error: Exception | None = None
            primary_attempted = include_ap_inventory or include_station_inventory
            station_inventory_succeeded = False

            if primary_attempted:
                if self.token is not None:
                    try:
                        await self.logout(session)
                    except Exception as exc:  # noqa: BLE001 - stale cleanup must not block refresh
                        _LOGGER.warning(
                            "RLTech stale session cleanup failed before login: %s", exc
                        )
                        self.token = None

                try:
                    await self.login(session)
                    ap_pages = (
                        await self._fetch_all(self.fetch_ap_page, session)
                        if include_ap_inventory
                        else []
                    )
                except AuthenticationError as exc:
                    _LOGGER.warning(
                        "Unable to authenticate to RLTech 8080 inventory: %s", exc
                    )
                    primary_error = exc
                except Exception as exc:  # noqa: BLE001 - port 80 can still refresh
                    _LOGGER.warning("Unable to fetch RLTech 8080 inventory: %s", exc)
                    primary_error = exc
                else:
                    if include_station_inventory:
                        try:
                            station_pages = await self._fetch_all(
                                self.fetch_station_page, session, page_size=_STATION_PAGE_SIZE,
                            )
                        except Exception as exc:  # noqa: BLE001 - AP inventory can still refresh
                            _LOGGER.warning("Unable to fetch RLTech 8080 stations: %s", exc)
                            if not include_ap_inventory:
                                primary_error = exc
                        else:
                            station_inventory_succeeded = True
                finally:
                    try:
                        await asyncio.shield(self.logout(session))
                    except Exception as exc:
                        _LOGGER.warning("RLTech logout cleanup failed: %s", exc)

            aps = (
                _normalize_ap_payloads(ap_pages)
                if primary_error is None
                else previous.aps
                if previous is not None
                else {}
            )
            olt_status = None
            lan_ports: dict[int, RltechLanPort] = {}
            lanpon_ports: dict[int, RltechLanPonPort] = {}
            onu_by_serial: dict[str, RltechApDetail] = {}
            legacy_sources: dict[str, RltechLegacyOltSource] = {}
            if include_hardware_status:
                olt_status, lan_ports, lanpon_ports, onu_by_serial, legacy_sources = (
                    await self._fetch_legacy_snapshot(
                        session,
                        aps,
                        previous,
                        now=now,
                        local_timezone=local_timezone,
                    )
                )
            any_legacy_success = any(
                source.last_success == now for source in legacy_sources.values()
            )
            primary_legacy_host = None
            if self.legacy_base_urls:
                primary_legacy_url = self.legacy_base_urls[0]
                primary_legacy_host = (
                    urlsplit(primary_legacy_url).hostname or primary_legacy_url
                )
            primary_legacy_source = (
                legacy_sources.get(primary_legacy_host)
                if primary_legacy_host is not None
                else None
            )
            primary_legacy_success = bool(
                primary_legacy_source
                and primary_legacy_source.last_success == now
            )

            if primary_error is None:
                data = normalize_snapshot(
                    ap_pages,
                    station_pages,
                    olt_html=None,
                    user_html=None,
                    previous=previous,
                    now=now,
                    station_retention=(
                        station_retention if station_inventory_succeeded else 0
                    ),
                    poll_duration_ms=int((time.monotonic() - started) * 1000),
                    ap_details=None if include_hardware_status else {},
                )
                if not primary_attempted:
                    data = replace(
                        data,
                        last_success=previous.last_success if previous else None,
                        last_success_8080=(
                            previous.last_success_8080 if previous else None
                        ),
                    )
                if not station_inventory_succeeded and previous is not None:
                    data = replace(data, stations=previous.stations)
            elif previous is not None and any_legacy_success:
                data = replace(
                    previous,
                    poll_duration_ms=int((time.monotonic() - started) * 1000),
                )
            elif include_hardware_status and any_legacy_success:
                data = RltechData(
                    aps={},
                    stations={},
                    last_success_80=now if primary_legacy_success else None,
                    poll_duration_ms=int((time.monotonic() - started) * 1000),
                )
            else:
                raise primary_error

            return replace(
                data,
                olt_status=(
                    _stabilize_olt_status(olt_status, previous)
                    if olt_status is not None
                    else data.olt_status
                ),
                lan_ports=lan_ports or data.lan_ports,
                lanpon_ports=lanpon_ports or data.lanpon_ports,
                legacy_sources=legacy_sources or data.legacy_sources,
                last_success_80=(
                    now
                    if primary_legacy_success
                    else previous.last_success_80
                    if previous is not None
                    else data.last_success_80
                ),
                onu_by_serial=onu_by_serial,
            )
