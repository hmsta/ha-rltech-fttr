"""Config flow for RLTech FTTR."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AccountBusyError, AuthenticationError, RltechClient
from .const import (
    CONF_AP_PASSWORD,
    CONF_AP_USERNAME,
    CONF_BACKUP_RETENTION,
    CONF_BACKUP_TIME,
    CONF_BASE_URL,
    CONF_CONFIGURATION_BACKUPS,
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
    CONF_NIGHTLY_BACKUP,
    CONF_AP_AREA_ID,
    CONF_SCAN_INTERVAL,
    CONF_STATION_STALE_AFTER,
    CONF_ENABLE_STATION_POLLING,
    DEFAULT_BASE_URL,
    DEFAULT_AP_PASSWORD,
    DEFAULT_AP_USERNAME,
    DEFAULT_BACKUP_RETENTION,
    DEFAULT_BACKUP_TIME,
    DEFAULT_USERNAME,
    DEFAULT_ENABLE_HARDWARE_STATUS,
    DEFAULT_ENABLE_AP_POLLING,
    DEFAULT_ENABLE_MQTT,
    DEFAULT_LEGACY_PASSWORD,
    DEFAULT_LEGACY_USERNAME,
    DEFAULT_MQTT_PASSWORD,
    DEFAULT_MQTT_PORT,
    DEFAULT_MQTT_PSK_IDENTITY,
    DEFAULT_MQTT_USERNAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_ENABLE_STATION_POLLING,
    DEFAULT_STATION_RETENTION,
    DEFAULT_STATION_STALE_AFTER,
    DOMAIN,
    MIN_SCAN_INTERVAL,
    MIN_STATION_STALE_AFTER,
    CONF_STATION_RETENTION,
)


def _base_url_to_host(value: str | None) -> str:
    """Return the host portion of a stored base URL for display in the form."""
    if not value:
        return _base_url_to_host(DEFAULT_BASE_URL)
    text = str(value).strip()
    if "://" in text:
        parsed = urlsplit(text)
        return parsed.hostname or parsed.netloc.split(":", 1)[0] or text
    if ":" in text and text.rsplit(":", 1)[1].isdigit():
        return text.rsplit(":", 1)[0]
    return text.rstrip("/")


def _entry_title(base_url: str) -> str:
    """Return a readable integration title for a normalized base URL."""
    return f"RLTech FTTR {_base_url_to_host(base_url)}"


def _host_to_base_url(value: str) -> str:
    """Normalize a host/IP form value to the fixed RLTech Web UI base URL."""
    text = str(value).strip().rstrip("/")
    if "://" in text:
        parsed = urlsplit(text)
        host = parsed.hostname or parsed.netloc.split(":", 1)[0]
    elif ":" in text and text.rsplit(":", 1)[1].isdigit():
        host = text.rsplit(":", 1)[0]
    else:
        host = text
    return f"http://{host}:8080"


def _normalize_mqtt_psk(value: object) -> str:
    """Return a hex PSK, accepting either pasted hex or plain text."""
    text = str(value or "").strip()
    if not text:
        return ""
    compact = (
        text.replace(":", "")
        .replace("-", "")
        .replace(" ", "")
        .replace("\n", "")
        .replace("\r", "")
        .replace("\t", "")
    )
    if compact and len(compact) % 2 == 0:
        try:
            bytes.fromhex(compact)
        except ValueError:
            pass
        else:
            return compact.lower()
    return text.encode().hex()


def _apply_derived_fields(user_input: dict[str, Any]) -> None:
    """Store fixed-port derived fields that are intentionally hidden from UI."""
    user_input[CONF_MQTT_HOST] = _base_url_to_host(user_input[CONF_BASE_URL])
    user_input[CONF_MQTT_PORT] = DEFAULT_MQTT_PORT
    retention = max(
        int(user_input.get(CONF_STATION_RETENTION, DEFAULT_STATION_RETENTION)),
        MIN_STATION_STALE_AFTER,
    )
    stale_after = max(
        int(user_input.get(CONF_STATION_STALE_AFTER, DEFAULT_STATION_STALE_AFTER)),
        MIN_STATION_STALE_AFTER,
    )
    user_input[CONF_STATION_RETENTION] = retention
    user_input[CONF_STATION_STALE_AFTER] = min(stale_after, retention)
    if user_input.get(CONF_MQTT_PSK):
        user_input[CONF_MQTT_PSK] = _normalize_mqtt_psk(user_input[CONF_MQTT_PSK])


def _schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    backup = defaults.get(CONF_CONFIGURATION_BACKUPS, {})
    password_selector = selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
    )
    ap_area_key = vol.Optional(CONF_AP_AREA_ID)
    if defaults.get(CONF_AP_AREA_ID):
        ap_area_key = vol.Optional(
            CONF_AP_AREA_ID,
            default=defaults[CONF_AP_AREA_ID],
        )
    schema: dict[Any, Any] = {
        vol.Required(
            CONF_BASE_URL,
            default=_base_url_to_host(defaults.get(CONF_BASE_URL, DEFAULT_BASE_URL)),
        ): str,
        vol.Optional(
            CONF_ENABLE_HARDWARE_STATUS,
            default=defaults.get(
                CONF_ENABLE_HARDWARE_STATUS,
                defaults.get("enable_olt_status", DEFAULT_ENABLE_HARDWARE_STATUS),
            ),
        ): bool,
        vol.Optional(
            CONF_LEGACY_USERNAME,
            default=defaults.get(CONF_LEGACY_USERNAME, DEFAULT_LEGACY_USERNAME),
        ): str,
        vol.Optional(CONF_LEGACY_PASSWORD): password_selector,
        vol.Optional(
            CONF_LEGACY_HOSTS,
            default=defaults.get(CONF_LEGACY_HOSTS, ""),
        ): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
        vol.Required(
            CONF_USERNAME, default=defaults.get(CONF_USERNAME, DEFAULT_USERNAME)
        ): str,
    }
    if CONF_PASSWORD in defaults:
        schema[vol.Optional(CONF_PASSWORD)] = password_selector
    else:
        schema[vol.Required(CONF_PASSWORD)] = password_selector
    schema.update(
        {
            vol.Optional(
                CONF_ENABLE_AP_POLLING,
                default=defaults.get(
                    CONF_ENABLE_AP_POLLING, DEFAULT_ENABLE_AP_POLLING
                ),
            ): bool,
            vol.Optional(
                CONF_ENABLE_STATION_POLLING,
                default=defaults.get(
                    CONF_ENABLE_STATION_POLLING, DEFAULT_ENABLE_STATION_POLLING
                ),
            ): bool,
            vol.Optional(
                CONF_SCAN_INTERVAL,
                default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL)),
            vol.Optional(
                CONF_STATION_RETENTION,
                default=defaults.get(CONF_STATION_RETENTION, DEFAULT_STATION_RETENTION),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_STATION_STALE_AFTER)),
            vol.Optional(
                CONF_STATION_STALE_AFTER,
                default=defaults.get(
                    CONF_STATION_STALE_AFTER, DEFAULT_STATION_STALE_AFTER
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_STATION_STALE_AFTER)),
            vol.Optional(
                CONF_ENABLE_MQTT,
                default=defaults.get(CONF_ENABLE_MQTT, DEFAULT_ENABLE_MQTT),
            ): bool,
            vol.Optional(
                CONF_MQTT_USERNAME,
                default=defaults.get(CONF_MQTT_USERNAME, DEFAULT_MQTT_USERNAME),
            ): str,
            vol.Optional(CONF_MQTT_PASSWORD): password_selector,
            vol.Optional(
                CONF_MQTT_PSK_IDENTITY,
                default=defaults.get(CONF_MQTT_PSK_IDENTITY, DEFAULT_MQTT_PSK_IDENTITY),
            ): str,
            vol.Optional(CONF_MQTT_PSK): password_selector,
            vol.Optional(
                CONF_AP_USERNAME,
                default=defaults.get(CONF_AP_USERNAME, DEFAULT_AP_USERNAME),
            ): str,
            vol.Optional(CONF_AP_PASSWORD): password_selector,
            ap_area_key: selector.AreaSelector(),
            vol.Optional(CONF_CONFIGURATION_BACKUPS): section(
                vol.Schema({
                    vol.Required(
                        CONF_NIGHTLY_BACKUP, default=backup.get(CONF_NIGHTLY_BACKUP, False),
                    ): bool,
                    vol.Required(
                        CONF_BACKUP_TIME, default=backup.get(CONF_BACKUP_TIME, DEFAULT_BACKUP_TIME),
                    ): selector.TimeSelector(),
                    vol.Required(
                        CONF_BACKUP_RETENTION,
                        default=backup.get(CONF_BACKUP_RETENTION, DEFAULT_BACKUP_RETENTION),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1)),
                }),
                {"collapsed": True},
            ),
        }
    )
    return vol.Schema(schema)


async def _validate_input(hass, user_input: dict[str, Any], entry_id: str | None = None) -> None:
    """Validate credentials by doing one short login/logout."""
    session = async_get_clientsession(hass)
    base_url = user_input[CONF_BASE_URL]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    client = coordinator.client if coordinator is not None else None
    if client is None or client.base_url != base_url:
        client = RltechClient(base_url, user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
    await client.validate_credentials(session, user_input[CONF_USERNAME], user_input[CONF_PASSWORD])


class RltechConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle RLTech FTTR config flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input[CONF_BASE_URL] = _host_to_base_url(user_input[CONF_BASE_URL])
            _apply_derived_fields(user_input)
            if not user_input.get(CONF_LEGACY_PASSWORD):
                user_input[CONF_LEGACY_PASSWORD] = DEFAULT_LEGACY_PASSWORD
            if not user_input.get(CONF_AP_PASSWORD):
                user_input[CONF_AP_PASSWORD] = DEFAULT_AP_PASSWORD
            if not user_input.get(CONF_AP_USERNAME):
                user_input[CONF_AP_USERNAME] = DEFAULT_AP_USERNAME
            if not user_input.get(CONF_MQTT_PASSWORD):
                user_input[CONF_MQTT_PASSWORD] = DEFAULT_MQTT_PASSWORD
            if not user_input.get(CONF_MQTT_USERNAME):
                user_input[CONF_MQTT_USERNAME] = DEFAULT_MQTT_USERNAME
            if not user_input.get(CONF_MQTT_PSK_IDENTITY):
                user_input[CONF_MQTT_PSK_IDENTITY] = DEFAULT_MQTT_PSK_IDENTITY
            unique_id = user_input[CONF_BASE_URL].rstrip("/")
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()
            try:
                await _validate_input(self.hass, user_input)
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except AccountBusyError:
                errors["base"] = "account_busy"
            except Exception:
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(
                    title=_entry_title(unique_id),
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=_schema(user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        assert entry is not None
        errors: dict[str, str] = {}
        defaults = {**entry.data}

        if user_input is not None:
            user_input[CONF_BASE_URL] = _host_to_base_url(user_input[CONF_BASE_URL])
            _apply_derived_fields(user_input)
            if not user_input.get(CONF_PASSWORD):
                user_input = {
                    key: value
                    for key, value in user_input.items()
                    if key != CONF_PASSWORD
                }
            if not user_input.get(CONF_LEGACY_PASSWORD):
                user_input = {
                    key: value
                    for key, value in user_input.items()
                    if key != CONF_LEGACY_PASSWORD
                }
            if not user_input.get(CONF_AP_PASSWORD):
                user_input = {
                    key: value
                    for key, value in user_input.items()
                    if key != CONF_AP_PASSWORD
                }
            if not user_input.get(CONF_AP_USERNAME):
                user_input[CONF_AP_USERNAME] = DEFAULT_AP_USERNAME
            if not user_input.get(CONF_MQTT_PASSWORD):
                user_input = {
                    key: value
                    for key, value in user_input.items()
                    if key != CONF_MQTT_PASSWORD
                }
            if not user_input.get(CONF_MQTT_PSK):
                user_input = {
                    key: value
                    for key, value in user_input.items()
                    if key != CONF_MQTT_PSK
                }
            if not user_input.get(CONF_MQTT_USERNAME):
                user_input[CONF_MQTT_USERNAME] = DEFAULT_MQTT_USERNAME
            if not user_input.get(CONF_MQTT_PSK_IDENTITY):
                user_input[CONF_MQTT_PSK_IDENTITY] = DEFAULT_MQTT_PSK_IDENTITY
            data = {**entry.data, **user_input}
            unique_id = data[CONF_BASE_URL].rstrip("/")
            if unique_id != entry.unique_id:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
            try:
                changed = {key for key, value in data.items() if value != entry.data.get(key)}
                if changed != {CONF_CONFIGURATION_BACKUPS}:
                    await _validate_input(self.hass, data, entry.entry_id)
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except AccountBusyError:
                errors["base"] = "account_busy"
            except Exception:
                errors["base"] = "cannot_connect"
            else:
                self.hass.config_entries.async_update_entry(
                    entry,
                    unique_id=unique_id,
                    title=_entry_title(unique_id),
                    data=data,
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_schema(defaults),
            errors=errors,
        )
