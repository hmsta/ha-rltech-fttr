"""Tests for RLTech FTTR API parsing and transaction behavior."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from importlib import util
import json
from pathlib import Path
import sqlite3
import sys
from types import ModuleType, SimpleNamespace

import pytest

PKG_ROOT = Path(__file__).parents[1] / "custom_components" / "rltech_fttr"


def load_module(name: str):
    spec = util.spec_from_file_location(
        f"custom_components.rltech_fttr.{name}", PKG_ROOT / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


models = load_module("models")
ap_ip_ownership = load_module("ap_ip_ownership")
ap_device_registry = load_module("ap_device_registry")
device_registry_compat = load_module("device_registry_compat")
olt_device_registry = load_module("olt_device_registry")
api = load_module("api")
backup_archive = load_module("backup_archive")
identifiers = load_module("identifiers")
ap_inventory = load_module("ap_inventory")
dhcp_enrichment = load_module("dhcp_enrichment")
hostname_enrichment = load_module("hostname_enrichment")
oui_enrichment = load_module("oui_enrichment")
station_inventory = load_module("station_inventory")
station_freshness = load_module("station_freshness")
mqtt = load_module("mqtt")
ethernet_sightings = load_module("ethernet_sightings")


def payload(rows, total=None, code=0):
    return {
        "respCode": code,
        "total": len(rows) if total is None else total,
        "data": {"list": rows},
    }


def test_station_trackers_are_not_a_default_platform() -> None:
    const_text = (PKG_ROOT / "const.py").read_text(encoding="utf-8")
    assert "Platform.DEVICE_TRACKER" not in const_text


@pytest.fixture(params=["legacy", "current"])
def device_info_api(request, monkeypatch):
    """Load the real integration helpers with either HA device registry API shape."""
    current = request.param == "current"
    unset = object()

    @dataclass(kw_only=True, slots=True)
    class CurrentDeviceInfo:
        identifiers: set
        connections: object = unset
        configuration_url: object = unset
        manufacturer: object = unset
        name: object = unset
        model: object = unset
        serial_number: object = unset
        hw_version: object = unset
        sw_version: object = unset
        via_device_id: object = unset

    class LegacyRegistry:
        def async_get_device(self, *, identifiers=None, connections=None):
            if identifiers:
                return devices.get((entry_id, next(iter(identifiers))))
            return next(iter(owners), None)

    class CurrentRegistry:
        def async_get_device_by_identifier(self, identifier, config_entry_id):
            assert config_entry_id == entry_id
            return devices.get((config_entry_id, identifier))

        def async_get_devices(self, *, connections):
            assert len(connections) == 1
            return owners

    class CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator
            self.writes = []

        async def async_added_to_hass(self):
            self.coordinator.async_add_listener(self._handle_coordinator_update)

        def _handle_coordinator_update(self):
            self.writes.append((self.available, self.native_value))

        @classmethod
        def __class_getitem__(cls, _item):
            return cls

    devices, owners = {}, []
    entry_id = "entry"
    registry = CurrentRegistry() if current else LegacyRegistry()

    modules = {
        "homeassistant": {},
        "homeassistant.core": {"HomeAssistant": object},
        "homeassistant.config_entries": {"ConfigEntry": object},
        "homeassistant.helpers": {},
        "homeassistant.helpers.device_registry": {
            "DeviceInfo": CurrentDeviceInfo if current else dict,
            "async_get": lambda _hass: registry,
            "CONNECTION_NETWORK_MAC": "mac",
        },
        "homeassistant.helpers.update_coordinator": {"CoordinatorEntity": CoordinatorEntity},
        "custom_components.rltech_fttr.const": {"CONF_BASE_URL": "base_url", "DOMAIN": "rltech_fttr"},
        "custom_components.rltech_fttr.coordinator": {"RltechCoordinator": object},
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setitem(sys.modules, "custom_components.rltech_fttr.entity", ModuleType("entity"))
    entity = load_module("entity")

    def values(info):
        if not current:
            return info
        return {
            field: value for field in info.__slots__
            if (value := getattr(info, field)) is not unset
        }

    return SimpleNamespace(
        entity=entity, current=current, values=values, devices=devices, owners=owners,
        entry=SimpleNamespace(entry_id=entry_id, data={"base_url": "http://172.20.11.1:8080"}),
    )


@pytest.fixture
def detail_sensors(device_info_api, monkeypatch):
    """Exercise the integration's sensor properties with a controlled HA clock."""
    ha = device_info_api
    ha.now = datetime(2026, 12, 30, 9, tzinfo=UTC)
    ha.timers = {}
    ha.unload = []
    ha.entry.async_on_unload = ha.unload.append
    listeners = []

    def add_listener(listener):
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    def call_later(_hass, delay, callback):
        ha.timers[callback] = ha.now + timedelta(seconds=delay)
        return lambda: ha.timers.pop(callback)

    @dataclass(frozen=True, kw_only=True)
    class Description:
        key: str
        translation_key: str
        icon: str
        native_unit_of_measurement: str | None = None
        device_class: str | None = None
        state_class: str | None = None
        entity_category: str | None = None

    classes = ("DURATION", "TIMESTAMP", "SIGNAL_STRENGTH", "TEMPERATURE", "VOLTAGE", "CURRENT")
    modules = {
        "homeassistant.components.sensor": {
            "SensorDeviceClass": SimpleNamespace(**{key: key for key in classes}),
            "SensorEntity": object,
            "SensorEntityDescription": Description,
            "SensorStateClass": SimpleNamespace(MEASUREMENT="measurement"),
        },
        "homeassistant.const": {
            "EntityCategory": SimpleNamespace(DIAGNOSTIC="diagnostic"),
            "UnitOfTime": SimpleNamespace(MILLISECONDS="ms"),
            "Platform": SimpleNamespace(SENSOR="sensor", BUTTON="button"),
        },
        "homeassistant.helpers.dispatcher": {"async_dispatcher_connect": None},
        "homeassistant.helpers.entity_platform": {"AddEntitiesCallback": object},
        "homeassistant.helpers.event": {"async_call_later": call_later},
        "homeassistant.util": {"dt": SimpleNamespace(utcnow=lambda: ha.now)},
        "custom_components.rltech_fttr.sensor": {},
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(sys.modules["homeassistant.core"], "callback", lambda fn: fn, raising=False)
    load_module("const")
    ha.sensor = load_module("sensor")
    monkeypatch.setattr(ha.sensor, "monotonic", lambda: ha.now.timestamp())
    ha.coordinator = SimpleNamespace(
        data=models.RltechData(),
        child_identities=identifiers.ChildDeviceIdentities("entry", []),
        async_add_listener=add_listener,
        async_update_listeners=lambda: [fn() for fn in list(listeners)],
    )

    def sensors(serial):
        return {
            desc.key: ha.sensor.RltechApDetailSensor(ha.entry, ha.coordinator, serial, desc)
            for desc in ha.sensor.AP_DETAIL_SENSORS
        }

    ha.sensors = sensors
    return ha


def test_detail_sensor_reports_only_meaningful_changes(detail_sensors):
    ha = detail_sensors
    serial, mac = "RLGM3BB8DCD0", "44:95:3B:B8:DC:D0"
    ap = models.RltechAp(mac=mac, sn=serial, online=True)
    onu = models.RltechApDetail(
        sn=serial, source_host="olt", onu_status="online", last_down_cause="none",
        optical_rx_power=-17.5, optical_tx_power=-1.8, reg_off_time=ha.now,
    )
    health = mqtt.MqttApHealthUpdate(
        mac=mac, uptime=600, cpu_usage=20, cpu_temperature=65,
        flash_usage=86, memory_usage=30,
    )
    sensors = ha.sensors(serial)
    assert len(sensors) == 11
    for key, sensor in sensors.items():
        asyncio.run(sensor.async_added_to_hass())
        assert sensor.entity_id == f"sensor.rltech_ap_rlgm3bb8dcd0_{key}"
        assert sensor._attr_unique_id == f"entry_ap_{serial}_{key}"
        assert not getattr(sensor, "_attr_force_update", False)

    def report(reading, heartbeat):
        previous = ha.coordinator.data
        readings = api._merge_legacy_onu_readings(
            {mac: ap}, {serial: [reading]}, previous, now=ha.now, successful_hosts={"olt"},
        )
        data = replace(previous, aps={mac: ap}, onu_by_serial=readings)
        ha.coordinator.data = mqtt.merge_ap_health_update(data, heartbeat, now=ha.now)
        ha.coordinator.async_update_listeners()
        return {
            key: (sensor.native_value, sensor.extra_state_attributes)
            for key, sensor in sensors.items()
        }

    first = report(onu, health)
    assert first["last_down_cause"] == ("none", {"data_fresh": True})
    assert all(attrs == {} for key, (_, attrs) in first.items() if key != "last_down_cause")
    ha.now += timedelta(minutes=1)
    assert report(onu, replace(health, uptime=660)) == first
    assert ha.coordinator.data.ap_details[mac].last_update == ha.now
    assert ap_inventory.ap_rows(ha.coordinator.data)[0]["detail_last_update"] == ha.now.isoformat()

    ha.now += timedelta(minutes=1)
    changed = report(
        replace(onu, last_down_cause="dying_gasp", reg_off_time=ha.now, optical_rx_power=-18),
        replace(health, uptime=10, cpu_usage=80),
    )
    assert {key for key in first if first[key] != changed[key]} == {
        "last_down_cause", "reg_off_time", "optical_rx_power", "last_boot", "cpu_usage",
    }
    assert changed["reg_off_time"][0] == ha.now
    assert changed["last_boot"][0] == ha.now - timedelta(seconds=10)


def test_ap_cpu_sampling_and_immediate_high_load(detail_sensors):
    ha = detail_sensors
    ap = models.RltechAp(mac="44:95:3B:B8:DC:D0", sn="RLGM3BB8DCD0", online=True)
    ha.coordinator.data = models.RltechData(aps={ap.mac: ap})
    cpu = ha.sensors(ap.sn)["cpu_usage"]

    def report(seconds, value):
        ha.now += timedelta(seconds=seconds)
        ha.coordinator.data = mqtt.merge_ap_health_update(
            ha.coordinator.data, mqtt.MqttApHealthUpdate(mac=ap.mac, cpu_usage=value),
            now=ha.now,
        )
        ha.coordinator.async_update_listeners()
        assert ap_inventory.ap_rows(ha.coordinator.data)[0]["cpu_usage"] == value
        return cpu.native_value

    report(0, 20)
    asyncio.run(cpu.async_added_to_hass())
    assert cpu.native_value == 20
    assert report(299, 74) == 20
    assert report(1, 24) == 20  # No delayed replay of the 74% spike.
    assert report(1, 25) == 20
    assert report(299, 25) == 25  # Five points from the last published reading.
    assert report(300, 20) == 20
    assert report(300, 79) == 79
    assert report(1, 80) == 80
    assert report(1, 81) == 81
    assert report(1, 81) == 81
    assert report(1, 79) == 79
    assert report(299, 12) == 79
    assert report(1, 12) == 12
    assert [v for _, v in cpu.writes] == [25, 20, 79, 80, 81, 79, 12]


def test_ap_health_deltas_and_offline_recovery(detail_sensors):
    ha = detail_sensors
    ap = models.RltechAp(mac="44:95:3B:B8:DC:D0", sn="RLGM3BB8DCD0", online=True)
    sensors = ha.sensors(ap.sn)
    keys = ("cpu_usage", "cpu_temperature", "memory_usage", "flash_usage")
    for key in keys:
        asyncio.run(sensors[key].async_added_to_hass())

    def report(cpu, temp, memory, flash, online=True):
        ha.now += timedelta(seconds=10)
        detail = models.RltechApDetail(
            mac=ap.mac, cpu_usage=cpu, cpu_temperature=temp,
            memory_usage=memory, flash_usage=flash,
        )
        ha.coordinator.data = models.RltechData(
            aps={ap.mac: replace(ap, online=online)}, ap_details={ap.mac: detail},
        )
        ha.coordinator.async_update_listeners()
        return tuple(sensors[key].native_value for key in keys)

    assert report(20, 65, 30, 85) == (20, 65, 30, 85)
    assert report(40, 66, 29, 86) == (20, 65, 30, 86)
    row = ap_inventory.ap_rows(ha.coordinator.data)[0]
    assert tuple(row[key] for key in keys) == (40, 66, 29, 86)
    assert report(40, 67, 28, 86) == (20, 67, 28, 86)
    assert report(40, 65, 30, 86) == (20, 65, 30, 86)
    assert report(40, 65, 30, 86, online=False) == (None,) * 4
    assert report(21, 66, 31, 86) == (21, 66, 31, 86)
    assert report(None, None, None, 86) == (None, None, None, 86)
    ha.coordinator.data = None
    ha.coordinator.async_update_listeners()
    assert report(None, None, None, 86) == (None, None, None, 86)
    assert report(0, 65, 30, 86) == (0, 65, 30, 86)
    assert sensors["cpu_usage"].writes == [
        (True, 20), (True, None), (True, 21), (True, None),
        (False, None), (True, None), (True, 0),
    ]


@pytest.fixture
def optical_sensors(detail_sensors):
    """Feed a port-80 ONU reading through the actual sensor listeners each minute."""
    ha = detail_sensors
    serial = "RLGM3BB8DCD0"
    sensors = ha.sensors(serial)
    rx, tx = sensors["optical_rx_power"], sensors["optical_tx_power"]
    for sensor in (rx, tx):
        asyncio.run(sensor.async_added_to_hass())

    def report(rx_power, tx_power=None):
        ha.now += timedelta(minutes=1)
        detail = models.RltechApDetail(
            sn=serial, source_host="olt", last_update=ha.now,
            onu_status="offline" if rx_power is None else "online",
            optical_rx_power=rx_power, optical_tx_power=tx_power,
        )
        ha.coordinator.data = models.RltechData(onu_by_serial={serial: detail})
        ha.coordinator.async_update_listeners()
        return rx.native_value, tx.native_value

    return SimpleNamespace(rx=rx, tx=tx, report=report, coordinator=ha.coordinator)


def test_optical_deltas_preserve_live_table_and_recovery(optical_sensors):
    optical = optical_sensors
    assert optical.report(-17, -1.78) == (-17, -1.78)
    assert optical.report(-17.49, -2.27) == (-17, -1.78)
    row = ap_inventory.ap_rows(optical.coordinator.data)[0]
    assert (row["optical_rx_power"], row["optical_tx_power"]) == (-17.49, -2.27)
    assert optical.report(-17.5, -2.28) == (-17.5, -2.28)
    assert optical.report(-17, -1.78) == (-17, -1.78)
    assert optical.report(None, None) == (None, None)
    assert optical.report(-17.01, -1.79) == (-17.01, -1.79)
    assert len(optical.rx.writes) == len(optical.tx.writes) == 5


def test_optical_rx_exception_includes_boundary_and_exit(optical_sensors):
    optical = optical_sensors
    for rx in (-23.49, -23.50, -23.51, -23.50, -23.49):
        assert optical.report(rx, -1.8) == (rx, -1.8)
    assert optical.report(-23.48, -1.79) == (-23.49, -1.8)
    assert optical.report(-23.48, -1.79) == (-23.49, -1.8)
    assert len(optical.rx.writes) == 5
    assert len(optical.tx.writes) == 1


@pytest.mark.parametrize(
    ("readings", "expected_minutes"),
    [
        ([-23.99, -24.01, -24.02, -24.03, -24.04, -24.05, -24.06], [6]),
        ([-23.49, -24.01, -24.02, -24.00, -24.00, -24.00, -24.00], []),
        ([-23.99, -24.01, None, -24.01, -24.01, -24.01, -24.01], []),
        ([-24.00, -24.01, -24.00] + [-24.01] * 6, [8]),
    ],
    ids=["sustained", "recovered", "unknown", "second-crossing"],
)
def test_low_rx_alert_requires_five_continuous_minutes(
    optical_sensors, readings, expected_minutes,
):
    """Replay the alert's numeric crossing and cancellation rules on HA values."""
    previous = deadline = None
    alerts = []
    for minute, reading in enumerate(readings):
        current, _ = optical_sensors.report(reading)
        if current is None or current >= -24:
            deadline = None
        elif previous is not None and previous >= -24:
            deadline = minute + 5
        if minute == deadline:
            alerts.append(minute)
            deadline = None
        previous = current
    assert alerts == expected_minutes


def test_onu_freshness_expires_during_poll_failure_and_recovers(detail_sensors):
    ha = detail_sensors
    coordinator = ha.coordinator
    first, second = "RLGM3BB8DCD0", "RLGM3BB8DCE0"
    reason = ha.sensors(first)["last_down_cause"]
    other = ha.sensors(second)["last_down_cause"]
    assert reason.extra_state_attributes == {"data_fresh": False}
    offline = models.RltechApDetail(onu_status="offline", last_down_cause="pon_los")
    coordinator.data = models.RltechData(onu_by_serial={first: offline})
    ha.sensor._track_onu_freshness(None, ha.entry, coordinator)
    assert not ha.timers
    assert reason.extra_state_attributes == {"data_fresh": False}
    updates = []
    coordinator.async_add_listener(lambda: updates.append((
        reason.extra_state_attributes["data_fresh"], other.extra_state_attributes["data_fresh"],
    )))

    def expire():
        [(callback, at)] = ha.timers.items()
        del ha.timers[callback]
        ha.now = at
        callback(at)

    first_time = ha.now - timedelta(seconds=60)
    ap = models.RltechAp(mac="44:95:3B:B8:DC:D0", sn=first, online=True)
    coordinator.data = models.RltechData(
        aps={ap.mac: ap},
        onu_by_serial={
            first: replace(offline, source_host="olt", last_update=first_time),
            second: replace(offline, source_host="slave", last_update=ha.now),
        },
    )
    coordinator.async_update_listeners()
    assert updates[-1] == (True, True)
    assert len(ha.timers) == 1
    # A fresh heartbeat cannot renew or postpone an older optical reading.
    ha.now += timedelta(seconds=120)
    coordinator.data = mqtt.merge_ap_health_update(
        coordinator.data, mqtt.MqttApHealthUpdate(mac=ap.mac, cpu_usage=12), now=ha.now,
    )
    coordinator.async_update_listeners()
    assert reason.extra_state_attributes == {"data_fresh": True}
    expire()
    assert timedelta(seconds=180) < ha.now - first_time < timedelta(seconds=181)
    assert updates[-1] == (False, True)
    assert reason.native_value == "pon_los"
    expire()
    assert updates[-1] == (False, False)
    assert not ha.timers

    for _ in range(2):
        ha.now += timedelta(minutes=1)
        coordinator.data = models.RltechData(onu_by_serial={
            first: replace(offline, source_host="olt", last_update=ha.now),
        })
        coordinator.async_update_listeners()
        assert updates[-1] == (True, False)
        assert len(ha.timers) == 1
        assert next(iter(ha.timers.values())) > ha.now + timedelta(seconds=180)
    for unload in ha.unload:
        unload()
    assert not ha.timers
    coordinator.async_update_listeners()
    assert not ha.timers


def test_device_info_preserves_olt_ap_and_onu_identifiers_and_parent(device_info_api) -> None:
    ha = device_info_api
    domain, host, serial = "rltech_fttr", "172.20.11.2", "RLGM3BB8DDA0"
    primary = (domain, "entry")
    secondary = (domain, f"entry_legacy_olt_{host}")
    child = (domain, f"entry_ap_{serial}")
    ha.devices[("entry", primary)] = SimpleNamespace(id="primary-id")
    ha.devices[("entry", secondary)] = SimpleNamespace(id="secondary-id")
    ap = models.RltechAp(
        mac="44:95:3B:B8:DD:A0", sn=serial, alias="House73", ip="172.20.11.22",
        model="RH802GW-AX3", version="V0.0.54",
    )

    def parent(identifier, device_id):
        return {"via_device_id": device_id} if ha.current else {"via_device": identifier}

    assert ha.values(ha.entity.controller_device_info(ha.entry))["identifiers"] == {primary}
    olt = ha.values(ha.entity.legacy_olt_device_info(None, ha.entry, host))
    assert olt == {
        "identifiers": {secondary}, "manufacturer": "RLTech", "name": f"RLTech OLT {host}",
        "configuration_url": f"http://{host}", **parent(primary, "primary-id"),
    }
    new_ap = ha.values(ha.entity.child_device_info(None, ha.entry, serial, ap))
    assert new_ap["identifiers"] == {child}
    assert new_ap["connections"] == {("mac", ap.mac)}
    assert parent(primary, "primary-id").items() <= new_ap.items()
    onu = ha.values(ha.entity.child_device_info(None, ha.entry, serial, None, source_host=host))
    assert onu == {
        "identifiers": {child}, "manufacturer": "RLTech", "name": f"RLTech ONU {serial}",
        "serial_number": serial, **parent(secondary, "secondary-id"),
    }
    existing = SimpleNamespace(id="known-device", via_device_id="secondary-id")
    ha.devices[("entry", child)] = existing
    ha.owners.append(existing)
    info = ha.values(ha.entity.child_device_info(None, ha.entry, serial, ap, source_host=host))
    assert info == {
        "identifiers": onu["identifiers"], "connections": {("mac", ap.mac)},
        "manufacturer": "RLTech", "name": "RLTech AP House73", "model": ap.model,
        "sw_version": ap.version, "serial_number": serial, "configuration_url": f"http://{ap.ip}",
        **parent(secondary, "secondary-id"),
    }

    ha.owners[:] = [SimpleNamespace(id="another-device")]
    info = ha.values(ha.entity.child_device_info(None, ha.entry, serial, ap))
    assert "connections" not in info
    assert not {"via_device", "via_device_id"} & info.keys()
    assert ha.values(ha.entity.child_device_info(None, ha.entry, serial, None)) == {
        "identifiers": {child},
    }


def test_device_info_handles_parent_registration_order(device_info_api) -> None:
    ha = device_info_api
    host, serial = "172.20.11.2", "RLGM3BB8DDA0"
    info = ha.values(ha.entity.child_device_info(None, ha.entry, serial, None, source_host=host))
    if ha.current:
        assert "via_device_id" not in info
        ha.devices[("entry", ("rltech_fttr", f"entry_legacy_olt_{host}"))] = SimpleNamespace(
            id="secondary-id",
        )
        info = ha.values(ha.entity.child_device_info(None, ha.entry, serial, None, source_host=host))
        assert info["via_device_id"] == "secondary-id"
    else:
        assert info["via_device"] == ("rltech_fttr", f"entry_legacy_olt_{host}")


def test_config_backup_holds_the_poll_lock_and_downloads_advertised_files() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt:8080", "user", "password")
        session = FakeSession([
            FakeResponse(200, json.dumps({"Privilege": "1", "Active": "1", "ecntToken": "tok"})),
            BackupResponse(
                b"function backup_settings() { var cfg = '/romfile_encrypt.cfg'; }"
                b"function backup_acap_db() { var db = '/acap.db'; }",
            ),
            BackupResponse(b"encrypted payload"),
            BackupResponse(b"sqlite payload"),
            FakeResponse(200, ""),
        ])
        async with client._lock:
            task = asyncio.create_task(client.fetch_config_backup(session))
            await asyncio.sleep(0)
            assert session.calls == []
        assert await task == {
            "romfile_encrypt.cfg": b"encrypted payload", "acap.db": b"sqlite payload",
        }
        assert [(method, url.removeprefix(client.base_url)) for method, url, _ in session.calls] == [
            ("POST", "/cgi-bin/check_auth.json"),
            ("GET", "/cgi-bin/upgrade.asp"),
            ("GET", "/romfile_encrypt.cfg"),
            ("GET", "/acap.db"),
            ("GET", "/cgi-bin/logout.cgi"),
        ]
        assert session.calls[3][2]["allow_redirects"] is False
        assert client.token is None

    asyncio.run(run())


def test_config_backup_busy_session_and_failed_download_cleanup() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt:8080", "user", "password")
        busy = FakeSession([FakeResponse(200, '{"Logged":"1"}')])
        try:
            await client.fetch_config_backup(busy)
        except api.AccountBusyError:
            pass
        else:
            raise AssertionError("The backup attempted to use a busy UI")
        assert len(busy.calls) == 1  # Leave the operator's session alone.

        failed = FakeSession([
            FakeResponse(200, json.dumps({"Privilege": "1", "Active": "1", "ecntToken": "tok"})),
            BackupResponse(b"function backup_settings() { var cfg = '/romfile.cfg'; }"),
            BackupResponse(b"<html>Login</html>", headers={"Content-Type": "text/html"}),
            FakeResponse(200, ""),
        ])
        try:
            await client.fetch_config_backup(failed)
        except api.UnexpectedResponse:
            pass
        else:
            raise AssertionError("The backup accepted a login page")
        assert failed.calls[-1][1].endswith("/logout.cgi")
        assert client.token is None

    asyncio.run(run())


def test_8080_reconfigure_validation_waits_for_the_active_client() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt:8080", "original-user", "original-pass")
        session = FakeSession([
            FakeResponse(200, '{"Privilege":"1","Active":"1","ecntToken":"tok"}'),
            FakeResponse(200, ""),
        ])
        async with client._lock:
            task = asyncio.create_task(client.validate_credentials(session, "new-user", "new-pass"))
            await asyncio.sleep(0)
            assert session.calls == []
        await task
        assert ("username", "new-user") in session.calls[0][2]["data"]
        assert client.username == "original-user"
        assert client.token is None

    asyncio.run(run())


def test_backup_archive_publishes_and_rotates_only_complete_sets(tmp_path) -> None:
    directory = tmp_path / "olt-backups"
    source = tmp_path / "test.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE ap_list (id INTEGER PRIMARY KEY)")
        db.commit()
    valid = {"romfile.cfg": b"<ROMFILE><Settings/></ROMFILE>", "acap.db": source.read_bytes()}
    first = backup_archive.save_backup(directory, valid, 2)
    assert backup_archive.backup_history(directory) == (first, None)
    original = next(directory.iterdir())
    assert {path.name: path.read_bytes() for path in original.iterdir()} == valid

    try:
        backup_archive.save_backup(directory, {**valid, "acap.db": b"partial"}, 1)
    except api.UnexpectedResponse:
        pass
    else:
        raise AssertionError("The incomplete ACAP file was accepted")
    assert list(directory.iterdir()) == [original]
    assert backup_archive.backup_history(directory) == (first, None)

    unrelated = directory / "notes"
    unrelated.mkdir()
    second = backup_archive.save_backup(directory, valid, 1)
    assert backup_archive.backup_history(directory) == (second, None)
    assert not original.exists()
    assert unrelated.is_dir()


def test_backup_history_keeps_the_nightly_date_after_manually_rotating_the_set(tmp_path) -> None:
    exports = {"romfile.cfg": b"<ROMFILE><Settings/></ROMFILE>"}
    day = date(2026, 12, 7)
    nightly = backup_archive.save_backup(tmp_path, exports, 1, day)
    assert backup_archive.backup_history(tmp_path) == (nightly, day)
    nightly_dir = next(tmp_path.iterdir())

    manual = backup_archive.save_backup(tmp_path, exports, 1, day)
    assert not nightly_dir.exists()
    assert backup_archive.backup_history(tmp_path) == (manual, day)


def test_olt_device_metadata_omits_unknown_fields() -> None:
    status = api.parse_legacy_runinfo(
        "X('RH8002GR','V5.0.1-51675','','','','','','44:95:3B:B9:D3:F0',"
        "'19 Days 18 Hour 44 Min 43 Sec','8','20','RL2024092600019');",
    )
    assert olt_device_registry.olt_device_metadata(status) == {
        "model": "RH8002GR",
        "sw_version": "V5.0.1-51675",
        "serial_number": "RL2024092600019",
    }
    assert olt_device_registry.olt_device_metadata(None) == {}


def test_olt_registry_sync_updates_both_existing_devices_without_clearing_metadata() -> None:
    main_host, second_host = "192.0.2.1", "192.0.2.2"
    domain, entry_id = "rltech_fttr", "entry"
    main = DummyDevice(
        id="main", name_by_user="Main OLT", model=None, hw_version=None,
        sw_version=None, serial_number=None,
    )
    second = DummyDevice(
        id="second", name_by_user="Second OLT", model=None, hw_version=None,
        sw_version=None, serial_number=None,
    )

    class Registry:
        devices = {
            (domain, entry_id): main,
            (domain, f"{entry_id}_legacy_olt_{second_host}"): second,
        }

        def __init__(self):
            self.updates = []

        def async_get_device(self, *, identifiers):
            return self.devices.get(next(iter(identifiers)))

        def async_update_device(self, device_id, **updates):
            self.updates.append((device_id, updates))
            device = next(device for device in self.devices.values() if device.id == device_id)
            vars(device).update(updates)

    now = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    first = models.RltechData(legacy_sources={
        host: models.RltechLegacyOltSource(
            host=host,
            base_url=f"http://{host}",
            olt_status=models.RltechOltStatus(
                gateway_type="RH8002GR", software_version="V5.0.1", serial_number=serial,
            ),
            last_success=now,
        )
        for host, serial in ((main_host, "RL2024092600019"), (second_host, "RL2024092600020"))
    })
    registry = Registry()

    def sync(data, previous):
        olt_device_registry.sync_olt_device_metadata(
            registry, controller_identifier=(domain, entry_id), controller_host=main_host,
            data=data, previous=previous,
        )

    sync(first, None)
    assert main.model == second.model == "RH8002GR"
    assert main.sw_version == second.sw_version == "V5.0.1"
    assert main.serial_number == "RL2024092600019"
    assert second.serial_number == "RL2024092600020"
    assert len(registry.updates) == 2

    next_poll = replace(first, legacy_sources={
        main_host: first.legacy_sources[main_host],  # Port 80 on the main OLT failed.
        second_host: replace(
            first.legacy_sources[second_host],
            olt_status=models.RltechOltStatus(software_version="V5.0.2"),
            last_success=now + timedelta(minutes=1),
        ),
    })
    sync(next_poll, first)
    assert registry.updates[-1] == ("second", {"sw_version": "V5.0.2"})
    assert len(registry.updates) == 3
    assert second.serial_number == "RL2024092600020"
    assert second.model == "RH8002GR"
    assert second.name_by_user == "Second OLT"
    sync(next_poll, next_poll)
    assert len(registry.updates) == 3


def test_ap_device_registry_updates_mutable_metadata_only() -> None:
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0",
        ip="172.20.11.15",
        version="V0.0.49",
        model="RH802GW-AX3",
        sn="RLGM3BB8DCD0",
        alias="House53_Living",
    )
    device = DummyDevice(
        sw_version="V0.0.41",
        configuration_url="http://172.20.11.99",
        via_device_id="old-controller",
        area_id=None,
        name="User name",
        model="Existing model",
        serial_number="Existing serial",
        manufacturer="Existing manufacturer",
    )

    updates = ap_device_registry.ap_device_registry_updates(
        ap,
        device,
        parent_device_id="controller-1",
        area_id="network",
    )

    assert updates == {
        "sw_version": "V0.0.49",
        "configuration_url": "http://172.20.11.15",
        "via_device_id": "controller-1",
        "area_id": "network",
    }
    assert "name" not in updates
    assert "model" not in updates
    assert "serial_number" not in updates
    assert "manufacturer" not in updates


def test_ap_device_registry_updates_clear_stale_configuration_url() -> None:
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0",
        ip=None,
        version=None,
        sn="RLGM3BB8DCD0",
    )
    device = DummyDevice(
        sw_version="V0.0.49",
        configuration_url="http://172.20.11.15",
        via_device_id="controller-1",
        area_id="network",
    )

    assert ap_device_registry.ap_device_registry_updates(
        ap,
        device,
        parent_device_id="controller-1",
        area_id="network",
    ) == {"configuration_url": None}


def test_ap_ip_online_claim_displaces_offline_owner() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    old_mac = "44:95:3B:B8:DD:10"
    new_mac = "44:95:3B:B8:E3:50"
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    data = models.RltechData(
        aps={
            old_mac: models.RltechAp(
                mac=old_mac,
                sn="RLGM3BB8DD10",
                alias="House71",
                ip="172.20.11.12",
                online=False,
            ),
            new_mac: models.RltechAp(
                mac=new_mac,
                sn="RLGM3BB8E350",
                alias="House89",
                ip="172.20.11.12",
                online=True,
            ),
        }
    )

    tracker.observe_http_inventory(data.aps, now=now)
    reconciled = tracker.apply(data)

    assert reconciled.aps[old_mac].ip is None
    assert reconciled.aps[new_mac].ip == "172.20.11.12"
    assert not tracker.conflicts


def test_ap_ip_two_online_claimants_keep_newest_and_conflict() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    old_mac = "44:95:3B:B8:DD:10"
    new_mac = "44:95:3B:B8:E3:50"
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    baseline = models.RltechData(
        aps={
            old_mac: models.RltechAp(
                mac=old_mac,
                sn="RLGM3BB8DD10",
                ip="172.20.11.12",
                online=True,
            ),
            new_mac: models.RltechAp(
                mac=new_mac,
                sn="RLGM3BB8E350",
                online=False,
            ),
        }
    )
    tracker.observe_http_inventory(baseline.aps, now=now)

    reported = models.RltechData(
        aps={
            old_mac: baseline.aps[old_mac],
            new_mac: models.RltechAp(
                mac=new_mac,
                sn="RLGM3BB8E350",
                ip="172.20.11.12",
                online=True,
            ),
        }
    )
    tracker.observe_mqtt_status(
        reported.aps,
        mac=new_mac,
        online=True,
        reported_ip="172.20.11.12",
        now=now + timedelta(seconds=10),
    )
    reconciled = tracker.apply(reported)

    assert reconciled.aps[old_mac].ip is None
    assert reconciled.aps[new_mac].ip == "172.20.11.12"
    assert tracker.is_conflicted(old_mac)
    assert tracker.is_conflicted(new_mac)
    assert tracker.conflicts["172.20.11.12"].owner_mac == new_mac


def test_ap_ip_repeated_http_conflict_does_not_flip_owner() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    mac_a = "44:95:3B:B8:DD:10"
    mac_b = "44:95:3B:B8:E3:50"
    data = models.RltechData(
        aps={
            mac_a: models.RltechAp(
                mac=mac_a, sn="RLGM3BB8DD10", ip="172.20.11.12", online=True
            ),
            mac_b: models.RltechAp(
                mac=mac_b, sn="RLGM3BB8E350", ip="172.20.11.12", online=True
            ),
        }
    )
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    tracker.observe_http_inventory(data.aps, now=now)
    first_owner = tracker.conflicts["172.20.11.12"].owner_mac

    tracker.observe_http_inventory(data.aps, now=now + timedelta(minutes=1))

    assert tracker.conflicts["172.20.11.12"].owner_mac == first_owner


def test_ap_ip_conflict_resolves_when_claimant_goes_offline() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    mac_a = "44:95:3B:B8:DD:10"
    mac_b = "44:95:3B:B8:E3:50"
    data = models.RltechData(
        aps={
            mac_a: models.RltechAp(
                mac=mac_a, sn="RLGM3BB8DD10", ip="172.20.11.12", online=True
            ),
            mac_b: models.RltechAp(
                mac=mac_b, sn="RLGM3BB8E350", ip="172.20.11.12", online=True
            ),
        }
    )
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    tracker.observe_http_inventory(data.aps, now=now)
    tracker.observe_mqtt_status(
        data.aps,
        mac=mac_a,
        online=False,
        reported_ip=None,
        now=now + timedelta(seconds=10),
    )
    updated = models.RltechData(
        aps={mac_a: replace(data.aps[mac_a], online=False), mac_b: data.aps[mac_b]}
    )
    reconciled = tracker.apply(updated)

    assert reconciled.aps[mac_a].ip is None
    assert reconciled.aps[mac_b].ip == "172.20.11.12"
    assert not tracker.conflicts


def test_ap_ip_stale_offline_http_row_cannot_reclaim_address() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    old_mac = "44:95:3B:B8:DD:10"
    new_mac = "44:95:3B:B8:E3:50"
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    initial = models.RltechData(
        aps={
            old_mac: models.RltechAp(
                mac=old_mac, ip="172.20.11.12", online=True
            ),
            new_mac: models.RltechAp(mac=new_mac, online=False),
        }
    )
    tracker.observe_http_inventory(initial.aps, now=now)
    tracker.observe_mqtt_status(
        initial.aps,
        mac=old_mac,
        online=False,
        reported_ip=None,
        now=now + timedelta(seconds=5),
    )
    tracker.observe_mqtt_status(
        initial.aps,
        mac=new_mac,
        online=True,
        reported_ip="172.20.11.12",
        now=now + timedelta(seconds=10),
    )

    stale_http = models.RltechData(
        aps={
            old_mac: models.RltechAp(
                mac=old_mac, ip="172.20.11.12", online=False
            ),
            new_mac: models.RltechAp(
                mac=new_mac, ip="172.20.11.12", online=True
            ),
        }
    )
    tracker.observe_http_inventory(stale_http.aps, now=now + timedelta(minutes=1))
    reconciled = tracker.apply(stale_http)

    assert reconciled.aps[old_mac].ip is None
    assert reconciled.aps[new_mac].ip == "172.20.11.12"
    assert not tracker.conflicts


def test_ap_ip_fresh_mqtt_fields_outrank_http_snapshot() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    mac = "44:95:3B:B8:E3:50"
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    baseline = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, ip="172.20.11.12", online=True)}
    )
    tracker.observe_http_inventory(baseline.aps, now=now)
    tracker.observe_mqtt_status(
        baseline.aps,
        mac=mac,
        online=True,
        reported_ip="172.20.11.13",
        now=now + timedelta(seconds=5),
    )

    tracker.observe_http_inventory(
        baseline.aps,
        now=now + timedelta(seconds=10),
        protected_fields={mac: {"ip", "online"}},
    )
    reconciled = tracker.apply(baseline)

    assert reconciled.aps[mac].ip == "172.20.11.13"


def test_ap_ip_two_offline_rows_do_not_keep_ambiguous_address() -> None:
    now = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    data = models.RltechData(
        aps={
            "a": models.RltechAp(mac="a", ip="172.20.11.12", online=False),
            "b": models.RltechAp(mac="b", ip="172.20.11.12", online=False),
        }
    )
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    tracker.observe_http_inventory(data.aps, now=now)
    reconciled = tracker.apply(data)

    assert reconciled.aps["a"].ip is None
    assert reconciled.aps["b"].ip is None
    assert not tracker.conflicts


def test_ap_device_registry_updates_preserve_parent_without_known_source() -> None:
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0",
        ip="172.20.11.15",
        version="V0.0.49",
        sn="RLGM3BB8DCD0",
    )
    device = DummyDevice(
        sw_version="V0.0.49",
        configuration_url="http://172.20.11.15",
        via_device_id="slave-olt",
        area_id="network",
    )

    assert ap_device_registry.ap_device_registry_updates(
        ap,
        device,
        parent_device_id=None,
        area_id="network",
    ) == {}


def test_ap_parent_identifier_uses_canonical_primary_and_slave_devices() -> None:
    entry_id = "entry"

    assert (
        ap_device_registry.ap_parent_identifier(entry_id, "172.20.11.1", None)
        == entry_id
    )
    assert (
        ap_device_registry.ap_parent_identifier(
            entry_id, "172.20.11.1", "172.20.11.1"
        )
        == entry_id
    )
    assert (
        ap_device_registry.ap_parent_identifier(
            entry_id, "172.20.11.1", "172.20.11.2"
        )
        == "entry_legacy_olt_172.20.11.2"
    )


def test_eboo_value_vector() -> None:
    fields = [
        ("pageidx_rows", "1,100"),
        ("filterkey_value", "Mac,"),
        ("search_item", "0"),
        ("search_condition", ""),
        ("auto_refresh", "0"),
        ("txtMaxRows", "100"),
        ("txtCurPageIndex", "1"),
        ("rebootToChangeMode", "Yes"),
    ]
    assert api.eboo_value(fields) == "6cbf7420"


def test_extract_embedded_json_html_unescapes() -> None:
    embedded = html_payload("STA_manage", {"respCode": 0, "data": {"list": [{"HostName": "a&b"}]}})
    result = api.extract_embedded_json(embedded, "STA_manage")
    assert result["data"]["list"][0]["HostName"] == "a&b"


def test_parse_ap_online_detail_embedded_json() -> None:
    detail = api.parse_ap_detail(
        """
        <SCRIPT>
        var list_ap ='{ "respCode":0, "data":{ "Model":"RH802GW-AX3", "IP":"172.20.11.27", "Version":"V0.0.49", "Mac":"44953BB8DCE0", "Status":"1", "Profile":"Default", "ChannelG24":"1", "ChannelG5":"40", "Assoc":"1", "Alias":"House11_Office", "SN":"RLGM3BB8DCE0", "Uplink":"2", "UplinkPort":"5", "BssidG24":"44953BB8DCE4", "BssidG5":"44953BB8DCE5", "SysDuration":"77425", "RamSize":"536870912", "FlashSize":"268435456", "DevName":"FTTRSub_B8DCE0", "CPUUsage":"5", "CPUTemp":"66", "MEMUsage":"30", "FlashUsage":"86", "DevSN":"RL2024090300054", "UpgradeFlag":"1", "ProfileIdx":"1" } } '
        let list_pon = '{ "result": 0, "data": "{ \\"pon_id\\": 1, \\"onu_id\\": 2, \\"pon_sn\\": \\"RLGM3BB8DCE0\\", \\"opt_temperature\\": \\" 51.45\\", \\"opt_current\\": \\" 12.23\\", \\"opt_voltage\\": \\"  3.26\\", \\"opt_tx_power\\": \\" -1.79\\", \\"opt_rx_power\\": \\"-15.34\\", \\"active\\": 1, \\"onu_status\\": \\"online\\", \\"ont_distance\\": 443, \\"opt_err_status\\": 0, \\"last_up_time\\": \\"2026-08-19 17:43:11\\", \\"last_down_time\\": \\"2026-08-19 17:42:35\\", \\"last_dying_gasptime\\": \\"2026-08-17 15:26:17\\", \\"last_down_cause\\": \\"FiberBroken\\", \\"dnopt_rx_power\\": \\"-19.86\\", \\"identify_vendor\\": \\"RLGM\\", \\"equipment_id\\": \\"RH802GW-AX3\\", \\"sn_address\\": \\"RLGM-3BB8DCE0\\", \\"hardware_version\\": \\"N/A\\", \\"software_version\\": \\"V0.0.49\\", \\"fireware_version\\": \\"N/A\\" }" } ';
        </SCRIPT>
        """
    )

    assert detail.mac == "44:95:3B:B8:DC:E0"
    assert detail.ip == "172.20.11.27"
    assert detail.online is True
    assert detail.alias == "House11_Office"
    assert detail.sn == "RLGM3BB8DCE0"
    assert detail.hostname == "FTTRSub_B8DCE0"
    assert detail.sys_duration == 77425
    assert detail.ram_size == 536870912
    assert detail.flash_size == 268435456
    assert detail.cpu_usage == 5
    assert detail.cpu_temperature == 66
    assert detail.memory_usage == 30
    assert detail.flash_usage == 86
    assert detail.pon_id == 1
    assert detail.onu_id == 2
    assert detail.pon_sn == "RLGM3BB8DCE0"
    assert detail.onu_status == "online"
    assert detail.ont_distance == 443
    assert detail.optical_temperature == 51.45
    assert detail.optical_current == 12.23
    assert detail.optical_voltage == 3.26
    assert detail.optical_tx_power == -1.79
    assert detail.optical_rx_power == -15.34
    assert detail.downstream_optical_rx_power == -19.86
    assert detail.active is True
    assert detail.last_down_cause == "fiber_broken"
    assert detail.last_up_time == "2026-08-19 17:43:11"
    assert detail.last_down_time == "2026-08-19 17:42:35"
    assert detail.last_dying_gasp_time == "2026-08-17 15:26:17"
    assert detail.hardware_version is None
    assert detail.software_version == "V0.0.49"


def test_respcode_3_normalizes_to_empty() -> None:
    data = api.normalize_snapshot([payload([], code=3)], [payload([], code=3)], olt_html=None)
    assert data.aps == {}
    assert data.stations == {}


def test_normalization_join_and_channel_rules() -> None:
    now = datetime(2026, 8, 20, tzinfo=UTC)
    data = api.normalize_snapshot(
        [
            payload(
                [
                    {
                        "Mac": "44953BB8DCD0",
                        "Alias": "Hall AP",
                        "Status": "1",
                        "BssidG24": "44:95:3b:b8:dc:d1",
                        "ChannelG24": "6",
                        "ChannelG5": "36",
                        "Assoc": "2",
                    }
                ]
            )
        ],
        [
            payload(
                [
                    {
                        "Mac": "7C45D04C1759",
                        "APMac": "44:95:3B:B8:DC:D0",
                        "Status": "1",
                        "Channel": "0",
                        "Bandwidth": "4",
                        "RSSI": "-61",
                    }
                ]
            )
        ],
        olt_html=None,
        now=now,
    )
    station = data.stations["7C:45:D0:4C:17:59"]
    assert station.ap_alias == "Hall AP"
    assert station.band is None
    assert station.bandwidth == "20/40/80 MHz"
    assert station.first_seen == now
    assert station.last_seen == now


def test_station_retention_keeps_then_expires_station() -> None:
    first = api.normalize_snapshot(
        [payload([])],
        [payload([{"Mac": "7C45D04C1759", "Status": "1"}])],
        olt_html=None,
        now=datetime(2026, 8, 20, 1, 0, tzinfo=UTC),
    )
    kept = api.normalize_snapshot(
        [payload([])],
        [payload([])],
        olt_html=None,
        previous=first,
        now=datetime(2026, 8, 20, 1, 1, tzinfo=UTC),
        station_retention=180,
    )
    expired = api.normalize_snapshot(
        [payload([])],
        [payload([])],
        olt_html=None,
        previous=first,
        now=datetime(2026, 8, 20, 1, 5, tzinfo=UTC),
        station_retention=180,
    )
    assert kept.stations["7C:45:D0:4C:17:59"].reported_online is True
    assert "7C:45:D0:4C:17:59" not in expired.stations


def test_station_freshness_marks_stale_then_removes_station() -> None:
    last_seen = datetime(2026, 8, 20, 1, 0, tzinfo=UTC)
    station = models.RltechStation(
        mac="7C:45:D0:4C:17:59",
        reported_online=True,
        home=True,
        last_seen=last_seen,
        ip="192.168.1.10",
        hostname="phone",
        vendor="Example Vendor",
        ssid="main",
        rssi=-55,
    )
    data = models.RltechData(stations={station.mac: station})

    stale = station_freshness.age_station_data(
        data,
        now=last_seen + timedelta(seconds=900),
        stale_after=900,
        retention=3600,
    )
    expired = station_freshness.age_station_data(
        data,
        now=last_seen + timedelta(seconds=3600),
        stale_after=900,
        retention=3600,
    )

    stale_station = stale.stations[station.mac]
    assert stale_station.reported_online is False
    assert stale_station.home is False
    assert stale_station.hostname == "phone"
    assert stale_station.vendor == "Example Vendor"
    assert stale_station.rssi == -55
    assert station.mac not in expired.stations


def test_station_inventory_rows_are_serialized_without_entities() -> None:
    now = datetime(2026, 8, 20, tzinfo=UTC)
    data = api.normalize_snapshot(
        [payload([])],
        [
            payload(
                [
                    {
                        "Mac": "7C45D04C1759",
                        "IP": "192.168.1.10",
                        "HostName": "phone",
                        "SSID": "main",
                        "APMac": "44953BB8DCD0",
                        "Status": "1",
                        "RSSI": "-55",
                        "Channel": "36",
                        "Vlan": "40",
                        "UpTime": "123",
                    }
                ]
            )
        ],
        olt_html=None,
        now=now,
    )

    rows = station_inventory.station_rows(data)

    assert rows == [
        {
            "mac": "7C:45:D0:4C:17:59",
            "ip": "192.168.1.10",
            "hostname": "phone",
            "vendor": None,
            "ssid": "main",
            "ap_mac": "44:95:3B:B8:DC:D0",
            "ap_ip": None,
            "ap_alias": None,
            "rssi": -55,
            "band": "5 GHz",
            "channel": 36,
            "vlan": 40,
            "uptime": 123,
            "reported_online": True,
            "first_seen": now.isoformat(),
            "last_seen": now.isoformat(),
            "home": True,
            "rx_rate": None,
            "tx_rate": None,
            "rx_nego_rate": None,
            "tx_nego_rate": None,
            "bandwidth": None,
            "total_count": None,
        }
    ]


def test_station_ap_ip_follows_inventory_without_another_station_report() -> None:
    now = datetime(2026, 12, 25, tzinfo=UTC)
    ap = models.RltechAp(mac="44:95:3B:B8:DC:D0", ip="192.0.2.10", online=True)
    station = models.RltechStation(
        mac="7C:45:D0:4C:17:59", ip="192.0.2.50", ap_mac=ap.mac,
        reported_online=True, home=True, last_seen=now,
    )
    data = models.RltechData(stations={station.mac: station})
    assert station_inventory.station_rows(data)[0]["ap_ip"] is None
    for ip in ("192.0.2.10", "192.0.2.11", None):
        data = replace(data, aps={ap.mac: replace(ap, ip=ip)})
        [row] = station_inventory.station_rows(data)
        assert row["ap_ip"] == ip
        assert row["ip"] == station.ip
        assert row["ap_mac"] == ap.mac


def test_station_ap_ip_hidden_for_both_conflict_participants_until_resolved() -> None:
    now = datetime(2026, 12, 25, tzinfo=UTC)
    first = models.RltechAp(mac="44:95:3B:B8:DC:D0", ip="192.0.2.10", online=True)
    second = replace(first, mac="44:95:3B:B8:DC:E0")
    stations = {
        mac: models.RltechStation(
            mac=mac, ap_mac=ap.mac, reported_online=True, home=True, last_seen=now,
        )
        for mac, ap in (("7C:45:D0:4C:17:59", first), ("7C:45:D0:4C:17:60", second))
    }
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    aps = {first.mac: first, second.mac: second}
    tracker.observe_http_inventory(aps, now=now)
    data = tracker.apply(models.RltechData(aps=aps, stations=stations))
    assert sum(bool(ap.ip) for ap in data.aps.values()) == 1
    rows = station_inventory.station_rows(data, conflicted_ips=tracker.conflicts)
    assert [row["ap_ip"] for row in rows] == [None, None]

    tracker.observe_mqtt_status(
        aps, mac=second.mac, online=True, reported_ip="192.0.2.11",
        now=now + timedelta(seconds=1),
    )
    rows = station_inventory.station_rows(tracker.apply(data), conflicted_ips=tracker.conflicts)
    assert [row["ap_ip"] for row in rows] == ["192.0.2.10", "192.0.2.11"]


def test_dhcp_enrichment_fills_missing_or_junk_station_hostnames() -> None:
    data = api.normalize_snapshot(
        [payload([])],
        [
            payload(
                [
                    {
                        "Mac": "7C45D04C1759",
                        "IP": "192.168.1.10",
                        "HostName": "N/A",
                        "Status": "1",
                    },
                    {
                        "Mac": "7C45D04C1760",
                        "IP": "192.168.1.11",
                        "HostName": "",
                        "Status": "1",
                    },
                ]
            )
        ],
        olt_html=None,
    )

    enriched = dhcp_enrichment.enrich_station_hostnames(
        data,
        {"7c45d04c1759": "phone-from-mac"},
        {"192.168.1.11": "tablet-from-ip"},
    )

    assert enriched.stations["7C:45:D0:4C:17:59"].hostname == "phone-from-mac"
    assert enriched.stations["7C:45:D0:4C:17:60"].hostname == "tablet-from-ip"


def test_dhcp_enrichment_does_not_replace_useful_fttr_hostname() -> None:
    data = api.normalize_snapshot(
        [payload([])],
        [
            payload(
                [
                    {
                        "Mac": "7C45D04C1759",
                        "IP": "192.168.1.10",
                        "HostName": "fttr-phone",
                        "Status": "1",
                    }
                ]
            )
        ],
        olt_html=None,
    )

    enriched = dhcp_enrichment.enrich_station_hostnames(
        data,
        {"7c45d04c1759": "dhcp-phone"},
        {"192.168.1.10": "dhcp-phone-ip"},
    )

    assert enriched.stations["7C:45:D0:4C:17:59"].hostname == "fttr-phone"


def test_oui_enrichment_fills_missing_station_vendor_only() -> None:
    data = models.RltechData(
        stations={
            "7C:45:D0:4C:17:59": models.RltechStation(
                mac="7C:45:D0:4C:17:59",
                reported_online=True,
                home=True,
                last_seen=None,
            ),
            "AA:BB:CC:00:00:01": models.RltechStation(
                mac="AA:BB:CC:00:00:01",
                reported_online=True,
                home=True,
                last_seen=None,
                vendor="Existing Vendor",
            ),
        }
    )

    enriched = oui_enrichment.enrich_station_vendors(
        data,
        lambda mac: {
            "7C:45:D0:4C:17:59": "Lookup Vendor",
            "AA:BB:CC:00:00:01": "Wrong Vendor",
        }.get(mac),
    )

    assert enriched.stations["7C:45:D0:4C:17:59"].vendor == "Lookup Vendor"
    assert enriched.stations["AA:BB:CC:00:00:01"].vendor == "Existing Vendor"


def test_mqtt_station_update_merges_into_station_inventory() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    data = models.RltechData(
        aps={
            "44:95:3B:B8:DC:D0": models.RltechAp(
                mac="44:95:3B:B8:DC:D0",
                alias="House53_Living",
                sn="RLGM3BB8DCD0",
            )
        }
    )
    cmd, update = mqtt.parse_mqtt_payload(
        json.dumps(
            {
                "Cmd": "XReport_StaList",
                "Data": {
                    "List": [
                        {
                            "Mac": "7C45D04C1759",
                            "APMac": "44953BB8DCD0",
                            "IP": "192.168.43.223",
                            "SSID": "wondervillage",
                            "RSSI": "-65",
                            "Bandwidth": "4",
                            "Channel": "40",
                            "Vlan": "40",
                            "RxRate": "1",
                            "TxRate": "2",
                            "RxNegoRate": "585",
                            "TxNegoRate": "864",
                            "UpTime": "5457",
                            "ToTalcnt": "123.45",
                            "Status": "1",
                        }
                    ]
                },
            }
        )
    )

    assert cmd == "XReport_StaList"
    merged = mqtt.merge_station_updates(data, update, now=now)
    station = merged.stations["7C:45:D0:4C:17:59"]
    assert station.ap_alias == "House53_Living"
    assert station.band == "5 GHz"
    assert station.bandwidth == "20/40/80 MHz"
    assert station.last_seen == now
    assert station.reported_online is True
    assert station.total_count == "123.45"


def test_mqtt_station_report_marks_known_ap_online() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    ap_mac = "44:95:3B:B8:DC:D0"
    data = models.RltechData(
        aps={ap_mac: models.RltechAp(mac=ap_mac, online=False)}
    )
    update = [
        mqtt.MqttStationUpdate(
            mac="7C:45:D0:4C:17:59",
            ap_mac=ap_mac,
            reported_online=True,
        )
    ]

    merged = mqtt.merge_station_updates(data, update, now=now)

    assert merged.aps[ap_mac].online is True


def test_mqtt_station_report_does_not_create_unknown_ap() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    update = [
        mqtt.MqttStationUpdate(
            mac="7C:45:D0:4C:17:59",
            ap_mac="44:95:3B:B8:FF:FF",
            reported_online=True,
        )
    ]

    merged = mqtt.merge_station_updates(models.RltechData(), update, now=now)

    assert merged.aps == {}


def test_mqtt_station_update_preserves_existing_hostname() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    previous = models.RltechStation(
        mac="7C:45:D0:4C:17:59",
        reported_online=True,
        home=True,
        last_seen=now,
        hostname="dhcp-phone",
    )
    data = models.RltechData(stations={previous.mac: previous})
    update = [
        mqtt.MqttStationUpdate(
            mac=previous.mac,
            ip="192.168.43.223",
            hostname=None,
            reported_online=True,
        )
    ]

    merged = mqtt.merge_station_updates(data, update, now=now + timedelta(seconds=5))

    assert merged.stations[previous.mac].hostname == "dhcp-phone"


def test_station_first_seen_is_preserved_across_http_and_mqtt_updates() -> None:
    first_seen = datetime(2026, 8, 21, 11, 0, tzinfo=UTC)
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    previous_station = models.RltechStation(
        mac="7C:45:D0:4C:17:59",
        reported_online=True,
        home=True,
        first_seen=first_seen,
        last_seen=first_seen,
        hostname="phone",
    )
    previous = models.RltechData(stations={previous_station.mac: previous_station})

    http_data = api.normalize_snapshot(
        [payload([])],
        [payload([{"Mac": "7C45D04C1759", "Status": "1"}])],
        olt_html=None,
        previous=previous,
        now=now,
    )
    mqtt_data = mqtt.merge_station_updates(
        http_data,
        [mqtt.MqttStationUpdate(mac=previous_station.mac, reported_online=True)],
        now=now + timedelta(seconds=5),
    )

    assert http_data.stations[previous_station.mac].first_seen == first_seen
    assert mqtt_data.stations[previous_station.mac].first_seen == first_seen
    assert mqtt_data.stations[previous_station.mac].last_seen == now + timedelta(
        seconds=5
    )


def test_mqtt_station_update_preserves_unreported_fields() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    previous = models.RltechStation(
        mac="7C:45:D0:4C:17:59",
        reported_online=False,
        home=False,
        last_seen=now - timedelta(minutes=10),
        ip="192.168.43.223",
        hostname="dhcp-phone",
        vendor="Example Vendor",
        ssid="wondervillage",
        rssi=-65,
        rx_rate=1,
        tx_rate=2,
        rx_nego_rate=585,
        tx_nego_rate=864,
        uptime=600,
        channel=40,
        band="5 GHz",
        bandwidth="20/40/80 MHz",
        vlan=40,
        total_count="88.00",
    )
    data = models.RltechData(stations={previous.mac: previous})
    update = [mqtt.MqttStationUpdate(mac=previous.mac, reported_online=True)]

    merged = mqtt.merge_station_updates(data, update, now=now)

    station = merged.stations[previous.mac]
    assert station.reported_online is True
    assert station.home is True
    assert station.last_seen == now
    assert station.hostname == "dhcp-phone"
    assert station.vendor == "Example Vendor"
    assert station.rssi == -65
    assert station.tx_nego_rate == 864
    assert station.bandwidth == "20/40/80 MHz"
    assert station.total_count == "88.00"


def test_mqtt_station_update_preserves_zero_total_count() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    data = models.RltechData()
    cmd, updates = mqtt.parse_mqtt_payload(
        json.dumps(
            {
                "Cmd": "XReport_StaList",
                "Data": {
                    "List": [
                        {
                            "Mac": "7C45D04C1759",
                            "Status": 1,
                            "ToTalcnt": 0,
                        }
                    ]
                },
            }
        )
    )

    assert cmd == "XReport_StaList"
    merged = mqtt.merge_station_updates(data, updates, now=now)
    assert merged.stations["7C:45:D0:4C:17:59"].total_count == "0"


def test_mqtt_port_update_keeps_only_ethernet_records() -> None:
    message = {
        "Cmd": "STA_ACTUAL_PORT_UPDATE",
        "Send": "44953BB8DD90",
        "Data": (
            "bulkData;44953BB8DD90;7C45D04C175E,1,1,0;8CA96F0530DD,1,0,40;"
            "invalid,2,0,40;0123456789AB,invalid,0,40;7C45D04BE2AE,2,0,0"
        ),
    }
    cmd, update = mqtt.parse_mqtt_payload(json.dumps(message), mqtt.TOPIC_AP_NOTIFY)
    assert cmd == "STA_ACTUAL_PORT_UPDATE"
    assert update == mqtt.MqttEthernetUpdate(
        "44:95:3B:B8:DD:90", (("8C:A9:6F:05:30:DD", 1), ("7C:45:D0:4B:E2:AE", 2)),
    )
    assert mqtt.parse_ethernet_update({**message, "Send": "44953BB8DCD0"}) is None
    wifi_only = "bulkData;44953BB8DD90;7C45D04C175E,1,1,0;7C45D04BE2AE,1,1,0"
    assert mqtt.parse_ethernet_update({**message, "Data": wifi_only}) is None


def test_ethernet_sighting_rows_use_current_dhcp_data_by_mac(monkeypatch) -> None:
    report = {
        "ap_mac": "44:95:3B:B8:E0:60", "ap_alias": "Office", "mac": "7C:45:D0:4C:17:59",
        "port": 1, "seen_at": 123.0,
    }
    unknown = {**report, "mac": "02:00:00:00:00:01"}
    cache = {"7c45d04c1759": {"ip": "192.168.40.57", "hostname": "unknown"}}
    monkeypatch.setattr(ethernet_sightings, "dhcp_address_data", lambda _hass: cache)
    monkeypatch.setattr(
        ethernet_sightings, "lookup_mac_vendor",
        lambda mac: "Sample Vendor" if mac == report["mac"] else None,
    )

    rows = ethernet_sightings.ethernet_sighting_rows(None, [report, unknown])
    assert rows == [
        {**report, "ip": "192.168.40.57", "hostname": None, "vendor": "Sample Vendor"},
        {**unknown, "ip": None, "hostname": None, "vendor": None},
    ]
    cache["7c45d04c1759"] = {"ip": "", "hostname": "office-pc"}
    assert ethernet_sightings.ethernet_sighting_rows(None, [report]) == [
        {**report, "ip": None, "hostname": "office-pc", "vendor": "Sample Vendor"},
    ]
    assert set(report) == {"ap_mac", "ap_alias", "mac", "port", "seen_at"}

    def unavailable(_hass):
        raise ImportError("DHCP unavailable")

    monkeypatch.setattr(ethernet_sightings, "dhcp_address_data", unavailable)
    assert ethernet_sightings.ethernet_sighting_rows(None, [report]) == [
        {**report, "ip": None, "hostname": None, "vendor": "Sample Vendor"},
    ]


def test_ethernet_sighting_rows_keep_latest_report_per_client_ap_and_port(monkeypatch) -> None:
    monkeypatch.setattr(ethernet_sightings, "dhcp_address_data", lambda _hass: {})
    monkeypatch.setattr(ethernet_sightings, "lookup_mac_vendor", lambda _mac: None)
    first = {
        "ap_mac": "44:95:3B:B8:E0:60", "ap_alias": "Office", "mac": "7C:45:D0:4C:17:59",
        "port": 1, "seen_at": 101.0,
    }
    latest = {**first, "ap_alias": "Living", "seen_at": 103.0}
    repeated = {**first, "ap_mac": "44953bb8e060", "mac": "7c45d04c1759", "seen_at": 102.0}
    other_port = {**first, "port": 2}
    other_ap = {**first, "ap_mac": "44:95:3B:B8:E0:70"}
    other_client = {**first, "mac": "02:00:00:00:00:01"}
    history = [first, other_port, latest, repeated, other_ap, other_client]

    rows = ethernet_sightings.ethernet_sighting_rows(None, history)

    assert rows == [
        {**sighting, "ip": None, "hostname": None, "vendor": None}
        for sighting in [latest, other_port, other_ap, other_client]
    ]
    assert history == [first, other_port, latest, repeated, other_ap, other_client]


def test_ethernet_sightings_are_retained_across_reload_with_both_limits() -> None:
    class MemoryStore:
        saved = "null"
        pending = None
        scheduled = 0

        async def async_load(self):
            return json.loads(self.saved)

        def async_delay_save(self, callback, delay):
            self.pending = callback
            self.scheduled += 1

        async def async_save(self, rows):
            self.saved = json.dumps(rows)
            self.pending = None

    async def run() -> None:
        now = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
        ap_mac = "44:95:3B:B8:DD:90"
        mac = "8C:A9:6F:05:30:DD"
        on_port_1 = mqtt.MqttEthernetUpdate(ap_mac, ((mac, 1),))
        on_port_2 = mqtt.MqttEthernetUpdate(ap_mac, ((mac, 2),))
        store = MemoryStore()
        history = ethernet_sightings.EthernetSightings(store)
        await history.async_load(now)
        history.async_record(on_port_1, ap_alias="House47", now=now - timedelta(days=8))
        for _ in range(1000):
            history.async_record(on_port_1, ap_alias="House47", now=now)
        history.async_record(on_port_2, ap_alias="House47", now=now + timedelta(days=1))
        assert store.scheduled == 1
        await history.async_flush()

        reloaded = ethernet_sightings.EthernetSightings(store)
        await reloaded.async_load(now + timedelta(days=1))
        rows = reloaded.async_rows(now + timedelta(days=1))
        assert len(rows) == 1000
        assert rows[0] == {
            "mac": mac, "ap_mac": ap_mac, "ap_alias": "House47", "port": 2,
            "seen_at": (now + timedelta(days=1)).timestamp(),
        }
        assert all(row["seen_at"] >= now.timestamp() for row in rows)
        assert [r["port"] for r in rows[:2]] == [2, 1]

        reloaded.async_prune(now + timedelta(days=7, seconds=1))
        await reloaded.async_flush()
        assert json.loads(store.saved) == [rows[0]]

    asyncio.run(run())


def test_mqtt_stats_exposes_last_station_message() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    stats = mqtt.RltechMqttStats(last_message=now, last_station_message=now)

    result = stats.as_dict()

    assert result["last_message"] == now.isoformat()
    assert result["last_station_message"] == now.isoformat()


def test_mqtt_ap_health_updates_known_ap_only_and_stabilizes_boot_time() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0",
        sn="RLGM3BB8DCD0",
        assoc_count=1,
    )
    previous_boot = now - timedelta(seconds=100)
    data = models.RltechData(
        aps={ap.mac: ap},
        ap_details={
            ap.mac: models.RltechApDetail(
                mac=ap.mac,
                last_boot=previous_boot,
                cpu_usage=5,
            )
        },
    )
    cmd, update = mqtt.parse_mqtt_payload(
        json.dumps(
            {
                "Cmd": "XReport_ExtendInfo",
                "Send": "44953BB8DCD0",
                "Data": {
                    "PONSN": "RLGM3BB8DCD0",
                    "Assoc": "12",
                    "CPUUsage": "8",
                    "CPUTemp": "66",
                    "MEMUsage": "30",
                    "FlashUsage": "86",
                    "SysDuration": "101",
                },
            }
        )
    )

    assert cmd == "XReport_ExtendInfo"
    merged = mqtt.merge_ap_health_update(data, update, now=now)
    detail = merged.ap_details[ap.mac]
    assert merged.aps[ap.mac].assoc_count == 12
    assert detail.cpu_usage == 8
    assert detail.cpu_temperature == 66
    assert detail.memory_usage == 30
    assert detail.flash_usage == 86
    assert detail.last_boot == previous_boot
    assert merged.aps[ap.mac].online is True

    unknown = mqtt.MqttApHealthUpdate(mac="44:95:3B:B8:FF:FF", assoc_count=99)
    assert mqtt.merge_ap_health_update(data, unknown, now=now) is data


@pytest.mark.parametrize(
    ("onu_status", "onu_age", "expected"),
    [("online", 60, "link_up"), ("offline", 60, "offline"),
     ("online", 180, "unknown"), (None, None, "unknown")],
)
def test_ap_heartbeat_timeout_uses_only_fresh_onu_status(onu_status, onu_age, expected) -> None:
    now = datetime.now(UTC)
    mac, serial = "44:95:3B:B8:DD:A0", "RLGM3BB8DDA0"
    onu = {} if onu_age is None else {
        serial: models.RltechApDetail(
            onu_status=onu_status, last_update=now - timedelta(seconds=onu_age),
        )
    }
    data = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn=serial, online=True)},
        ap_details={mac: models.RltechApDetail(mqtt_heartbeat_at=now - timedelta(minutes=3))},
        onu_by_serial=onu,
    )

    expired = ap_inventory.update_ap_reachability(data, now=now, scan_interval=60)
    assert expired.ap_states == {mac: expected}
    assert expired.aps[mac].online is True  # Model the controller's stale online flag.
    assert expired.online_ap_count == 0
    assert ap_inventory.ap_rows(expired)[0]["state"] == expected

    heartbeat = mqtt.merge_ap_health_update(expired, mqtt.MqttApHealthUpdate(mac=mac), now=now)
    recovered = ap_inventory.update_ap_reachability(heartbeat, now=now, scan_interval=60)
    assert recovered.ap_states == {mac: "online"}
    assert recovered.online_ap_count == 1


def test_ap_mqtt_offline_invalidates_heartbeat_through_an_in_flight_poll() -> None:
    now = datetime.now(UTC)
    mac, serial = "44:95:3B:B8:DD:A0", "RLGM3BB8DDA0"
    data = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn=serial, online=True)},
        onu_by_serial={serial: models.RltechApDetail(onu_status="online", last_update=now)},
    )
    heartbeat = mqtt.merge_ap_health_update(data, mqtt.MqttApHealthUpdate(mac=mac), now=now)
    offline = mqtt.merge_ap_status_update(heartbeat, mqtt.MqttApStatusUpdate(mac=mac, online=False))
    merged = mqtt.preserve_live_overlay(offline, heartbeat, heartbeat)
    state = ap_inventory.update_ap_reachability(merged, now=now, scan_interval=60)
    assert state.ap_details[mac].mqtt_heartbeat_at is None
    assert state.ap_states == {mac: "link_up"}


def test_mqtt_ap_bssid_lists_take_precedence_over_primary_addresses() -> None:
    update = mqtt.parse_ap_health({
        "Send": "44953BB8DCD0",
        "Data": {
            "BssidG24": "44953BB8DCD4",
            "BssListG24": (
                " 46953BB8DCD4,44953bb8dcd4,46953BB8DCD4,000000000000,ZZ953BB8DCD4"
            ),
            "BssidG5": "44:95:3b:b8:dc:d5",
        },
    })
    assert update is not None
    assert update.bssid_24 == "46:95:3B:B8:DC:D4, 44:95:3B:B8:DC:D4"
    assert update.bssid_5 == "44:95:3B:B8:DC:D5"

    update = mqtt.parse_ap_health({
        "Data": {
            "Send": "44953BB8DCD0",
            "BssListG24": "invalid",
            "BssidG24": "44953BB8DCD4",
            "BssListG5": "",
            "BssidG5": "44953BB8DCD5",
        },
    })
    assert update is not None
    assert update.bssid_24 is None
    assert update.bssid_5 == ""


def test_mqtt_ap_bssids_replace_snapshots_and_survive_concurrent_http_poll() -> None:
    mac = "44:95:3B:B8:DC:D0"
    ap = models.RltechAp(
        mac=mac,
        sn="RLGM3BB8DCD0",
        online=True,
        bssid_24="44:95:3B:B8:DC:D4",
        bssid_5="44:95:3B:B8:DC:D5",
    )
    baseline = models.RltechData(aps={mac: ap})
    poll_started = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    first = mqtt.merge_ap_health_update(
        baseline,
        mqtt.MqttApHealthUpdate(mac=mac, bssid_24="44:95:3B:B8:DC:D4, 46:95:3B:B8:DC:D4"),
        now=poll_started,
    )
    current = mqtt.merge_ap_health_update(
        first,
        mqtt.MqttApHealthUpdate(mac=mac, bssid_24="46:95:3B:B8:DC:D4", bssid_5=""),
        now=poll_started + timedelta(seconds=1),
    )
    current = mqtt.merge_ap_health_update(
        current, mqtt.MqttApHealthUpdate(mac=mac, assoc_count=1),
        now=poll_started + timedelta(seconds=2),
    )
    protected = {mac: {"bssid_24", "bssid_5"}}
    merged = mqtt.preserve_live_overlay(current, baseline, first, live_ap_fields=protected)
    [row] = ap_inventory.ap_rows(merged)
    assert row["bssid_24"] == "46:95:3B:B8:DC:D4"
    assert row["bssid_5"] == ""
    assert row["online"] is True

    expired = mqtt.preserve_live_overlay(current, baseline, current)
    assert expired.aps[mac].bssid_24 == ap.bssid_24
    assert expired.aps[mac].bssid_5 == ap.bssid_5

    replacement = models.RltechData(aps={mac: replace(ap, sn="RLGM3BB8DCE0")})
    replaced = mqtt.preserve_live_overlay(current, replacement, first, live_ap_fields=protected)
    assert replaced.aps == replacement.aps


def test_mqtt_ap_lifecycle_updates_known_ap_only() -> None:
    mac = "44:95:3B:B8:DC:D0"
    data = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                sn="RLGM3BB8DCD0",
                online=True,
            )
        }
    )
    cmd, update = mqtt.parse_mqtt_payload(
        json.dumps({"Mac": "44953BB8DCD0"}), mqtt.TOPIC_AP_OFFLINE
    )

    assert cmd == "APOffline"
    assert isinstance(update, mqtt.MqttApStatusUpdate)
    assert update.mac == mac
    assert update.online is False

    merged = mqtt.merge_ap_status_update(data, update)
    assert merged.aps[mac].online is False
    assert mqtt.merge_ap_status_update(merged, update) is merged

    unknown = mqtt.MqttApStatusUpdate(
        online=True, mac="44:95:3B:B8:FF:FF", sn=None
    )
    assert mqtt.merge_ap_status_update(data, unknown) is data


def test_mqtt_ap_online_parses_reported_metadata() -> None:
    cmd, update = mqtt.parse_mqtt_payload(
        json.dumps(
            {
                "DevSN": "RL2024090300111",
                "IPAddress": "172.20.11.22",
                "MAC": "44953BB8E070",
                "Model": "RH802GW-AX3",
                "PONSN": "RLGM3BB8E070",
                "Version": "V0.0.49",
            }
        ),
        mqtt.TOPIC_AP_ONLINE,
    )

    assert cmd == "APOnline"
    assert isinstance(update, mqtt.MqttApStatusUpdate)
    assert update.mac == "44:95:3B:B8:E0:70"
    assert update.sn == "RLGM3BB8E070"
    assert update.version == "V0.0.49"
    assert update.ip == "172.20.11.22"


def test_mqtt_ap_lifecycle_can_match_by_sn() -> None:
    mac = "44:95:3B:B8:DC:D0"
    data = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                sn="RLGM3BB8DCD0",
                online=False,
            )
        }
    )
    cmd, update = mqtt.parse_mqtt_payload(
        json.dumps(
            {
                "Data": {
                    "PONSN": "RLGM-3BB8DCD0",
                    "Version": "V0.0.49",
                    "IPAddress": "172.20.11.15",
                }
            }
        ),
        mqtt.TOPIC_AP_ONLINE,
    )

    assert cmd == "APOnline"
    assert isinstance(update, mqtt.MqttApStatusUpdate)
    assert update.sn == "RLGM3BB8DCD0"
    assert update.online is True
    assert update.version == "V0.0.49"
    assert update.ip == "172.20.11.15"

    merged = mqtt.merge_ap_status_update(data, update)
    assert merged.aps[mac].online is True
    assert merged.aps[mac].version == "V0.0.49"
    assert merged.aps[mac].ip == "172.20.11.15"


def test_mqtt_ap_offline_does_not_replace_inventory_metadata() -> None:
    mac = "44:95:3B:B8:DC:D0"
    data = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                sn="RLGM3BB8DCD0",
                version="V0.0.49",
                ip="172.20.11.15",
                online=True,
            )
        }
    )

    merged = mqtt.merge_ap_status_update(
        data,
        mqtt.MqttApStatusUpdate(
            online=False,
            mac=mac,
            version="stale",
            ip="192.0.2.1",
        ),
    )

    assert merged.aps[mac].online is False
    assert merged.aps[mac].version == "V0.0.49"
    assert merged.aps[mac].ip == "172.20.11.15"


def test_mqtt_ap_offline_clears_mqtt_health_but_keeps_port80_data() -> None:
    mac = "44:95:3B:B8:DC:D0"
    sn = "RLGM3BB8DCD0"
    data = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn=sn, online=True)},
        ap_details={
            mac: models.RltechApDetail(
                mac=mac,
                cpu_usage=8,
                cpu_temperature=65,
                memory_usage=30,
                flash_usage=86,
                last_boot=datetime(2026, 8, 21, 10, 0, tzinfo=UTC),
            )
        },
        onu_by_serial={
            sn: models.RltechApDetail(
                optical_rx_power=-15.4,
                optical_tx_power=-1.8,
                last_down_cause="dying_gasp",
                reg_off_time=datetime(2026, 8, 21, 11, 0, tzinfo=UTC),
                source_host="172.20.11.2",
            )
        },
    )

    merged = mqtt.merge_ap_status_update(
        data,
        mqtt.MqttApStatusUpdate(online=False, mac=mac, sn=None),
    )
    detail = merged.ap_detail(merged.aps[mac])

    assert merged.aps[mac].online is False
    assert merged.onu_by_serial is data.onu_by_serial
    for key in models.MQTT_AP_HEALTH_KEYS:
        assert getattr(detail, key) is None
    assert detail.optical_rx_power == -15.4
    assert detail.optical_tx_power == -1.8
    assert detail.last_down_cause == "dying_gasp"
    assert detail.reg_off_time == datetime(2026, 8, 21, 11, 0, tzinfo=UTC)
    assert detail.source_host == "172.20.11.2"


def test_mqtt_live_overlay_preserves_newer_station_update() -> None:
    fresh_time = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    current_time = fresh_time + timedelta(seconds=10)
    mac = "7C:45:D0:4C:17:59"
    fresh = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=fresh_time,
                ip="192.168.43.10",
                hostname=None,
                rssi=-80,
            )
        }
    )
    current = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=current_time,
                ip="192.168.43.10",
                hostname="dhcp-phone",
                rssi=-55,
            )
        }
    )

    merged = mqtt.preserve_live_overlay(current, fresh)

    assert merged.stations[mac].last_seen == current_time
    assert merged.stations[mac].hostname == "dhcp-phone"
    assert merged.stations[mac].rssi == -55


def test_mqtt_live_overlay_keeps_http_station_when_newer() -> None:
    fresh_time = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    current_time = fresh_time - timedelta(seconds=10)
    mac = "7C:45:D0:4C:17:59"
    fresh = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=fresh_time,
                hostname=None,
                rssi=-55,
            )
        }
    )
    current = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=current_time,
                hostname="dhcp-phone",
                rssi=-80,
            )
        }
    )

    merged = mqtt.preserve_live_overlay(current, fresh)

    assert merged.stations[mac].last_seen == fresh_time
    assert merged.stations[mac].hostname == "dhcp-phone"
    assert merged.stations[mac].rssi == -55


def test_mqtt_live_overlay_does_not_resurrect_unchanged_expired_station() -> None:
    seen_time = datetime(2026, 8, 21, 0, 0, tzinfo=UTC)
    mac = "7C:45:D0:4C:17:59"
    previous = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=seen_time,
                hostname="stale-client",
            )
        }
    )
    current = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=seen_time,
                hostname="stale-client",
            )
        }
    )
    fresh = models.RltechData(stations={})

    merged = mqtt.preserve_live_overlay(current, fresh, previous)

    assert mac not in merged.stations


def test_mqtt_live_overlay_keeps_station_changed_during_poll() -> None:
    seen_time = datetime(2026, 8, 21, 0, 0, tzinfo=UTC)
    mqtt_time = seen_time + timedelta(seconds=30)
    mac = "7C:45:D0:4C:17:59"
    previous = models.RltechData(stations={})
    current = models.RltechData(
        stations={
            mac: models.RltechStation(
                mac=mac,
                reported_online=True,
                home=True,
                last_seen=mqtt_time,
                hostname="mqtt-client",
            )
        }
    )
    fresh = models.RltechData(stations={})

    merged = mqtt.preserve_live_overlay(current, fresh, previous)

    assert merged.stations[mac].last_seen == mqtt_time


def test_mqtt_live_overlay_preserves_ap_health_without_overwriting_optics() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    mac = "44:95:3B:B8:DC:D0"
    ap = models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", assoc_count=1)
    fresh = models.RltechData(
        aps={mac: ap},
        onu_by_serial={
            ap.sn: models.RltechApDetail(
                optical_tx_power=-1.79,
                optical_rx_power=-15.46,
                last_update=now,
            )
        },
    )
    current = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", assoc_count=12)},
        ap_details={
            mac: models.RltechApDetail(
                mac=mac,
                cpu_usage=8,
                cpu_temperature=66,
                memory_usage=30,
                flash_usage=86,
                sys_duration=3600,
                last_boot=now - timedelta(hours=1),
                last_update=now - timedelta(seconds=5),
            )
        },
    )

    merged = mqtt.preserve_live_overlay(current, fresh)
    detail = merged.ap_detail(merged.aps[mac])

    assert merged.aps[mac].assoc_count == 12
    assert merged.onu_by_serial is fresh.onu_by_serial
    assert detail.optical_tx_power == -1.79
    assert detail.optical_rx_power == -15.46
    assert detail.cpu_usage == 8
    assert detail.cpu_temperature == 66
    assert detail.memory_usage == 30
    assert detail.flash_usage == 86
    assert detail.sys_duration == 3600


def test_mqtt_live_overlay_only_preserves_ap_assoc_changed_during_poll() -> None:
    mac = "44:95:3B:B8:DC:D0"
    previous = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", assoc_count=12)}
    )
    current_unchanged = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", assoc_count=12)}
    )
    current_changed = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", assoc_count=13)}
    )
    fresh = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", assoc_count=9)}
    )

    stale_merged = mqtt.preserve_live_overlay(current_unchanged, fresh, previous)
    changed_merged = mqtt.preserve_live_overlay(current_changed, fresh, previous)

    assert stale_merged.aps[mac].assoc_count == 9
    assert changed_merged.aps[mac].assoc_count == 13


def test_mqtt_live_overlay_preserves_ap_online_changed_during_poll() -> None:
    mac = "44:95:3B:B8:DC:D0"
    previous = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", online=True)}
    )
    current_unchanged = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", online=True)}
    )
    current_changed = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", online=False)}
    )
    fresh = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", online=True)}
    )

    stale_merged = mqtt.preserve_live_overlay(current_unchanged, fresh, previous)
    changed_merged = mqtt.preserve_live_overlay(current_changed, fresh, previous)

    assert stale_merged.aps[mac].online is True
    assert changed_merged.aps[mac].online is False


def test_mqtt_live_overlay_preserves_recent_fields_updated_before_poll() -> None:
    mac = "44:95:3B:B8:DC:D0"
    current = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                sn="RLGM3BB8DCD0",
                online=False,
                assoc_count=7,
                version="V0.0.49",
                ip="172.20.11.15",
            )
        }
    )
    fresh = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                sn="RLGM3BB8DCD0",
                online=True,
                assoc_count=2,
                version="V0.0.41",
                ip="172.20.11.99",
            )
        }
    )

    merged = mqtt.preserve_live_overlay(
        current,
        fresh,
        current,
        live_ap_fields={mac: {"online", "assoc_count", "version", "ip"}},
    )

    assert merged.aps[mac].online is False
    assert merged.aps[mac].assoc_count == 7
    assert merged.aps[mac].version == "V0.0.49"
    assert merged.aps[mac].ip == "172.20.11.15"


def test_mqtt_live_overlay_does_not_preserve_unrelated_ap_field() -> None:
    mac = "44:95:3B:B8:DC:D0"
    previous = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                online=True,
                assoc_count=2,
            )
        }
    )
    current = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                online=True,
                assoc_count=7,
            )
        }
    )
    fresh = models.RltechData(
        aps={
            mac: models.RltechAp(
                mac=mac,
                online=False,
                assoc_count=1,
            )
        }
    )

    merged = mqtt.preserve_live_overlay(current, fresh, previous)

    assert merged.aps[mac].assoc_count == 7
    assert merged.aps[mac].online is False


def test_offline_ap_mqtt_health_clears_without_removing_port80_optics() -> None:
    mac = "44:95:3B:B8:DC:D0"
    sn = "RLGM3BB8DCD0"
    data = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn=sn, online=False)},
        ap_details={mac: models.RltechApDetail(mac=mac, cpu_usage=8)},
        onu_by_serial={
            sn: models.RltechApDetail(
                optical_rx_power=-15.4,
                last_down_cause="pon_los",
            )
        },
    )

    normalized = mqtt.clear_offline_ap_mqtt_health(data)

    assert normalized.onu_by_serial[sn].optical_rx_power == -15.4
    assert normalized.ap_details[mac].cpu_usage is None
    assert normalized.onu_by_serial[sn].last_down_cause == "pon_los"


def test_mqtt_packet_reader_handles_publish_ping_and_disconnect() -> None:
    async def run() -> None:
        client = mqtt.AsyncPskMqttClient(
            "olt",
            8883,
            "admin",
            "123456",
            psk_identity="admin",
            psk_hex="61646D696E21402324",
            client_id="test",
        )
        reader = asyncio.StreamReader()
        reader.feed_data(
            mqtt._packet(0x30, mqtt._pack_string("topic") + b'{"ok":true}')
            + mqtt._packet(0xD0, b"")
            + mqtt._packet(0xE0, b"")
        )
        client.reader = reader

        assert await client.read_message() == ("topic", '{"ok":true}')
        assert await client.read_message() is None
        try:
            await client.read_message()
        except mqtt.RltechMqttError:
            return
        raise AssertionError("expected broker disconnected error")

    asyncio.run(run())


def test_mqtt_stop_cancels_task_when_disconnect_fails() -> None:
    async def run() -> None:
        stats = mqtt.RltechMqttStats(enabled=True, connected=True)
        manager = mqtt.RltechMqttManager(
            host="olt",
            port=8883,
            username="admin",
            password="password",
            psk_identity="admin",
            psk_hex="61646D696E21402324",
            client_id="test",
            apply_update=lambda *_args: None,
            stats=stats,
        )

        class FailedDisconnectClient:
            async def disconnect(self):
                raise OSError("socket close failed")

        task = asyncio.create_task(asyncio.sleep(60))
        manager._client = FailedDisconnectClient()
        manager._task = task

        await manager.stop()

        assert task.cancelled()
        assert manager._task is None
        assert manager._client is None
        assert stats.connected is False

    asyncio.run(run())


def test_mqtt_subscribe_accepts_suback() -> None:
    class FakeWriter:
        def __init__(self) -> None:
            self.written = b""

        def write(self, data: bytes) -> None:
            self.written += data

        async def drain(self) -> None:
            return None

    async def run() -> None:
        client = mqtt.AsyncPskMqttClient(
            "olt",
            8883,
            "admin",
            "123456",
            psk_identity="admin",
            psk_hex="61646D696E21402324",
            client_id="test",
        )
        reader = asyncio.StreamReader()
        reader.feed_data(mqtt._packet(0x90, b"\x00\x01\x00"))
        client.reader = reader
        writer = FakeWriter()
        client.writer = writer

        await client.subscribe(["topic"])

        assert writer.written.startswith(b"\x82")

    asyncio.run(run())


def test_mqtt_connect_packet_uses_longer_keepalive(monkeypatch) -> None:
    class FakeWriter:
        def __init__(self) -> None:
            self.written = b""

        def write(self, data: bytes) -> None:
            self.written += data

        async def drain(self) -> None:
            return None

        def get_extra_info(self, _name):
            return None

    async def fake_open_connection(*_args, **_kwargs):
        reader = asyncio.StreamReader()
        reader.feed_data(mqtt._packet(0x20, b"\x00\x00"))
        return reader, writer

    async def run() -> None:
        monkeypatch.setattr(mqtt.asyncio, "open_connection", fake_open_connection)
        monkeypatch.setattr(mqtt, "build_psk_context", lambda *_args: None)
        client = mqtt.AsyncPskMqttClient(
            "olt",
            8883,
            "admin",
            "123456",
            psk_identity="admin",
            psk_hex="61646D696E21402324",
            client_id="test",
        )

        await client.connect()

        assert writer.written.startswith(b"\x10")
        assert b"\x00<" in writer.written

    writer = FakeWriter()
    asyncio.run(run())


def test_dhcp_match_summary_counts_fillable_missing_hostnames() -> None:
    data = api.normalize_snapshot(
        [payload([])],
        [
            payload(
                [
                    {
                        "Mac": "0EF0A5FA19C9",
                        "IP": "192.168.43.207",
                        "HostName": "",
                        "Status": "1",
                    },
                    {
                        "Mac": "7C45D04C1760",
                        "IP": "192.168.1.11",
                        "HostName": "",
                        "Status": "1",
                    },
                ]
            )
        ],
        olt_html=None,
    )

    summary = hostname_enrichment.dhcp_match_summary(
        object(),
        data.stations.values(),
        lookup_fn=lambda _hass: (
            {"0ef0a5fa19c9": "Yaron-s-Tab-S7-FE"},
            {"192.168.43.207": "Yaron-s-Tab-S7-FE"},
        ),
    )

    assert summary["dhcp_mac_count"] == 1
    assert summary["dhcp_ip_count"] == 1
    assert summary["station_mac_match_count"] == 1
    assert summary["station_ip_match_count"] == 1
    assert summary["station_missing_hostname_fillable_count"] == 1


def test_ap_inventory_rows_are_serialized_for_table() -> None:
    data = api.normalize_snapshot(
        [
            payload(
                [
                    {
                        "Mac": "44953BB8DCD0",
                        "Alias": "Hall AP",
                        "IP": "192.168.1.20",
                        "Model": "RH802GW-AX3",
                        "Version": "V0.0.49",
                        "Status": "1",
                        "Profile": "Default",
                        "ProfileIdx": "1",
                        "BssidG24": "44953BB8DCD4",
                        "BssidG5": "44953BB8DCD5",
                        "ChannelG24": "6",
                        "ChannelG5": "40",
                        "Assoc": "3",
                        "Uplink": "2",
                        "UplinkPort": "6",
                        "SN": "RLGM3BB8DCD0",
                        "DevSN": "RL2024090300001",
                        "UpgradeFlag": "1",
                    }
                ]
            )
        ],
        [payload([])],
        olt_html=None,
    )

    rows = ap_inventory.ap_rows(data)

    assert rows == [
        {
            "device_id": None,
            "hardware_id": "RLGM3BB8DCD0",
            "mac": "44:95:3B:B8:DC:D0",
            "alias": "Hall AP",
            "ip": "192.168.1.20",
            "online": True,
            "model": "RH802GW-AX3",
            "version": "V0.0.49",
            "profile": "Default",
            "profile_idx": "1",
            "channel_24": 6,
            "channel_5": 40,
            "bssid_24": "44:95:3B:B8:DC:D4",
            "bssid_5": "44:95:3B:B8:DC:D5",
            "assoc_count": 3,
            "uplink": 2,
            "uplink_port": 6,
            "sn": "RLGM3BB8DCD0",
            "dev_sn": "RL2024090300001",
            "upgrade_flag": "1",
            "entities": {},
        }
    ]


def test_ap_sensor_unique_id_prefers_serial() -> None:
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0",
        sn="RLGM3BB8DCD0",
        dev_sn="RL2024090300001",
    )

    assert (
        identifiers.child_entity_unique_id("entry", ap.sn, "assoc_count")
        == "entry_ap_RLGM3BB8DCD0_assoc_count"
    )
    assert identifiers.AP_SENSOR_KEYS[:4] == ("online", "assoc_count", "profile", "alias")
    assert "optical_rx_power" in identifiers.AP_SENSOR_KEYS
    assert "onu_status" in identifiers.AP_SENSOR_KEYS
    assert "source_host" in identifiers.AP_SENSOR_KEYS


def test_stable_sensor_object_ids_use_hardware_identity() -> None:
    ap = models.RltechAp(
        mac="44:95:3B:B8:E0:70",
        sn="RLGM3BB8E070",
        alias="House66",
    )

    assert (
        identifiers.child_entity_object_id(ap.sn, "profile")
        == "rltech_ap_rlgm3bb8e070_profile"
    )
    assert (
        identifiers.controller_sensor_object_id("172.20.11.1", "last_boot")
        == "rltech_olt_172_20_11_1_last_boot"
    )
    assert (
        identifiers.lan_port_sensor_object_id(
            "172.20.11.1",
            "LANPON2",
            "rx_power",
        )
        == "rltech_olt_172_20_11_1_lanpon2_rx_power"
    )


def test_ap_hardware_id_does_not_use_dev_sn() -> None:
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0",
        dev_sn="RL2024090300001",
    )

    identities = identifiers.ChildDeviceIdentities("entry", [])
    assert identities.resolve(ap.sn, from_ap=True) is None


def test_child_identity_reuses_first_registry_identifier_after_restart() -> None:
    serial = "RLGM3BB8DCD0"
    ap_serial = "rlgm-3bb8dcd0"
    for first_serial, from_ap, expected in (
        (serial, False, serial),
        (ap_serial, True, ap_serial),
    ):
        identities = identifiers.ChildDeviceIdentities("entry", [])
        hardware_id = identities.resolve(first_serial, from_ap=from_ap)
        assert hardware_id == expected
        device_id = identifiers.child_device_identifier("entry", hardware_id)
        optical_id = identifiers.child_entity_unique_id("entry", hardware_id, "optical_rx_power")
        assert identities.resolve(ap_serial, from_ap=True) == hardware_id

        after_restart = identifiers.ChildDeviceIdentities("entry", [device_id])
        assert after_restart.resolve(serial) == hardware_id
        assert after_restart.resolve(ap_serial, from_ap=True) == hardware_id
        assert after_restart.resolve(serial, from_ap=True) == hardware_id
        assert identifiers.child_entity_unique_id(
            "entry", after_restart.resolve(ap_serial, from_ap=True), "optical_rx_power"
        ) == optical_id


def test_ambiguous_registry_serials_do_not_claim_a_new_identity() -> None:
    identities = identifiers.ChildDeviceIdentities(
        "entry", ["entry_ap_rlgm-3bb8dcd0", "entry_ap_RLGM-3BB8DCD0"],
    )
    assert identities.resolve("RLGM3BB8DCD0") is None
    assert identities.resolve("RLGM3BB8DCD0", from_ap=True) is None
    assert identities.resolve("RLGM-3BB8DCD0", from_ap=True) == "RLGM-3BB8DCD0"


def test_standalone_onu_conflicts_and_failed_source_keep_safe_owner() -> None:
    sn = "RLGM3BB8DCD0"
    now = datetime(2026, 8, 21, tzinfo=UTC)
    online = models.RltechApDetail(sn=sn, source_host="olt", onu_status="online")
    other = replace(online, source_host="slave")
    invalid = {"NOTAVAILABLE": [online], "000000000000": [online]}

    def merge(candidates, *, previous=None, hosts=("olt", "slave")):
        return api._merge_legacy_onu_readings(
            {}, candidates, previous, now=now, successful_hosts=set(hosts),
        )

    for status in ("online", "offline"):
        rows = [replace(row, onu_status=status) for row in (online, other)]
        first = merge({sn: rows, **invalid})
        assert set(first) == {sn}
        assert first == merge({sn: rows[::-1]})
        assert first[sn].onu_status == status
    discovered = merge({sn: [online, replace(other, onu_status="offline")]})
    assert discovered == {sn: replace(online, last_update=now)}
    previous = models.RltechData(onu_by_serial=discovered)
    assert merge({}, previous=previous, hosts=("slave",)) == discovered
    assert merge(
        {sn: [replace(other, onu_status="offline")]},
        previous=previous, hosts=("slave",),
    ) == discovered
    stale = replace(other, onu_status="offline", interface="0/1/2", reg_off_time=now)
    assert merge(
        {sn: [stale, replace(stale, interface="0/2/7")]},
        previous=previous, hosts=("slave",),
    ) == discovered
    assert merge({sn: [other]}, previous=previous, hosts=("slave",))[sn].source_host == "slave"
    for owner in (online, other):
        prior = models.RltechData(onu_by_serial={sn: owner})
        selected = merge({sn: [online, other]}, previous=prior)[sn]
        assert selected == replace(owner, last_update=now)
    assert not merge({}, previous=previous)


def test_two_onu_interfaces_on_same_olt_are_not_silently_overwritten() -> None:
    sn = "RLGM3BB8DCD0"
    details = api.parse_legacy_onu_mgmt(
        'R("0/1/2","RLGM-3BB8DCD0","","-1.8/-15.4","online","17","","0");'
        'R("0/2/7","RLGM3BB8DCD0","","-2.2/-19.4","online","17","","0");',
        source_host="olt",
    )
    now = datetime(2026, 8, 21, tzinfo=UTC)
    assert len(details[sn]) == 2
    tied = api._merge_legacy_onu_readings(
        {}, details, None, now=now, successful_hosts={"olt"},
    )
    old_interface, new_interface = details[sn]
    assert set(tied) == {sn}
    assert tied == api._merge_legacy_onu_readings(
        {}, {sn: [new_interface, old_interface]}, None, now=now, successful_hosts={"olt"},
    )
    for owner in details[sn]:
        prior = models.RltechData(onu_by_serial={sn: owner})
        assert api._merge_legacy_onu_readings(
            {}, details, prior, now=now, successful_hosts={"olt"},
        )[sn].interface == owner.interface
    readings = api._merge_legacy_onu_readings(
        {}, {sn: [replace(old_interface, onu_status="offline"), new_interface]},
        None, now=now, successful_hosts={"olt"},
    )
    assert readings[sn].interface == "0/2/7"
    assert readings[sn].optical_rx_power == -19.4


def test_port80_pagination_retains_conflicting_observations_but_dedupes_same_interface():
    sn = "RLGM3BB8DCD0"
    first = 'R("0/1/2","RLGM-3BB8DCD0","","-1.8/-15.4","online","17","","0");'
    second = 'R("0/1/2","RLGM3BB8DCD0","","-1.8/-16.4","online","17","","0");'
    conflict = 'R("0/2/7","RLGM3BB8DCD0","","-2.2/-19.4","online","17","","0");'
    client = api.RltechClient("http://olt:8080", "u", "p")

    async def replay(pages):
        pending = iter(pages)

        async def fetch_html(*_args):
            return next(pending)

        client.legacy_fetch_html = fetch_html
        observations = await client._fetch_legacy_onu_details(None, "http://olt", 1)
        return api._merge_legacy_onu_readings(
            {}, observations, None, now=datetime(2026, 8, 21, tzinfo=UTC),
            successful_hosts={"olt"},
        )

    assert asyncio.run(replay([first, second, ""]))[sn].optical_rx_power == -16.4
    selected = asyncio.run(replay([first, second + conflict, ""]))
    assert set(selected) == {sn}
    assert selected == asyncio.run(replay([conflict, first, second, ""]))


@pytest.mark.parametrize("startup", ["running", "restart", "restart_80_first"])
@pytest.mark.parametrize("reverse_pages", [False, True])
def test_moved_ap_power_loss_uses_latest_offline_registration(startup, reverse_pages):
    """An old PON registration must not freeze a moved AP's optical readings."""
    sn = "RLGMFE1A66B0"
    ap = models.RltechAp(mac="E0:21:FE:1A:66:B0", sn=sn, online=False)
    now = datetime(2026, 12, 25, 19, 16, 56, tzinfo=UTC)
    previous = None
    if startup == "running":
        previous = models.RltechData(
            aps={ap.mac: replace(ap, online=True)},
            onu_by_serial={sn: models.RltechApDetail(
                sn=sn, source_host="olt", interface="0/1/14", onu_status="online",
                last_update=datetime(2026, 12, 25, 18, 38, 17, tzinfo=UTC),
                optical_rx_power=-16.51, optical_tx_power=2.41,
            )},
        )
    pages = [
        'R("0/1/14","RLGM-FE1A66B0","Fri Dec 25 18:39:14 2026","N/A","offline","0","","3");',
        'R("0/2/15","RLGM-FE1A66B0","Sat Dec 12 13:37:11 2026","N/A","offline","0","","3");',
    ]
    if reverse_pages:
        pages.reverse()
    client = api.RltechClient("http://olt:8080", "u", "p", legacy_base_urls=["http://olt"])

    async def fetch_html(*args):
        return pages.pop(0) if pages else ""

    client.legacy_fetch_html = fetch_html
    observations = asyncio.run(client._fetch_legacy_onu_details(None, "http://olt", 1))
    if startup == "restart_80_first":
        initial = api._merge_legacy_onu_readings(
            {}, observations, None, now=now, successful_hosts={"olt"},
        )
        previous = models.RltechData(onu_by_serial=initial)
        [onu] = ap_inventory.ap_rows(previous)
        assert onu["hardware_id"] == sn
        assert onu["interface"] == "0/1/14"
        assert onu["onu_status"] == "offline"
        now += timedelta(minutes=1)
    readings = api._merge_legacy_onu_readings(
        {ap.mac: ap}, observations, previous, now=now, successful_hosts={"olt"},
    )
    assert set(readings) == {sn}
    assert readings[sn].last_update == now
    assert readings[sn].reg_off_time == datetime(2026, 12, 25, 18, 39, 14, tzinfo=UTC)
    data = models.RltechData(aps={ap.mac: ap}, onu_by_serial=readings)
    data = ap_inventory.update_ap_reachability(data, now=now, scan_interval=60)
    [row] = ap_inventory.ap_rows(data)
    assert row["hardware_id"] == sn
    assert row["state"] == row["onu_status"] == "offline"
    assert row["last_down_cause"] == "dying_gasp"
    assert row["interface"] == "0/1/14"
    assert row["optical_rx_power"] is row["optical_tx_power"] is None


@pytest.mark.parametrize("status", ["online", "offline"])
def test_duplicate_onu_across_olts_prefers_online_then_latest_time(status):
    sn = "RLGMFE1A66B0"
    now = datetime(2026, 12, 25, 19, tzinfo=UTC)
    old = models.RltechApDetail(
        sn=sn, source_host="olt", interface="0/1/14", onu_status=status,
        reg_off_time=now - timedelta(days=13),
    )
    new = replace(old, source_host="slave", reg_off_time=now - timedelta(minutes=5))
    previous = models.RltechData(onu_by_serial={sn: old})

    def merge(rows):
        return api._merge_legacy_onu_readings(
            {}, {sn: rows}, previous, now=now, successful_hosts={"olt", "slave"},
        )[sn]

    for older in (old, replace(old, reg_off_time=None)):
        assert merge([new, older]) == merge([older, new]) == replace(new, last_update=now)
    tied = replace(new, reg_off_time=old.reg_off_time)
    assert merge([tied, old]) == replace(old, last_update=now)
    online = replace(old, onu_status="online")
    assert merge([online, replace(new, onu_status="offline")]) == replace(online, last_update=now)


def test_ap_serial_binding_survives_mac_changes_and_rejects_ambiguous_claims() -> None:
    original = models.RltechAp(mac="44:95:3B:B8:DC:D0", sn="RLGM3BB8DCD0")
    moved = replace(original, mac="44:95:3B:B8:DC:D1", sn="rlgm-3bb8dcd0")
    replacement = replace(original, sn="RLGM3BB8DCD2")
    serial = original.sn
    identities = identifiers.ChildDeviceIdentities("entry", [])
    assert identities.managed_aps({original.mac: original}) == {serial: original}
    assert not identities.managed_aps({original.mac: original, moved.mac: moved})
    data = models.RltechData(
        aps={original.mac: original, moved.mac: moved},
        onu_by_serial={serial: models.RltechApDetail(sn=serial, onu_status="online")},
    )
    [row] = ap_inventory.ap_rows(data)
    assert row["alias"] == f"ONU {serial}"
    assert row["online"] is None
    assert mqtt.mqtt_status_ap_mac(data, None, serial) is None
    assert identities.managed_aps({moved.mac: moved, replacement.mac: replacement}) == {
        serial: moved, replacement.sn: replacement,
    }


def test_duplicate_ap_mac_with_different_serials_has_no_ap_binding() -> None:
    mac = "44953BB8DCD0"
    rows = [{"Mac": mac, "SN": sn} for sn in ("RLGM3BB8DCD0", "RLGM3BB8DCD2")]
    for ordered in (rows, rows[::-1]):
        assert not api._normalize_ap_payloads([payload(ordered)])


def test_reassigned_mac_cannot_inherit_old_ap_health_ip_or_mqtt_status() -> None:
    mac = "44:95:3B:B8:DC:D0"
    old = models.RltechAp(mac=mac, sn="RLGM3BB8DCD0", ip="192.0.2.53", online=True)
    new = replace(old, sn="RLGM3BB8DCD2", ip=None, online=False)
    previous = models.RltechData(
        aps={mac: old}, ap_details={mac: models.RltechApDetail(cpu_usage=5)},
    )
    now = datetime(2026, 8, 21, tzinfo=UTC)
    data = api.normalize_snapshot(
        [payload([{"Mac": mac, "SN": new.sn, "Status": "0"}])], [],
        olt_html=None, previous=previous, now=now,
    )
    assert not data.ap_details
    protected = {mac: {"online", "ip"}}
    merged = mqtt.preserve_live_overlay(previous, data, previous, live_ap_fields=protected)
    assert merged.aps[mac] == new
    assert not merged.ap_details
    assert mqtt.merge_ap_status_update(
        merged, mqtt.MqttApStatusUpdate(online=True, mac=mac, sn=old.sn, ip=old.ip),
    ) is merged
    assert mqtt.merge_ap_health_update(
        merged, mqtt.MqttApHealthUpdate(mac=mac, pon_sn=old.sn, cpu_usage=5), now=now,
    ) is merged
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    tracker.observe_http_inventory(previous.aps, now=now)
    tracker.observe_http_inventory(data.aps, now=now, protected_fields=protected)
    assert tracker.apply(data).aps[mac].ip is None


def test_ap_mac_change_releases_old_ip_claim_for_the_same_serial() -> None:
    now = datetime(2026, 8, 21, tzinfo=UTC)
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:D0", sn="RLGM3BB8DCD0", ip="192.0.2.53", online=True,
    )
    moved = replace(ap, mac="44:95:3B:B8:DC:D1", sn="rlgm-3bb8dcd0")
    tracker = ap_ip_ownership.ApIpOwnershipTracker()
    tracker.observe_http_inventory({ap.mac: ap}, now=now)
    tracker.observe_http_inventory({moved.mac: moved}, now=now + timedelta(seconds=60))
    assert tracker.claim_for(ap.mac) is None
    assert not tracker.conflicts
    assert tracker.apply(models.RltechData(aps={moved.mac: moved})).aps[moved.mac].ip == ap.ip


async def _replay_onu_then_ap():
    """Fetch a standalone ONU, then the same serial from both ports."""
    sn = "RLGM3BB8DCD0"
    ap_page = [{"SN": "rlgm-3bb8dcd0", "Mac": "44953BB8DCD0", "Status": "1",
                "Alias": "Promoted AP", "IP": "192.0.2.53"}]

    class ReplayClient(api.RltechClient):
        ap_visible = False

        async def login(self, session):
            if not self.ap_visible:
                raise api.AccountBusyError("fixture: port 8080 still starting")

        async def logout(self, session):
            pass

        async def fetch_ap_page(self, session, *, page, page_size):
            return payload(ap_page)

        async def _fetch_legacy_source(self, session, base_url, **kwargs):
            rows = {}
            if base_url == "http://slave":
                rows = api.parse_legacy_onu_mgmt(
                    'R("0/1/2","RLGM-3BB8DCD0","","-1.8/-15.4","online","17","","0");',
                    source_host="slave",
                )
            return models.RltechOltStatus(), {}, {}, rows

    client = ReplayClient(
        "http://olt:8080", "u", "p", legacy_base_urls=["http://olt", "http://slave"],
    )
    first = await client.fetch_snapshot(None, include_station_inventory=False)
    client.ap_visible = True
    second = await client.fetch_snapshot(None, previous=first, include_station_inventory=False)
    assert set(first.onu_by_serial) == set(second.onu_by_serial) == {sn}
    return first, second


def test_onu_row_becomes_ap_row_when_inventory_catches_up() -> None:
    first, second = asyncio.run(_replay_onu_then_ap())
    assert not first.aps
    assert first.last_success_8080 is None
    [standalone] = ap_inventory.ap_rows(first)
    [managed] = ap_inventory.ap_rows(second)
    assert standalone["alias"] == "ONU RLGM3BB8DCD0"
    assert standalone["online"] is None
    assert managed["alias"] == "Promoted AP"
    assert managed["online"] is True
    assert standalone["onu_status"] == managed["onu_status"] == "online"
    assert standalone["optical_rx_power"] == managed["optical_rx_power"] == -15.4
    assert standalone["source_host"] == managed["source_host"] == "slave"
    assert not second.onu_only_serials()


def test_known_ap_row_uses_saved_label_until_inventory_catches_up() -> None:
    first, second = asyncio.run(_replay_onu_then_ap())
    registry_info = {
        "device_id": "original-device",
        "saved_ap_label": "House53",
        "entities": {"optical_rx_power": "sensor.original_rx"},
    }
    [pending] = ap_inventory.ap_rows(first, {"RLGM3BB8DCD0": registry_info})
    [live] = ap_inventory.ap_rows(second, {"44:95:3B:B8:DC:D0": registry_info})

    assert pending["alias"] == "House53"
    assert pending["onu_status"] == "online"
    assert pending["online"] is None
    assert pending.get("ip") is None
    assert live["alias"] == "Promoted AP"
    assert pending["device_id"] == live["device_id"] == "original-device"
    assert pending["entities"] == live["entities"] == registry_info["entities"]


def test_normalize_snapshot_preserves_ap_details() -> None:
    now = datetime(2026, 8, 20, tzinfo=UTC)
    detail = models.RltechApDetail(
        mac="44:95:3B:B8:DC:E0",
        optical_rx_power=-15.34,
        last_update=now,
    )

    data = api.normalize_snapshot(
        [
            payload(
                [
                    {
                        "Mac": "44953BB8DCE0",
                        "SN": "RLGM3BB8DCE0",
                    }
                ]
            )
        ],
        [payload([])],
        olt_html=None,
        now=now,
        ap_details={"44:95:3B:B8:DC:E0": detail},
    )

    assert data.ap_details["44:95:3B:B8:DC:E0"].optical_rx_power == -15.34


def test_parse_legacy_port80_pages() -> None:
    now = datetime(2026, 8, 21, 10, 0, 0, tzinfo=UTC)
    status = api.parse_legacy_runinfo(
        """
        function X(ProName,VerInfo,SnmpOid,BuatRate,ManuInfo,SupRFC,CopyInfo,MACAddr,RunTime,CPURatio,MemRatio,Sn)
        X('RH8002GR','V5.0.1-51675','','','','','','44:95:3B:B9:D3:F0','19 Days 18 Hour 44 Min 43 Sec','8','20','RL2024092600019');
        """,
        now=now,
    )
    lan_ports = api.parse_legacy_lan_ports(
        """
        <script>showPortInfo('LAN-1','1','Full','1000M','10228557175','9786317129');showPortInfo('LANPON1','1','Full','2500M','18446744072608318560','420643402');</script>
        """
    )
    lanpon_ports = api.parse_legacy_lanpon_ports(
        """
        <script>showLANPonInfo('LANPON1','disable','enable','enable','up','2.73 dBm','-20.48','49.83 ℃','3.08 mA','38.56 V');</script>
        """
    )
    onu_rows = api.parse_legacy_onu_mgmt(
        """
        R( "0/1/2","RLGM-3BB8DCE0","Fri Aug 21 06:12:26 2026"," -1.79/-15.46","online","17","","0");
        """,
        source_host="172.20.11.1",
    )

    assert status.gateway_type == "RH8002GR"
    assert status.cpu_usage == 8
    assert status.memory_usage == 20
    assert status.serial_number == "RL2024092600019"
    assert status.last_boot == datetime(2026, 8, 1, 15, 15, 17, tzinfo=UTC)
    assert lan_ports[1].status == "connected"
    assert lan_ports[5].label == "LANPON1"
    assert lan_ports[5].rate == "2500M"
    assert lanpon_ports[1].status == "up"
    assert lanpon_ports[1].tx_power == 2.73
    assert lanpon_ports[1].rx_power == -20.48
    assert lanpon_ports[1].temperature == 49.83
    assert lanpon_ports[1].voltage == 3.08
    assert lanpon_ports[1].current == 38.56
    [onu] = onu_rows["RLGM3BB8DCE0"]
    assert onu.optical_tx_power == -1.79
    assert onu.optical_rx_power == -15.46
    assert onu.reg_off_time == datetime(
        2026, 8, 21, 6, 12, 26, tzinfo=UTC
    )
    assert onu.last_down_cause == "none"
    assert onu.source_host == "172.20.11.1"


def test_last_down_cause_is_normalized_for_automations() -> None:
    assert models.normalize_last_down_cause("2") == "pon_los"
    assert models.normalize_last_down_cause("3") == "dying_gasp"
    assert models.normalize_last_down_cause("FiberBroken") == "fiber_broken"
    assert models.normalize_last_down_cause("Dying-gasp") == "dying_gasp"
    assert models.normalize_last_down_cause("99") == "unknown"


def test_offline_ap_row_hides_mqtt_health_but_shows_port80_connectivity() -> None:
    ap = models.RltechAp(mac="44:95:3B:B8:DC:E0", online=False)
    detail = models.RltechApDetail(
        optical_rx_power=-15.46,
        optical_tx_power=-1.79,
        cpu_usage=3,
        cpu_temperature=65,
        memory_usage=30,
        flash_usage=86,
        last_boot=datetime(2026, 8, 20, tzinfo=UTC),
        reg_off_time=datetime(2026, 8, 21, tzinfo=UTC),
        last_down_cause="dying_gasp",
        onu_status="online",
        source_host="172.20.11.1",
    )

    row = ap_inventory.ap_to_row(ap, detail=detail)

    for key in models.MQTT_AP_HEALTH_KEYS:
        assert row[key] is None
    assert row["optical_rx_power"] == -15.46
    assert row["optical_tx_power"] == -1.79
    assert row["onu_status"] == "online"
    assert row["reg_off_time"] == "2026-08-21T00:00:00+00:00"
    assert row["last_down_cause"] == "dying_gasp"
    assert row["source_host"] == "172.20.11.1"


def test_legacy_onu_details_are_stored_by_normalized_ap_serial() -> None:
    now = datetime(2026, 8, 21, 10, 0, 0, tzinfo=UTC)
    last_boot = datetime(2026, 8, 21, 8, 0, 0, tzinfo=UTC)
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:E0",
        sn="rlgm-3bb8dce0",
        alias="House11_Office",
        online=False,
    )
    details = {
        "RLGM3BB8DCE0": models.RltechApDetail(
            sn="RLGM3BB8DCE0",
            optical_tx_power=-1.79,
            optical_rx_power=-15.46,
            onu_status="online",
            reg_off_time=datetime(2026, 8, 21, 6, 12, 26, tzinfo=UTC),
        )
    }
    previous = models.RltechData(
        aps={ap.mac: ap},
        ap_details={
            ap.mac: models.RltechApDetail(
                mac=ap.mac,
                sys_duration=7200,
                last_boot=last_boot,
                cpu_usage=8,
                cpu_temperature=66,
                memory_usage=30,
                flash_usage=86,
            )
        },
    )

    onu_by_serial = api._merge_legacy_onu_readings(
        {ap.mac: ap}, {sn: [detail] for sn, detail in details.items()}, previous,
        now=now, successful_hosts={"olt"},
    )
    data = replace(previous, onu_by_serial=onu_by_serial)

    assert set(onu_by_serial) == {"RLGM3BB8DCE0"}
    onu = data.onu_for_ap(ap)
    assert onu is onu_by_serial["RLGM3BB8DCE0"]
    assert onu.mac is None
    assert onu.onu_status == "online"
    assert onu.optical_rx_power == -15.46
    assert onu.last_update == now
    assert onu.cpu_usage is None
    detail = data.ap_detail(ap)
    assert detail.optical_rx_power == -15.46
    assert detail.sys_duration == 7200
    assert detail.last_boot == last_boot
    assert detail.cpu_usage == 8
    assert detail.cpu_temperature == 66
    assert detail.memory_usage == 30
    assert detail.flash_usage == 86
    [row] = ap_inventory.ap_rows(data)
    assert row["alias"] == "House11_Office"
    assert row["online"] is False
    assert row["onu_status"] == "online"
    assert row["optical_rx_power"] == -15.46
    assert row["cpu_usage"] is None
    assert data.onu_for_ap(replace(ap, mac="44:95:3B:B8:DC:E1")) is onu
    assert data.onu_for_ap(replace(ap, sn="RLGM3BB8FFFF")) is None


def test_normalize_snapshot_preserves_ap_details_when_no_details_polled() -> None:
    previous = models.RltechData(
        aps={
            "44:95:3B:B8:DC:E0": models.RltechAp(
                mac="44:95:3B:B8:DC:E0",
                sn="RLGM3BB8DCE0",
            )
        },
        ap_details={
            "44:95:3B:B8:DC:E0": models.RltechApDetail(
                mac="44:95:3B:B8:DC:E0",
                cpu_usage=8,
            )
        },
    )

    data = api.normalize_snapshot(
        [
            payload(
                [
                    {
                        "Mac": "44953BB8DCE0",
                        "SN": "RLGM3BB8DCE0",
                    }
                ]
            )
        ],
        [],
        olt_html=None,
        previous=previous,
        ap_details=None,
    )

    assert data.ap_details["44:95:3B:B8:DC:E0"].cpu_usage == 8


def test_legacy_sources_are_preserved_per_olt() -> None:
    data = models.RltechData(
        legacy_sources={
            "172.20.11.1": models.RltechLegacyOltSource(
                host="172.20.11.1",
                base_url="http://172.20.11.1",
                olt_status=models.RltechOltStatus(cpu_usage=8),
                lan_ports={1: models.RltechLanPort(port=1, status="connected")},
                lanpon_ports={1: models.RltechLanPonPort(ponid=1, status="up")},
            ),
            "172.20.11.2": models.RltechLegacyOltSource(
                host="172.20.11.2",
                base_url="http://172.20.11.2",
                olt_status=models.RltechOltStatus(cpu_usage=6),
                lan_ports={1: models.RltechLanPort(port=1, status="connected")},
                lanpon_ports={2: models.RltechLanPonPort(ponid=2, status="up")},
            ),
        }
    )

    assert data.legacy_sources["172.20.11.1"].olt_status.cpu_usage == 8
    assert data.legacy_sources["172.20.11.2"].olt_status.cpu_usage == 6
    assert data.legacy_sources["172.20.11.2"].lanpon_ports[2].status == "up"


def test_legacy_source_boot_time_is_stabilized_per_host() -> None:
    async def run() -> None:
        now = datetime.now(UTC)
        previous_boot = now - timedelta(days=19, hours=18, minutes=44, seconds=42)
        previous = models.RltechData(
            legacy_sources={
                "slave": models.RltechLegacyOltSource(
                    host="slave",
                    base_url="http://slave",
                    olt_status=models.RltechOltStatus(last_boot=previous_boot),
                )
            }
        )
        client = api.RltechClient(
            "http://olt:8080",
            "u",
            "p",
            legacy_base_urls=["http://slave"],
        )

        async def fetch_source(*_args, **_kwargs):
            return (
                models.RltechOltStatus(last_boot=previous_boot + timedelta(seconds=1)),
                {},
                {},
                {},
            )

        client._fetch_legacy_source = fetch_source
        _, _, _, _, sources = await client._fetch_legacy_snapshot(
            object(), {}, previous, now=now
        )
        assert sources["slave"].olt_status.last_boot == previous_boot

        reboot_time = previous_boot + timedelta(minutes=10)

        async def fetch_rebooted_source(*_args, **_kwargs):
            return (
                models.RltechOltStatus(last_boot=reboot_time),
                {},
                {},
                {},
            )

        client._fetch_legacy_source = fetch_rebooted_source
        _, _, _, _, rebooted_sources = await client._fetch_legacy_snapshot(
            object(), {}, previous, now=now
        )
        assert rebooted_sources["slave"].olt_status.last_boot == reboot_time

    asyncio.run(run())


def test_ap_detail_due_respects_interval() -> None:
    client = api.RltechClient("http://example.invalid", "u", "p")
    now = datetime(2026, 8, 20, 1, 0, tzinfo=UTC)
    ap = models.RltechAp(
        mac="44:95:3B:B8:DC:E0",
        sn="RLGM3BB8DCE0",
    )
    fresh = models.RltechData(
        aps={ap.mac: ap},
        ap_details={
            ap.mac: models.RltechApDetail(
                mac=ap.mac,
                last_update=now - timedelta(seconds=599),
            )
        },
    )
    stale = models.RltechData(
        aps={ap.mac: ap},
        ap_details={
            ap.mac: models.RltechApDetail(
                mac=ap.mac,
                last_update=now - timedelta(seconds=600),
            )
        },
    )

    assert client._ap_detail_due(
        {ap.mac: ap},
        fresh,
        now=now,
        scan_interval=60,
        detail_interval=600,
    ) == []
    assert client._ap_detail_due(
        {ap.mac: ap},
        stale,
        now=now,
        scan_interval=60,
        detail_interval=600,
    ) == [ap]


def test_ap_detail_due_covers_missing_details_without_starvation() -> None:
    client = api.RltechClient("http://example.invalid", "u", "p")
    start = datetime(2026, 8, 20, 1, 0, tzinfo=UTC)
    aps = {
        f"44:95:3B:B8:E0:{index:02X}": models.RltechAp(
            mac=f"44:95:3B:B8:E0:{index:02X}",
            sn=f"RLGM3BB8E0{index:02X}",
        )
        for index in range(29)
    }
    seen: set[str] = set()

    for offset in range(0, 600, 60):
        due = client._ap_detail_due(
            aps,
            None,
            now=start + timedelta(seconds=offset),
            scan_interval=60,
            detail_interval=600,
        )
        assert len(due) <= 3
        seen.update(ap.sn for ap in due if ap.sn)

    assert seen == {ap.sn for ap in aps.values()}


def test_parse_olt_status_optional_fields() -> None:
    status = api.parse_olt_status(
        """
        var phy_status = 'gpon_phy_up';
        var pon_mode = '1';
        this.LinkSta = '1';
        this.trafficstate = 'up';
        this.fecState = '1';
        this.PonSendPkt = '12';
        this.PonRecvPkt = '34';
        var ponuptime = "2026-08-20 01:00:00";
        var curtime = '2026-08-20 01:05:00';
        CpuUsage = '13';
        MemoryUsage = '44';
        FlashUsage = '55';
        CpuTemp = '48.5';
        CustomerSWVersion = 'V0.0.29';
        """
    )
    assert status.fec_state is True
    assert status.pon_tx_frames == 12
    assert status.pon_rx_frames == 34
    assert status.cpu_usage == 13
    assert status.software_version == "V0.0.29"


def test_parse_olt_status_table_rendered_browser_values() -> None:
    now = datetime(2026, 8, 20, 15, 0, 0, tzinfo=UTC)
    status = api.parse_olt_status(
        """
        var phy_status = 'down';
        var pon_mode = '3';
        this.LinkSta = 'N/A';
        this.trafficstate = 'down';
        this.fecState = 'N/A';
        this.PonSendPkt = '1063260816';
        this.PonRecvPkt = '1753625037';
        <TR><TD class="table_title">Manufacturer:</TD><TD>
        <SCRIPT>document.write('RLTech');</SCRIPT>&nbsp;</TD></TR>
        <TR><TD class="table_title">Device Type:</TD><TD>10GE&nbsp;</TD></TR>
        <TR><TD class="table_title">Gateway Type:</TD><TD>RH8002GR&nbsp;</TD></TR>
        <TR><TD class="table_title">Serial Number:</TD><TD>
        44953B-RL2024092600019&nbsp;</TD></TR>
        <TR><TD class="table_title">Hardware Version:</TD><TD>V0.1.0&nbsp;</TD></TR>
        <TR><TD class="table_title">Software Version:</TD><TD>V0.0.29&nbsp;</TD></TR>
        <TR><TD class="table_title">Run Time:</TD><TD>
        18 Days 20 Hour 37 Min 46 Sec&nbsp;</TD></TR>
        <TR><TD class="table_title">CPU Temperature:</TD><TD>63 ℃&nbsp;</TD></TR>
        <TR><TD class="table_title">WAN Link Up Time:</TD><TD>
        18 Days 20 Hour 37 Min 14 Sec&nbsp;</TD></TR>
        """,
        now=now,
    )
    assert status.manufacturer == "RLTech"
    assert status.device_type == "10GE"
    assert status.gateway_type == "RH8002GR"
    assert status.serial_number == "44953B-RL2024092600019"
    assert status.hardware_version == "V0.1.0"
    assert status.software_version == "V0.0.29"
    assert status.system_uptime == "18 Days 20 Hour 37 Min 46 Sec"
    assert status.wan_link_uptime == "18 Days 20 Hour 37 Min 14 Sec"
    assert status.last_boot == datetime(2026, 8, 1, 18, 22, 14, tzinfo=UTC)
    assert status.wan_link_up_since == datetime(2026, 8, 1, 18, 22, 46, tzinfo=UTC)
    assert status.cpu_temperature == 63
    assert status.current_time is None


def test_parse_olt_status_script_rendered_wan_link_uptime() -> None:
    now = datetime(2026, 8, 20, 15, 0, 0, tzinfo=UTC)
    status = api.parse_olt_status(
        """
        <TR>
          <TD class="table_title" width="20%">WAN Link Up Time:</TD>
          <TD>
            <script language=JavaScript type=text/javascript>
              function wanUpTime() {
                var curTime = '1708324';
                var WanUpTime = '32';
                var IsWanUp = '1';
                document.write('calculated by browser');
              }
              wanUpTime();
            </script>&nbsp;
          </TD>
        </TR>
        """,
        now=now,
    )

    assert status.wan_link_uptime == "19 Days 18 Hour 31 Min 32 Sec"
    assert status.wan_link_up_since == datetime(2026, 7, 31, 20, 28, 28, tzinfo=UTC)


def test_script_rendered_wan_link_timestamp_is_stabilized() -> None:
    previous = models.RltechData(
        olt_status=models.RltechOltStatus(
            wan_link_up_since=datetime(2026, 7, 31, 20, 28, 0, tzinfo=UTC),
        )
    )

    data = api.normalize_snapshot(
        [],
        [],
        olt_html="""
        <TR>
          <TD class="table_title" width="20%">WAN Link Up Time:</TD>
          <TD>
            <script language=JavaScript type=text/javascript>
              function wanUpTime() {
                var curTime = '1708324';
                var WanUpTime = '32';
                var IsWanUp = '1';
              }
              wanUpTime();
            </script>&nbsp;
          </TD>
        </TR>
        """,
        previous=previous,
        now=datetime(2026, 8, 20, 15, 0, 0, tzinfo=UTC),
    )

    assert data.olt_status.wan_link_up_since == datetime(
        2026, 7, 31, 20, 28, 0, tzinfo=UTC
    )


def test_olt_boot_timestamps_are_stabilized_across_small_uptime_drift() -> None:
    last_boot = datetime(2026, 8, 1, 14, 50, 0, tzinfo=UTC)
    wan_up_since = datetime(2026, 8, 1, 14, 51, 0, tzinfo=UTC)
    previous = models.RltechData(
        olt_status=models.RltechOltStatus(
            last_boot=last_boot,
            wan_link_up_since=wan_up_since,
        )
    )

    data = api.normalize_snapshot(
        [],
        [],
        olt_html="""
        <TR><TD class="table_title">Run Time:</TD><TD>10 Min 45 Sec&nbsp;</TD></TR>
        <TR><TD class="table_title">WAN Link Up Time:</TD><TD>9 Min 45 Sec&nbsp;</TD></TR>
        """,
        previous=previous,
        now=datetime(2026, 8, 1, 15, 0, 45, tzinfo=UTC),
    )

    assert data.olt_status.last_boot == last_boot
    assert data.olt_status.wan_link_up_since == wan_up_since

    rebooted = api.normalize_snapshot(
        [],
        [],
        olt_html="""
        <TR><TD class="table_title">Run Time:</TD><TD>3 Min&nbsp;</TD></TR>
        <TR><TD class="table_title">WAN Link Up Time:</TD><TD>2 Min&nbsp;</TD></TR>
        """,
        previous=previous,
        now=datetime(2026, 8, 1, 15, 10, 0, tzinfo=UTC),
    )

    assert rebooted.olt_status.last_boot == datetime(2026, 8, 1, 15, 7, 0, tzinfo=UTC)
    assert rebooted.olt_status.wan_link_up_since == datetime(2026, 8, 1, 15, 8, 0, tzinfo=UTC)


def test_parse_lan_and_lanpon_ports() -> None:
    html = """
    var lancntvalue = '{"data":[{"Port":"1", "LanState":"1", "TxBytes":"9643532541", "RxBytes":"9726199278", "Negoration":"1000M", "Mode":"Full"},{"Port":"2", "LanState":"0", "TxBytes":"0", "RxBytes":"0", "Negoration":"Down", "Mode":""},{"Port":"5", "LanState":"1", "TxBytes":"2095094151", "RxBytes":"18446744073115276764", "Negoration":"2500M", "Mode":"Full"}]}';
    Ethernet = [["0","Disabled","560097","4123","0","0","3096680","5897","0","0"],
    ["InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.2","Up","560097","4123","0","0","3096680","5897","0","0"],
    ["InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.3","Disabled","560362","4124","0","0","3096680","5897","0","0"],
    ["InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.4","Disabled","560362","4124","0","0","3096680","5897","0","0"],null]
    var ponport_info = '{ "list": [ { "ponid": 1, "fec": "disable", "active": "enable", "autoregister": "enable", "status": "up", "tx_power": "2.73", "rx_power": "-20.56", "temp": "53.59", "voltage": "3.08", "current": "44.39" }, { "ponid": 2, "fec": "disable", "active": "enable", "autoregister": "enable", "status": "up", "tx_power": "3.00", "rx_power": "-21.69", "temp": "52.26", "voltage": "3.08", "current": "40.92" } ] }';
    """

    lan_ports = api.parse_lan_ports(html)
    lanpon_ports = api.parse_lanpon_ports(html)

    assert lan_ports[1].status == "connected"
    assert lan_ports[1].connected is True
    assert lan_ports[1].rate == "1000M"
    assert lan_ports[1].mode == "Full-Duplex"
    assert lan_ports[2].status == "disconnected"
    assert lan_ports[5].label == "LANPON1"
    assert lan_ports[5].rate == "2500M"
    assert lanpon_ports[1].status == "up"
    assert lanpon_ports[1].rx_power == -20.56
    assert lanpon_ports[2].temperature == 52.26


def test_parse_lan_ports_falls_back_to_ethernet_array() -> None:
    lan_ports = api.parse_lan_ports(
        """
        Ethernet = [["InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.2","Up","1","2","3","4","5","6","7","8"],null]
        """
    )

    assert lan_ports[2].label == "LAN-2"
    assert lan_ports[2].status == "Up"
    assert lan_ports[2].connected is True
    assert lan_ports[2].tx_bytes == 1
    assert lan_ports[2].rx_packets == 6


def test_normalize_snapshot_includes_optional_lan_ports() -> None:
    data = api.normalize_snapshot(
        [payload([])],
        [payload([])],
        olt_html=None,
        user_html="""
        var lancntvalue = '{"data":[{"Port":"5", "LanState":"1", "TxBytes":"1", "RxBytes":"2", "Negoration":"2500M", "Mode":"Full"}]}';
        var ponport_info = '{ "list": [ { "ponid": 1, "status": "up" } ] }';
        """,
    )

    assert data.lan_ports[5].status == "connected"
    assert data.lan_ports[5].label == "LANPON1"
    assert data.lanpon_ports[1].status == "up"


def test_diagnostics_redaction_helper() -> None:
    diagnostics = load_module("diagnostics")
    result = diagnostics._redact(
        {
            "password": "secret",
            "username": "admin",
            "mqtt_password": "mqtt-secret",
            "mqtt_psk": "abcdef",
            "mqtt_psk_identity": "admin",
            "mqtt_host": "172.20.11.1",
            "base_url": "http://192.168.1.1",
            "nested": {"token": "abc", "ok": True, "mac": "aa:bb"},
        }
    )
    assert result["password"] == diagnostics.REDACTED
    assert result["username"] == diagnostics.REDACTED
    assert result["mqtt_password"] == diagnostics.REDACTED
    assert result["mqtt_psk"] == diagnostics.REDACTED
    assert result["mqtt_psk_identity"] == diagnostics.REDACTED
    assert result["mqtt_host"] == diagnostics.REDACTED
    assert result["base_url"] == diagnostics.REDACTED
    assert result["nested"]["token"] == diagnostics.REDACTED
    assert result["nested"]["mac"] == diagnostics.REDACTED
    assert result["nested"]["ok"] is True


def test_authentication_error_mapping() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        session = FakeSession([FakeResponse(200, json.dumps({"Privilege": "0"}))])
        try:
            await client.login(session)
        except api.AuthenticationError:
            return
        raise AssertionError("expected AuthenticationError")

    asyncio.run(run())


def test_account_busy_mapping() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        session = FakeSession([FakeResponse(200, json.dumps({"Logged": "1"}))])
        try:
            await client.login(session)
        except api.AccountBusyError:
            return
        raise AssertionError("expected AccountBusyError")

    asyncio.run(run())


def test_logout_after_success_and_failure_retains_token() -> None:
    async def run_success() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        session = FakeSession(
            [
                FakeResponse(200, json.dumps({"Logged": "0", "Privilege": "1", "Active": "1", "ecntToken": "tok"})),
                FakeResponse(200, html_payload("AP_manage", payload([]))),
                FakeResponse(200, html_payload("STA_manage", payload([]))),
                FakeResponse(200, "var phy_status = 'down';"),
                FakeResponse(200, ""),
                FakeResponse(200, ""),
            ]
        )
        await client.fetch_snapshot(session)
        assert client.token is None
        assert session.calls[-1][0] == "GET"
        assert session.calls[-1][1].endswith("/logout.cgi")

    async def run_failed_logout() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        session = FakeSession(
            [
                FakeResponse(200, json.dumps({"Logged": "0", "Privilege": "1", "Active": "1", "ecntToken": "tok"})),
                FakeResponse(500, ""),
            ]
        )
        await client.login(session)
        try:
            await client.logout(session)
        except api.UnexpectedResponse:
            assert client.token == "tok"
            return
        raise AssertionError("expected logout failure")

    asyncio.run(run_success())
    asyncio.run(run_failed_logout())


def test_fetch_snapshot_stale_token_cleanup_does_not_block_refresh() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        client.token = "stale"
        session = FakeSession(
            [
                FakeResponse(500, ""),
                FakeResponse(
                    200,
                    json.dumps(
                        {
                            "Logged": "0",
                            "Privilege": "1",
                            "Active": "1",
                            "ecntToken": "fresh",
                        }
                    ),
                ),
                FakeResponse(200, html_payload("AP_manage", payload([]))),
                FakeResponse(200, html_payload("STA_manage", payload([]))),
                FakeResponse(200, ""),
            ]
        )

        data = await client.fetch_snapshot(session, include_hardware_status=False)

        assert data.aps == {}
        assert data.stations == {}
        assert session.calls[0][0] == "GET"
        assert session.calls[0][1].endswith("/logout.cgi")
        assert session.calls[1][0] == "POST"
        assert session.calls[1][1].endswith("/check_auth.json")
        assert client.token is None

    asyncio.run(run())


def test_fetch_snapshot_final_logout_failure_returns_successful_data() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    json.dumps(
                        {
                            "Logged": "0",
                            "Privilege": "1",
                            "Active": "1",
                            "ecntToken": "tok",
                        }
                    ),
                ),
                FakeResponse(200, html_payload("AP_manage", payload([]))),
                FakeResponse(200, html_payload("STA_manage", payload([]))),
                FakeResponse(500, ""),
            ]
        )

        data = await client.fetch_snapshot(session, include_hardware_status=False)

        assert data.aps == {}
        assert data.stations == {}
        assert session.calls[-1][0] == "GET"
        assert session.calls[-1][1].endswith("/logout.cgi")
        assert client.token == "tok"

    asyncio.run(run())


def test_fetch_snapshot_uses_legacy_status_when_8080_is_busy() -> None:
    async def run() -> None:
        previous = models.RltechData(
            aps={
                "44:95:3B:B8:DC:E0": models.RltechAp(
                    mac="44:95:3B:B8:DC:E0",
                    sn="RLGM3BB8DCE0",
                    alias="House11_Office",
                    online=True,
                )
            },
            stations={
                "7C:45:D0:4C:18:40": models.RltechStation(
                    mac="7C:45:D0:4C:18:40",
                    reported_online=True,
                    home=True,
                    last_seen=datetime(2026, 8, 30, 11, 1, tzinfo=UTC),
                )
            },
            last_success=datetime(2026, 8, 30, 11, 1, tzinfo=UTC),
            last_success_8080=datetime(2026, 8, 30, 11, 1, tzinfo=UTC),
            last_success_80=datetime(2026, 8, 30, 11, 1, tzinfo=UTC),
        )
        client = api.RltechClient(
            "http://olt:8080",
            "u",
            "p",
            legacy_base_urls=["http://olt", "http://slave"],
            legacy_username="admin",
            legacy_password="admin",
        )
        session = FakeSession(
            [
                FakeResponse(200, json.dumps({"Logged": "1"})),
                FakeResponse(200, ""),
                FakeResponse(
                    200,
                    "X('RH8002GR','V5.0.1-51675','','','','','','44:95:3B:B9:D3:F0','19 Days 18 Hour 44 Min 43 Sec','8','20','RL2024092600019');",
                ),
                FakeResponse(200, "showPortInfo('LAN-1','1','Full','1000M','1','2');"),
                FakeResponse(200, "showLANPonInfo('LANPON1','disable','enable','enable','up','2.73 dBm','-20.48','49.83 ℃','3.08 mA','38.56 V');"),
                FakeResponse(200, ""),
                FakeResponse(200, ""),
                FakeResponse(200, ""),
                FakeResponse(
                    200,
                    "X('RH8002GR','V5.0.1-51675','','','','','','44:95:3B:B9:D3:F1','19 Days 18 Hour 44 Min 43 Sec','6','21','RL2024092600020');",
                ),
                FakeResponse(200, "showPortInfo('LAN-1','1','Full','1000M','3','4');"),
                FakeResponse(200, "showLANPonInfo('LANPON1','disable','enable','enable','up','2.90 dBm','-21.01','48.10 ℃','3.08 mA','37.00 V');"),
                FakeResponse(200, ""),
                FakeResponse(200, ""),
            ]
        )

        data = await client.fetch_snapshot(session, previous=previous)

        assert data.aps == previous.aps
        assert data.stations == previous.stations
        assert data.last_success == previous.last_success
        assert data.last_success_8080 == previous.last_success_8080
        assert data.last_success_80 is not None
        assert data.last_success_80 > previous.last_success_80
        assert data.olt_status.cpu_usage == 8
        assert data.legacy_sources["olt"].olt_status.cpu_usage == 8
        assert data.legacy_sources["olt"].last_success == data.last_success_80
        assert data.legacy_sources["slave"].olt_status.cpu_usage == 6
        assert data.legacy_sources["slave"].last_success == data.last_success_80
        assert data.lanpon_ports[1].temperature == 49.83
        assert session.calls[0][1].endswith("/check_auth.json")
        assert any("/runinfo.asp" in call[1] for call in session.calls)

    asyncio.run(run())


def test_station_fetch_failure_keeps_fresh_ap_inventory_and_previous_stations() -> None:
    mac = "44:95:3B:B8:DC:D0"
    sn = "RLGM3BB8DCD0"

    class StationFailureClient(api.RltechClient):
        logged_out = False

        async def login(self, session):
            pass

        async def logout(self, session):
            self.logged_out = True

        async def fetch_ap_page(self, session, *, page, page_size):
            return payload([{"Mac": mac, "SN": sn, "Alias": "House53", "Status": "1"}])

        async def fetch_station_page(self, session, *, page, page_size):
            raise TimeoutError("fixture: station request timed out")

    client = StationFailureClient("http://olt:8080", "user", "password")
    first = asyncio.run(client.fetch_snapshot(None, include_hardware_status=False))
    assert first.aps[mac].alias == "House53"
    assert first.stations == {}
    assert first.last_success_8080 is not None
    assert client.logged_out

    station_mac = "7C:45:D0:4C:18:40"
    previous = models.RltechData(
        stations={station_mac: models.RltechStation(
            mac=station_mac, reported_online=True, home=True,
            last_seen=first.last_success_8080,
        )},
        last_success_8080=first.last_success_8080 - timedelta(minutes=1),
    )
    data = asyncio.run(client.fetch_snapshot(
        None, previous=previous, include_hardware_status=False,
    ))
    assert data.aps[mac].alias == "House53"
    assert data.stations == previous.stations
    assert data.last_success_8080 > previous.last_success_8080


def test_fetch_snapshot_paginates_http_stations_in_the_same_session() -> None:
    client = api.RltechClient("http://olt:8080", "user", "password")
    rows = [{"Mac": f"0200000000{number:02X}"} for number in range(53)]
    session = FakeSession([
        FakeResponse(200, '{"Logged":"0","Privilege":"1","Active":"1","ecntToken":"tok"}'),
        FakeResponse(200, html_payload("AP_manage", payload([]))),
        FakeResponse(200, html_payload("STA_manage", payload(rows[:50], total=len(rows)))),
        FakeResponse(200, html_payload("STA_manage", payload(rows[50:], total=len(rows)))),
        FakeResponse(200, ""),
    ])

    data = asyncio.run(client.fetch_snapshot(session, include_hardware_status=False))

    assert set(data.stations) == {api.normalize_mac(row["Mac"]) for row in rows}
    assert [url.rsplit("/", 1)[-1] for _, url, _ in session.calls] == [
        "check_auth.json", "ap_online_list.asp", "ap_wlan_ac_client_list.asp",
        "ap_wlan_ac_client_list.asp", "logout.cgi",
    ]
    assert [dict(call[2]["data"])["pageidx_rows"] for call in session.calls[1:4]] == [
        "1,10000", "1,50", "2,50",
    ]
    assert client.token is None


def test_malformed_station_row_does_not_block_ap_or_port_80_updates() -> None:
    mac = "44:95:3B:B8:DC:D0"
    sn = "RLGM3BB8DCD0"
    station_mac = "7C:45:D0:4C:18:40"
    previous_time = datetime.now(UTC) - timedelta(minutes=1)
    previous = models.RltechData(
        aps={mac: models.RltechAp(mac=mac, sn=sn, alias="Old alias")},
        stations={
            station_mac: models.RltechStation(
                mac=station_mac, reported_online=True, home=True, last_seen=previous_time,
            ),
        },
        olt_status=models.RltechOltStatus(cpu_usage=3),
        onu_by_serial={
            sn: models.RltechApDetail(optical_rx_power=-18.0, source_host="olt"),
        },
        last_success_8080=previous_time,
        last_success_80=previous_time,
    )
    client = api.RltechClient(
        "http://olt:8080", "user", "password", legacy_base_urls=["http://olt"],
    )
    ap_rows = [{"Mac": mac, "SN": sn, "Alias": "House53", "Status": "1"}]
    station_rows = [{"Mac": station_mac}, None]
    session = FakeSession([
        FakeResponse(200, json.dumps({
            "Logged": "0", "Privilege": "1", "Active": "1", "ecntToken": "tok",
        })),
        FakeResponse(200, html_payload("AP_manage", payload(ap_rows))),
        FakeResponse(200, html_payload("STA_manage", payload(station_rows))),
        FakeResponse(200, ""),  # 8080 logout
        FakeResponse(200, ""),  # Port 80 login
        FakeResponse(
            200, "X('RH8002GR','V5.0.1','','','','','','44:95:3B:B9:D3:F0',"
            "'19 Days','8','20','RL2024092600019');",
        ),
        FakeResponse(200, ""),  # LAN status
        FakeResponse(200, ""),  # LANPON status
        FakeResponse(200, 'R("0/1/2","RLGM-3BB8DCD0","","-1.8/-15.4","online","17","","0");'),
        FakeResponse(200, ""),  # End of ONU pages
        FakeResponse(200, ""),  # Port 80 logout
    ])

    data = asyncio.run(client.fetch_snapshot(session, previous=previous))

    assert data.aps[mac].alias == "House53"
    assert data.aps[mac].online is True
    assert data.stations == previous.stations
    assert data.olt_status.cpu_usage == 8
    assert data.onu_by_serial[sn].optical_rx_power == -15.4
    assert data.last_success_8080 > previous_time
    assert data.last_success_80 > previous_time


def test_fetch_snapshot_uses_legacy_status_when_8080_authentication_fails() -> None:
    async def run() -> None:
        previous_time = datetime(2026, 8, 30, 11, 1, tzinfo=UTC)
        previous = models.RltechData(
            aps={
                "44:95:3B:B8:DC:E0": models.RltechAp(
                    mac="44:95:3B:B8:DC:E0",
                    sn="RLGM3BB8DCE0",
                )
            },
            last_success_8080=previous_time,
            last_success_80=previous_time,
        )
        client = api.RltechClient(
            "http://olt:8080",
            "bad-user",
            "bad-password",
            legacy_base_urls=["http://olt"],
        )

        async def failed_login(_session):
            raise api.AuthenticationError("invalid credentials")

        async def harmless_logout(_session):
            return None

        async def fetch_legacy(_session, _aps, _previous, *, now, **_kwargs):
            source = models.RltechLegacyOltSource(
                host="olt",
                base_url="http://olt",
                olt_status=models.RltechOltStatus(cpu_usage=9),
                last_success=now,
            )
            return source.olt_status, {}, {}, {}, {"olt": source}

        client.login = failed_login
        client.logout = harmless_logout
        client._fetch_legacy_snapshot = fetch_legacy

        data = await client.fetch_snapshot(object(), previous=previous)

        assert data.aps == previous.aps
        assert data.last_success_8080 == previous_time
        assert data.last_success_80 > previous_time
        assert data.olt_status.cpu_usage == 9

    asyncio.run(run())


def test_fetch_snapshot_does_not_replace_inventory_with_stale_legacy_cache() -> None:
    async def run() -> None:
        previous_time = datetime(2026, 8, 30, 11, 1, tzinfo=UTC)
        cached_source = models.RltechLegacyOltSource(
            host="olt",
            base_url="http://olt",
            olt_status=models.RltechOltStatus(cpu_usage=9),
            last_success=previous_time,
        )
        previous = models.RltechData(
            aps={
                "44:95:3B:B8:DC:E0": models.RltechAp(
                    mac="44:95:3B:B8:DC:E0",
                    sn="RLGM3BB8DCE0",
                )
            },
            stations={
                "7C:45:D0:4C:18:40": models.RltechStation(
                    mac="7C:45:D0:4C:18:40",
                    reported_online=True,
                    home=True,
                    last_seen=previous_time,
                )
            },
            olt_status=cached_source.olt_status,
            legacy_sources={"olt": cached_source},
            last_success_8080=previous_time,
            last_success_80=previous_time,
        )
        client = api.RltechClient(
            "http://olt:8080",
            "bad-user",
            "bad-password",
            legacy_base_urls=["http://olt"],
        )

        async def failed_login(_session):
            raise api.AuthenticationError("invalid credentials")

        async def harmless_logout(_session):
            return None

        async def stale_legacy(_session, _aps, _previous, **_kwargs):
            return (
                cached_source.olt_status,
                {},
                {},
                {},
                {"olt": cached_source},
            )

        client.login = failed_login
        client.logout = harmless_logout
        client._fetch_legacy_snapshot = stale_legacy

        try:
            await client.fetch_snapshot(object(), previous=previous)
        except api.AuthenticationError:
            return
        raise AssertionError("expected 8080 authentication failure")

    asyncio.run(run())


def test_last_success_80_tracks_configured_olt_not_slave_success() -> None:
    async def run() -> None:
        previous_time = datetime(2026, 8, 30, 11, 1, tzinfo=UTC)
        previous = models.RltechData(last_success_80=previous_time)
        client = api.RltechClient(
            "http://olt:8080",
            "u",
            "p",
            legacy_base_urls=["http://olt", "http://slave"],
        )

        async def fetch_legacy(_session, _aps, _previous, *, now, **_kwargs):
            master = models.RltechLegacyOltSource(
                host="olt",
                base_url="http://olt",
                last_success=previous_time,
            )
            slave = models.RltechLegacyOltSource(
                host="slave",
                base_url="http://slave",
                last_success=now,
            )
            return None, {}, {}, {}, {"olt": master, "slave": slave}

        client._fetch_legacy_snapshot = fetch_legacy
        data = await client.fetch_snapshot(
            object(),
            previous=previous,
            include_ap_inventory=False,
            include_station_inventory=False,
        )

        assert data.last_success_80 == previous_time
        assert data.legacy_sources["slave"].last_success > previous_time

    asyncio.run(run())


def test_fetch_snapshot_keeps_legacy_details_when_only_port80_fails() -> None:
    async def run() -> None:
        previous_time = datetime(2026, 8, 30, 11, 1, tzinfo=UTC)
        mac = "44:95:3B:B8:DC:E0"
        sn = "RLGM3BB8DCE0"
        previous_detail = models.RltechApDetail(
            sn=sn,
            optical_rx_power=-15.4,
            optical_tx_power=-1.8,
            source_host="olt",
        )
        previous_source = models.RltechLegacyOltSource(
            host="olt",
            base_url="http://olt",
            olt_status=models.RltechOltStatus(cpu_usage=9),
            last_success=previous_time,
        )
        previous = models.RltechData(
            aps={mac: models.RltechAp(mac=mac, sn=sn)},
            onu_by_serial={sn: previous_detail},
            legacy_sources={"olt": previous_source},
            last_success_80=previous_time,
        )
        client = api.RltechClient(
            "http://olt:8080",
            "u",
            "p",
            legacy_base_urls=["http://olt"],
        )
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    json.dumps(
                        {
                            "Logged": "0",
                            "Privilege": "1",
                            "Active": "1",
                            "ecntToken": "tok",
                        }
                    ),
                ),
                FakeResponse(
                    200,
                    html_payload(
                        "AP_manage",
                        payload(
                            [
                                {
                                    "Mac": "44953BB8DCE0",
                                    "SN": "RLGM3BB8DCE0",
                                    "Alias": "Updated alias",
                                    "Status": "1",
                                }
                            ]
                        ),
                    ),
                ),
                FakeResponse(200, html_payload("STA_manage", payload([]))),
                FakeResponse(200, ""),
            ]
        )

        async def failed_legacy_source(*_args, **_kwargs):
            raise api.LegacyAuthenticationError("port 80 login failed")

        client._fetch_legacy_source = failed_legacy_source

        data = await client.fetch_snapshot(session, previous=previous)

        assert data.aps[mac].alias == "Updated alias"
        assert data.aps[mac].online is True
        assert data.onu_for_ap(data.aps[mac]) == previous_detail
        assert not data.ap_details
        assert data.legacy_sources["olt"] == previous_source
        assert data.last_success_80 == previous_time

    asyncio.run(run())


async def _replay_serial_onu_poll_failures():
    """Poll 50 existing APs, then fail each interface independently."""
    ap_rows = [
        {
            "Mac": f"44953BB8E0{i:02X}",
            "SN": f"RLGM3BB8E0{i:02X}" if i % 2 else f"rlgm-3bb8e0{i:02x}",
            "Status": "1",
            "Alias": f"AP {i}",
        }
        for i in range(50)
    ]

    class ReplayClient(api.RltechClient):
        fail_8080 = False
        fail_80 = False
        optical_rx = -15.0

        async def login(self, session):
            if self.fail_8080:
                raise api.AccountBusyError("fixture: port 8080 busy")

        async def logout(self, session):
            pass

        async def fetch_ap_page(self, session, *, page, page_size):
            return payload(ap_rows)

        async def _fetch_legacy_source(self, session, base_url, **kwargs):
            if self.fail_80:
                raise api.LegacyAuthenticationError("fixture: port 80 login failed")
            host = base_url.removeprefix("http://")
            html = "\n".join(
                f'R("0/1/{i}","RLGM-3BB8E0{i:02X}","",'
                f'"-1.8/{self.optical_rx}","online","17","","0");'
                for i in range(0 if host == "olt" else 1, 51, 2)
            )
            readings = api.parse_legacy_onu_mgmt(html, source_host=host)
            return models.RltechOltStatus(), {}, {}, readings

    client = ReplayClient(
        "http://olt:8080", "u", "p", legacy_base_urls=["http://olt", "http://slave"],
    )
    healthy = await client.fetch_snapshot(None, include_station_inventory=False)
    client.fail_8080 = True
    client.optical_rx = -18.0
    failed_8080 = await client.fetch_snapshot(
        None, previous=healthy, include_station_inventory=False,
    )
    client.fail_8080 = False
    client.fail_80 = True
    ap_rows[0]["Alias"] = "Updated alias"
    failed_80 = await client.fetch_snapshot(
        None, previous=failed_8080, include_station_inventory=False,
    )
    return healthy, failed_8080, failed_80


def test_serial_onu_readings_keep_existing_ap_entity_ids_across_poll_failures() -> None:
    healthy, failed_8080, failed_80 = asyncio.run(_replay_serial_onu_poll_failures())

    for data, optical_rx in ((healthy, -15.0), (failed_8080, -18.0), (failed_80, -18.0)):
        assert len(data.aps) == 50
        assert len(data.onu_by_serial) == 51
        assert data.onu_only_serials() == {"RLGM3BB8E032"}
        assert not data.ap_details
        rows = {row.get("mac"): row for row in ap_inventory.ap_rows(data)}
        assert rows[None]["alias"] == "ONU RLGM3BB8E032"
        assert rows[None]["onu_status"] == "online"
        assert rows[None]["optical_rx_power"] == optical_rx
        for mac, ap in data.aps.items():
            expected_serial = healthy.aps[mac].sn
            for sensor in identifiers.AP_SENSOR_KEYS:
                assert identifiers.child_entity_unique_id("entry", ap.sn, sensor) == (
                    f"entry_ap_{expected_serial}_{sensor}"
                )
                assert identifiers.child_entity_object_id(ap.sn, sensor) == (
                    identifiers.child_entity_object_id(healthy.aps[mac].sn, sensor)
                )
            assert rows[mac]["optical_rx_power"] == optical_rx
            assert rows[mac]["optical_tx_power"] == -1.8
            source_host = "slave" if int(mac[-2:], 16) % 2 else "olt"
            assert rows[mac]["source_host"] == source_host
            assert rows[mac]["onu_status"] == "online"

    assert failed_8080.last_success_8080 == healthy.last_success_8080
    assert failed_80.last_success_80 == failed_8080.last_success_80
    assert failed_80.onu_by_serial == failed_8080.onu_by_serial
    assert failed_80.aps["44:95:3B:B8:E0:00"].alias == "Updated alias"


def test_fetch_snapshot_total_failure_does_not_mutate_previous_data() -> None:
    async def run() -> None:
        previous = models.RltechData(
            aps={
                "44:95:3B:B8:DC:E0": models.RltechAp(
                    mac="44:95:3B:B8:DC:E0",
                    sn="RLGM3BB8DCE0",
                    alias="House11_Office",
                    online=True,
                )
            },
            last_success=datetime(2026, 8, 30, 11, 1, tzinfo=UTC),
        )
        client = api.RltechClient(
            "http://olt:8080",
            "u",
            "p",
            legacy_base_urls=["http://olt"],
            legacy_username="admin",
            legacy_password="admin",
        )
        session = FakeSession(
            [
                FakeResponse(200, json.dumps({"Logged": "1"})),
                FakeResponse(500, ""),
            ]
        )

        try:
            await client.fetch_snapshot(session, previous=previous)
        except api.AccountBusyError:
            assert previous.aps["44:95:3B:B8:DC:E0"].online is True
            assert previous.aps["44:95:3B:B8:DC:E0"].alias == "House11_Office"
            assert previous.last_success == datetime(
                2026, 8, 30, 11, 1, tzinfo=UTC
            )
            return
        raise AssertionError("expected original 8080 error")

    asyncio.run(run())


def test_fetch_snapshot_can_skip_ap_and_station_pages() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        session = FakeSession(
            [
                FakeResponse(200, json.dumps({"Logged": "0", "Privilege": "1", "Active": "1", "ecntToken": "tok"})),
                FakeResponse(200, "CpuTemp = '40';"),
                FakeResponse(200, ""),
            ]
        )
        data = await client.fetch_snapshot(
            session,
            include_ap_inventory=False,
            include_station_inventory=False,
            include_hardware_status=False,
        )

        assert data.aps == {}
        assert data.stations == {}
        assert all("ap_online_list" not in call[1] for call in session.calls)
        assert all("ap_wlan_ac_client_list" not in call[1] for call in session.calls)

    asyncio.run(run())


def test_fetch_snapshot_preserves_stations_when_station_polling_is_skipped() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        station = models.RltechStation(
            mac="7C:45:D0:4C:17:59",
            reported_online=True,
            home=True,
            last_seen=datetime(2026, 8, 21, 12, 0, tzinfo=UTC),
        )
        previous = models.RltechData(stations={station.mac: station})
        session = FakeSession([])

        data = await client.fetch_snapshot(
            session,
            previous=previous,
            include_ap_inventory=False,
            include_station_inventory=False,
            include_hardware_status=False,
        )

        assert data.stations == previous.stations
        assert session.calls == []

    asyncio.run(run())


def test_fetch_snapshot_can_poll_aps_while_skipping_station_pages() -> None:
    async def run() -> None:
        client = api.RltechClient("http://olt", "u", "p")
        station = models.RltechStation(
            mac="7C:45:D0:4C:17:59",
            reported_online=True,
            home=True,
            last_seen=datetime(2026, 8, 21, 12, 0, tzinfo=UTC),
        )
        previous = models.RltechData(stations={station.mac: station})
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    json.dumps(
                        {
                            "Logged": "0",
                            "Privilege": "1",
                            "Active": "1",
                            "ecntToken": "tok",
                        }
                    ),
                ),
                FakeResponse(200, html_payload("AP_manage", payload([]))),
                FakeResponse(200, ""),
            ]
        )

        data = await client.fetch_snapshot(
            session,
            previous=previous,
            include_ap_inventory=True,
            include_station_inventory=False,
            include_hardware_status=False,
        )

        assert data.aps == {}
        assert data.stations == previous.stations
        assert any("ap_online_list" in call[1] for call in session.calls)
        assert all("ap_wlan_ac_client_list" not in call[1] for call in session.calls)

    asyncio.run(run())


def test_reboot_ap_uses_direct_ap_login_and_reset_form() -> None:
    async def run() -> None:
        client = api.RltechClient(
            "http://olt",
            "olt-user",
            "olt-pass",
            ap_username="ap-user",
            ap_password="ap-pass",
        )
        ap = models.RltechAp(mac="44:95:3B:B8:DC:D0", ip="172.20.11.24")
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    json.dumps(
                        {
                            "Logged": "0",
                            "Privilege": "1",
                            "Active": "1",
                            "ecntToken": "ap-token",
                        }
                    ),
                ),
                FakeResponse(200, ""),
            ]
        )

        await client.reboot_ap(session, ap)

        assert session.calls[0][1] == "http://172.20.11.24/cgi-bin/check_auth.json"
        assert session.calls[0][2]["data"][0:2] == [
            ("username", "ap-user"),
            ("password", "ap-pass"),
        ]
        assert session.calls[1][1] == "http://172.20.11.24/cgi-bin/mag-reset.asp"
        assert session.calls[1][2]["data"] == [
            ("rebootflag", "1"),
            ("restoreFlag", "1"),
            ("isCUCSupport", "0"),
        ]
        assert api.eboo_value(session.calls[1][2]["data"]) == "9b490b66"
        assert session.calls[1][2]["headers"]["Cookie"] == (
            "ecntToken=ap-token; EBOOVALUE="
            + api.eboo_value(session.calls[1][2]["data"])
        )
        assert all("logout" not in call[1] for call in session.calls)

    asyncio.run(run())


def html_payload(name: str, body: dict) -> str:
    return f"var {name} = '{json.dumps(body).replace('&', '&amp;')}';"


class FakeResponse:
    def __init__(self, status: int, body: str, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.body = body
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def text(self, **kwargs):
        return self.body

    async def read(self):
        return self.body.encode()


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)


class BackupResponse(FakeResponse):
    def __init__(self, body: bytes, headers=None) -> None:
        super().__init__(200, "", headers)
        self.content = self
        self._bytes = body

    async def iter_chunked(self, _size: int):
        yield self._bytes


class DummyDevice:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)
