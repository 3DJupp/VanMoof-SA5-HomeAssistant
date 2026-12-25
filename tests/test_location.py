"""Tests of the location sensor."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.vanmoof_sa5.const import CONF_LOCATION_NAMES, LOCATION_INTERVAL
from custom_components.vanmoof_sa5.location import SWITCH_SAMPLES, LocationTracker

from test_integration import NEIGHBOUR, NEW, OLD, air, entity, make_entry, setup  # noqa: F401

LIVING, STORAGE, CELLAR = "AA:00:00:00:00:01", "AA:00:00:00:00:02", "AA:00:00:00:00:03"
PLACES = {"a": "Living room", "b": "Cellar"}


def test_tracker_ignores_small_and_short_differences():
    tracker = LocationTracker()
    tracker.update({"a": -80, "b": -85}, PLACES)
    assert tracker.location == "Living room"
    for _ in range(20):
        tracker.update({"a": -80, "b": -78}, PLACES)
    assert tracker.location == "Living room"
    # One strong outlier
    tracker.update({"a": -80, "b": -50}, PLACES)
    tracker.update({"a": -80, "b": -90}, PLACES)
    assert tracker.location == "Living room"


def test_tracker_follows_the_bike():
    tracker = LocationTracker()
    tracker.update({"a": -60}, PLACES)
    for _ in range(10):
        tracker.update({"a": -90, "b": -60}, PLACES)
    assert tracker.location == "Cellar"


def test_tracker_needs_confirmation_when_the_old_scanner_falls_silent():
    tracker = LocationTracker()
    tracker.update({"a": -60}, PLACES)
    for _ in range(SWITCH_SAMPLES - 1):
        tracker.update({"b": -60}, PLACES)
        assert tracker.location == "Living room"
    tracker.update({"b": -60}, PLACES)
    assert tracker.location == "Cellar"


def test_tracker_combines_scanners_and_skips_unknown_ones():
    tracker = LocationTracker()
    places = {"a": "Garden", "c": "Garden", "b": "Cellar"}
    signals = tracker.update({"a": -90, "b": -80, "c": -70, "x": -30}, places)
    assert signals == {"Garden": -70, "Cellar": -80}
    assert tracker.location == "Garden"
    assert tracker.update({}, places) == {}
    assert tracker.location == "Garden"


@pytest.fixture
def scanners(hass):
    """Bluetooth scanners in three areas; one only via its parent device."""
    areas = ar.async_get(hass)
    devices = dr.async_get(hass)
    result = {}
    for source, name in ((LIVING, "Living room"), (STORAGE, "Storage"), (CELLAR, "Cellar")):
        area = result[name] = areas.async_create(name)
        entry = MockConfigEntry(domain="bluetooth", unique_id=source)
        entry.add_to_hass(hass)
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id, connections={(dr.CONNECTION_BLUETOOTH, source)}
        )
        if source != CELLAR:
            devices.async_update_device(device.id, area_id=area.id)
            continue
        proxy = MockConfigEntry(domain="esphome")
        proxy.add_to_hass(hass)
        parent = devices.async_get_or_create(
            config_entry_id=proxy.entry_id, identifiers={("esphome", "proxy")}
        )
        devices.async_update_device(parent.id, area_id=area.id)
        devices.async_update_device(device.id, via_device_id=parent.id)
    return result


async def sample(hass, times=1):
    for _ in range(times):
        sample.now = max(sample.now, dt_util.utcnow()) + timedelta(seconds=LOCATION_INTERVAL + 1)
        async_fire_time_changed(hass, sample.now)
        await hass.async_block_till_done()


sample.now = dt_util.utcnow()


async def test_location_follows_the_bike_and_a_new_address(hass, air, scanners):  # noqa: F811
    air.devices = {NEIGHBOUR: (-50, True), NEW: (-70, True)}
    air.own_address = NEW
    air.scanners = {
        # Neither the old address nor another VanMoof may count
        NEIGHBOUR: {STORAGE: -40},
        NEW: {LIVING: -70, CELLAR: -90},
    }
    coordinator = await setup(hass, make_entry(hass, address=OLD))
    location = entity(hass, "sensor", "location")
    state = hass.states.get(location)
    assert state.state == "Living room"
    assert state.attributes["signals"] == {"Living room": -70, "Cellar": -90}

    air.connections.clear()
    air.scanners[NEW] = {CELLAR: -60}
    await sample(hass, SWITCH_SAMPLES)
    assert hass.states.get(location).state == "Cellar"
    assert air.connections == []

    del air.devices[NEW]
    air.on_unavailable[NEW](air_info(NEW))
    await hass.async_block_till_done()
    assert hass.states.get(location).state == "unknown"
    assert hass.states.get(location).attributes["signals"] == {}

    # Back somewhere else: shown at once
    air.devices[NEW] = (-60, True)
    air.scanners[NEW] = {STORAGE: -60}
    air.advertise(NEW)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(location).state == "Storage"
    await coordinator.async_shutdown()


def air_info(address):
    from types import SimpleNamespace

    return SimpleNamespace(address=address)


async def test_own_names_from_the_options(hass, air, scanners):  # noqa: F811
    air.devices = {OLD: (-80, True)}
    air.own_address = OLD
    air.scanners = {OLD: {LIVING: -82, STORAGE: -85}}
    entry = make_entry(
        hass,
        options={
            "poll_interval": 1800,
            "unlock_code": "9876",
            CONF_LOCATION_NAMES: {scanners["Cellar"].id: "Old", "gone": "Attic"},
        },
    )
    await setup(hass, entry)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"poll_interval": 1800, "unlock_code": "9876"}
    )
    assert result["step_id"] == "locations"
    assert [str(key) for key in result["data_schema"].schema] == [
        "Cellar", "Living room", "Storage",
    ]
    from test_integration import cloud

    with cloud():
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"Living room": " Garden ", "Storage": "Garden"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_LOCATION_NAMES] == {
        scanners["Living room"].id: "Garden",
        scanners["Storage"].id: "Garden",
        "gone": "Attic",
    }
    assert entry.options["unlock_code"] == "9876"
    state = hass.states.get(entity(hass, "sensor", "location"))
    assert state.state == "Garden"
    assert state.attributes["signals"] == {"Garden": -82}


async def test_options_without_scanners_skip_the_names(hass, air):  # noqa: F811
    entry = make_entry(hass, options={CONF_LOCATION_NAMES: {"gone": "Attic"}})
    await setup(hass, entry)
    assert hass.states.get(entity(hass, "sensor", "location")).state == "unknown"
    result = await hass.config_entries.options.async_init(entry.entry_id)
    from test_integration import cloud

    with cloud():
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_LOCATION_NAMES] == {"gone": "Attic"}
