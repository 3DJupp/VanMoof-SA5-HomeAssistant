"""Tests of the integration inside a Home Assistant test instance."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.vanmoof_sa5 import ble as ble_module
from custom_components.vanmoof_sa5.api import (
    VanMoofApiClient,
    VanMoofApiError,
    VanMoofAuthError,
    VanMoofConnectionError,
    VanMoofLoginError,
)
from custom_components.vanmoof_sa5.ble import (
    CandidateBackoff,
    VanMoofBleConnectError,
    VanMoofBleRejectedError,
)
from custom_components.vanmoof_sa5.const import (
    CONF_ALLOW_REGION_CHANGE,
    DOMAIN,
    SERVICE_UUID,
)
from custom_components.vanmoof_sa5.coordinator import VanMoofDataUpdateCoordinator
from custom_components.vanmoof_sa5.models import BikeState

OLD = "4B:00:00:00:00:01"
NEW = "44:00:00:00:00:02"
NEIGHBOUR = "46:00:00:00:00:03"
BT = "homeassistant.components.bluetooth"


class FakeAir:
    """The Bluetooth devices Home Assistant currently hears."""

    def __init__(self) -> None:
        self.devices: dict[str, tuple[int, bool]] = {}
        self.own_address: str | None = None
        self.reachable = True
        self.connections: list[str] = []
        self.on_advertisement = None
        self.on_unavailable: dict = {}
        # Signal per scanner, by bike address
        self.scanners: dict[str, dict[str, int]] = {}

    def info(self, address):
        rssi, connectable = self.devices[address]
        return SimpleNamespace(
            address=address, name="VANMOOF", rssi=rssi, connectable=connectable,
            service_uuids=[SERVICE_UUID],
            device=SimpleNamespace(address=address, name="VANMOOF"),
        )

    def present(self, _hass, address, connectable=True):
        return address in self.devices and (not connectable or self.devices[address][1])

    def device(self, hass, address, connectable=True):
        return self.info(address).device if self.present(hass, address, connectable) else None

    def infos(self, _hass, connectable=True):
        return [self.info(a) for a, (_, c) in self.devices.items() if c or not connectable]

    def scanner_devices(self, _hass, address, connectable=True):
        return [
            SimpleNamespace(
                scanner=SimpleNamespace(source=source),
                advertisement=SimpleNamespace(rssi=rssi),
            )
            for source, rssi in self.scanners.get(address, {}).items()
        ]

    async def connect(self, _client, device, action):
        """Stand in for connecting, authenticating and running ``action``."""
        self.connections.append(device.address)
        if not self.reachable:
            raise VanMoofBleConnectError("no connection")
        if device.address != self.own_address:
            raise VanMoofBleRejectedError("rejected")
        return {24: 77, 161: 1, 1: 2, 97: 0}

    def advertise(self, address):
        self.on_advertisement(self.info(address), None)


@pytest.fixture
def air(hass, enable_custom_integrations):
    hass.config.components.add("bluetooth")
    fake = FakeAir()

    def register(_hass, callback, *_args):
        fake.on_advertisement = callback
        # Home Assistant replays what it already knows
        for address in fake.devices:
            fake.advertise(address)
        return lambda: None

    def track(_hass, callback, address, connectable=True):
        fake.on_unavailable[address] = callback
        return lambda: None

    async def with_connection(client, device, action):
        return await fake.connect(client, device, action)

    with (
        patch(f"{BT}.async_address_present", fake.present),
        patch(f"{BT}.async_ble_device_from_address", fake.device),
        patch(f"{BT}.async_discovered_service_info", fake.infos),
        patch(f"{BT}.async_register_callback", register),
        patch(f"{BT}.async_scanner_devices_by_address", fake.scanner_devices),
        patch(f"{BT}.async_track_unavailable", track),
        patch.object(ble_module.VanMoofBikeBleClient, "_async_with_connection", with_connection),
    ):
        yield fake


def make_entry(hass, *, address=OLD, expires_in=5 * 86400, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="a@example.com",
        data={
            "email": "a@example.com", "password": "old", "auth_token": None,
            "app_token": None, "refresh_token": None,
            "bikes": [{
                "unique_id": "F1", "name": "Bike", "frame_number": "F1", "bike_api_id": "1",
                "ble_profile": "ELECTRIFIED_2022", "model": "SA5", "certificate": "c",
                "certificate_expiry": int(time.time()) + expires_in,
                "private_key": "k", "public_key": "p", "ble_address": address,
            }],
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


def cloud(**kwargs):
    return patch.object(VanMoofApiClient, "async_initialize", AsyncMock(**kwargs))


async def setup(hass, entry, **kwargs):
    with cloud(**kwargs):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    return hass.data.get(DOMAIN, {}).get(entry.entry_id)


def entity(hass, domain, key):
    from homeassistant.helpers import entity_registry as er

    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"F1_{key}")


async def test_changed_address_is_found_and_saved(hass, air):
    """Regression: a bike with a new address stayed "away" forever."""
    air.devices = {NEIGHBOUR: (-60, True), NEW: (-85, True)}
    air.own_address = NEW
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    assert air.connections == [NEIGHBOUR, NEW]
    assert hass.states.get(entity(hass, "binary_sensor", "in_range")).state == "on"
    assert hass.states.get(entity(hass, "sensor", "battery")).state == "77"
    assert entry.data["bikes"][0]["ble_address"] == NEW
    assert NEW in air.on_unavailable

    # From now on only the known address is used
    air.connections.clear()
    await coordinator.async_refresh()
    assert air.connections == [NEW]


async def test_setup_does_not_wait_for_the_search(hass, air):
    air.devices = {NEIGHBOUR: (-60, True)}
    entry = make_entry(hass)
    with cloud(), patch.object(
        VanMoofDataUpdateCoordinator, "async_start_presence_tracking"
    ):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert air.connections == []


async def test_neighbours_are_not_retried(hass, air):
    air.devices = {NEIGHBOUR: (-60, True)}
    coordinator = await setup(hass, make_entry(hass))
    assert air.connections == [NEIGHBOUR]
    state = coordinator.data.states["F1"]
    assert (state.in_range, state.connection_state) == (False, "out_of_range")

    with patch.object(coordinator, "async_request_refresh", AsyncMock()) as refresh:
        air.advertise(NEIGHBOUR)
        await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_not_called()
    await coordinator.async_refresh()
    assert air.connections == [NEIGHBOUR]

    # The refresh button tries everything again
    await coordinator.async_manual_refresh()
    await hass.async_block_till_done()
    assert air.connections == [NEIGHBOUR, NEIGHBOUR]
    await coordinator.async_shutdown()


async def test_unknown_advertisement_triggers_search_only_when_useful(hass, air):
    coordinator = await setup(hass, make_entry(hass))
    with patch.object(coordinator, "async_request_refresh", AsyncMock()) as refresh:
        # Heard only by a scanner that cannot connect
        air.devices = {NEW: (-80, False)}
        air.advertise(NEW)
        await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_not_called()

        air.devices = {NEW: (-80, True)}
        air.advertise(NEW)
        await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_called_once()

        # Our bike is here, so the unknown one is not ours
        refresh.reset_mock()
        air.devices[OLD] = (-70, True)
        air.advertise(NEW)
        await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_not_called()


async def test_known_address_that_fails_does_not_try_neighbours(hass, air):
    air.devices = {OLD: (-70, True), NEIGHBOUR: (-60, True)}
    air.reachable = False
    coordinator = await setup(hass, make_entry(hass))
    assert air.connections == [OLD]
    state = coordinator.data.states["F1"]
    assert (state.in_range, state.connection_state) == (True, "unreachable")
    # Retry soon, but not forever
    assert coordinator.update_interval.total_seconds() == 300
    for _ in range(3):
        await coordinator.async_refresh()
    assert coordinator.update_interval.total_seconds() == 1800


async def test_values_survive_a_restart(hass, air):
    air.devices = {OLD: (-70, True)}
    air.own_address = OLD
    entry = make_entry(hass)
    await setup(hass, entry)
    seen = hass.states.get(entity(hass, "sensor", "last_seen")).state

    air.devices = {}
    await hass.config_entries.async_unload(entry.entry_id)
    await setup(hass, entry)
    assert hass.states.get(entity(hass, "sensor", "battery")).state == "77"
    assert hass.states.get(entity(hass, "sensor", "last_seen")).state == seen
    assert hass.states.get(entity(hass, "sensor", "connection_state")).state == "out_of_range"
    assert hass.states.get(entity(hass, "binary_sensor", "in_range")).state == "off"


async def test_setup_without_cloud(hass, air):
    air.devices = {OLD: (-70, True)}
    air.own_address = OLD
    entry = make_entry(hass)
    await setup(hass, entry, side_effect=VanMoofConnectionError("offline"))
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(entity(hass, "sensor", "battery")).state == "77"


async def test_setup_without_cloud_and_certificate_is_retried(hass, air):
    entry = make_entry(hass, expires_in=-10)
    await setup(hass, entry, side_effect=VanMoofConnectionError("offline"))
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_renewal_failure_keeps_a_valid_certificate(hass, air):
    air.devices = {OLD: (-70, True)}
    air.own_address = OLD
    entry = make_entry(hass, expires_in=3600)
    with patch.object(
        VanMoofApiClient, "_async_renew_certificates",
        AsyncMock(side_effect=VanMoofLoginError("no")),
    ):
        coordinator = await setup(hass, entry)
    assert coordinator.data.states["F1"].connection_state == "connected"
    assert any(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_reauth(hass, air):
    entry = make_entry(hass, expires_in=-10)
    await setup(hass, entry, side_effect=VanMoofLoginError("no"))
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flow = next(iter(entry.async_get_active_flows(hass, {SOURCE_REAUTH})))

    with cloud(side_effect=VanMoofLoginError("no")):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"password": "wrong"}
        )
    assert result["errors"] == {"base": "invalid_auth"}
    with cloud(), patch.object(VanMoofApiClient, "async_ensure_certificates", AsyncMock()):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"password": "new"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"
    assert entry.data["bikes"][0]["ble_address"] == OLD
    assert entry.state is ConfigEntryState.LOADED


async def test_region_needs_the_disclaimer(hass, air):
    from custom_components.vanmoof_sa5.select import SELECTS, VanMoofSelect

    air.devices = {OLD: (-70, True)}
    air.own_address = OLD
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    description = next(d for d in SELECTS if d.key == "region_select")
    assert description.entity_registry_enabled_default is False
    with patch.object(VanMoofDataUpdateCoordinator, "async_send_writes", AsyncMock()) as send:
        with pytest.raises(ServiceValidationError):
            await VanMoofSelect(coordinator, "F1", description).async_select_option("us")
        send.assert_not_called()

        flow = await hass.config_entries.options.async_init(entry.entry_id)
        with cloud():
            await hass.config_entries.options.async_configure(
                flow["flow_id"], {CONF_ALLOW_REGION_CHANGE: True}
            )
            await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await VanMoofSelect(coordinator, "F1", description).async_select_option("us")
        send.assert_called_once()


async def touch_unlock(hass, *, on=None, distance=None):
    """Use the touch unlock entities like a user does."""
    if distance is not None:
        await hass.services.async_call(
            "select", "select_option",
            {"entity_id": entity(hass, "select", "touch_unlock_distance"), "option": distance},
            blocking=True,
        )
    if on is not None:
        await hass.services.async_call(
            "switch", "turn_on" if on else "turn_off",
            {"entity_id": entity(hass, "switch", "touch_unlock")},
            blocking=True,
        )


def touch_unlock_states(hass):
    return (
        hass.states.get(entity(hass, "switch", "touch_unlock")).state,
        hass.states.get(entity(hass, "select", "touch_unlock_distance")).state,
    )


async def test_touch_unlock_is_unknown_until_set(hass, air):
    """Regression: the switch wrote a distance the user never picked."""
    await setup(hass, make_entry(hass))
    assert touch_unlock_states(hass) == ("unknown", "unknown")

    with patch.object(VanMoofDataUpdateCoordinator, "async_send_writes", AsyncMock()) as send:
        for on in (True, False):
            with pytest.raises(ServiceValidationError, match="distance"):
                await touch_unlock(hass, on=on)
        assert touch_unlock_states(hass) == ("unknown", "unknown")

        # Whether touch unlock is on is still unknown, so nothing can be written
        await touch_unlock(hass, distance="close")
        assert touch_unlock_states(hass) == ("unknown", "close")
        send.assert_not_called()

        await touch_unlock(hass, on=True)
        await touch_unlock(hass, distance="closest")
        await touch_unlock(hass, on=False)
        assert touch_unlock_states(hass) == ("off", "closest")
        await touch_unlock(hass, distance="far")
    assert [call.args[1][0].value for call in send.call_args_list] == [
        {"rssi": -75, "enabled": True},
        {"rssi": -70, "enabled": True},
        {"rssi": -70, "enabled": False},
    ]


async def test_touch_unlock_is_unchanged_when_the_write_fails(hass, air):
    await setup(hass, make_entry(hass))
    await touch_unlock(hass, distance="close")
    with patch.object(
        VanMoofDataUpdateCoordinator, "async_send_writes",
        AsyncMock(side_effect=HomeAssistantError("away")),
    ), pytest.raises(HomeAssistantError):
        await touch_unlock(hass, on=True)
    assert touch_unlock_states(hass) == ("unknown", "close")


async def test_touch_unlock_survives_a_restart(hass, air):
    """The values of the old defaults are kept too, once the user picked them."""
    entry = make_entry(hass)
    await setup(hass, entry)
    with patch.object(VanMoofDataUpdateCoordinator, "async_send_writes", AsyncMock()):
        await touch_unlock(hass, distance="average", on=False)
    await hass.config_entries.async_unload(entry.entry_id)
    await setup(hass, entry)
    assert touch_unlock_states(hass) == ("off", "average")


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # What 0.6.2 stored without the user ever touching it
        (("off", "average"), ("unknown", "unknown")),
        (("on", "average"), ("on", "unknown")),
        (("off", "close"), ("unknown", "close")),
        (("unknown", "unknown"), ("unknown", "unknown")),
    ],
)
async def test_touch_unlock_defaults_of_old_versions_are_dropped(hass, air, stored, expected):
    from homeassistant.helpers import entity_registry as er

    entry = make_entry(hass)
    registry = er.async_get(hass)
    ids = [
        registry.async_get_or_create(domain, DOMAIN, f"F1_{key}", config_entry=entry).entity_id
        for domain, key in (("switch", "touch_unlock"), ("select", "touch_unlock_distance"))
    ]
    mock_restore_cache(hass, [State(i, value) for i, value in zip(ids, stored, strict=True)])
    await setup(hass, entry)
    assert touch_unlock_states(hass) == expected


def test_backoff_grows_and_is_long_after_a_rejection():
    backoff = CandidateBackoff()
    with patch.object(ble_module.time, "monotonic") as now:
        now.return_value = 0
        backoff.note_failure("aa", rejected=False)
        now.return_value = 301
        assert not backoff.is_blocked("AA")
        backoff.note_failure("aa", rejected=False)
        now.return_value = 301 + 599
        assert backoff.is_blocked("AA")
        backoff.note_failure("bb", rejected=True)
        now.return_value += 11 * 3600
        assert backoff.is_blocked("BB")
        backoff.clear()
        assert not backoff.is_blocked("BB")


def test_state_storage_roundtrip_ignores_unknown_fields():
    state = BikeState(available=True, in_range=True, battery_level=5, bike_errors={"1": b"\x01"})
    data = {**state.to_storage(), "gone": 1}
    restored = BikeState.from_storage(data)
    assert restored.battery_level == 5 and restored.available and not restored.in_range


class FakeResponse:
    def __init__(self, status, text):
        self.status = status
        self._text = text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


@pytest.mark.parametrize(
    ("status", "error"),
    [(200, VanMoofApiError), (401, VanMoofAuthError), (404, VanMoofApiError),
     (503, VanMoofConnectionError)],
)
async def test_api_errors_do_not_leak(status, error):
    session = SimpleNamespace(request=lambda *a, **k: FakeResponse(status, "SECRET"))
    client = VanMoofApiClient(session, {"email": "a", "password": "b"})
    with pytest.raises(error) as err:
        await client._async_request("get", "https://x/external/riders/RIDER/vehicles")
    assert "SECRET" not in str(err.value) and "RIDER" not in str(err.value)
    assert err.value.__cause__ is None


async def test_rejected_token_leads_to_one_new_login():
    client = VanMoofApiClient(None, {"email": "a", "password": "b", "app_token": "t"})
    renew = AsyncMock(side_effect=[VanMoofAuthError("401"), None])
    bike = SimpleNamespace(certificate=None, private_key=None, public_key=None)
    with patch.object(client, "_async_renew_certificates", renew):
        await client.async_ensure_certificates([bike])
    assert renew.await_count == 2 and client._app_token is None


def assert_masked(schema, key):
    field = next(value for name, value in schema.schema.items() if name == key)
    assert field.config["type"] == "password"


async def test_secrets_are_masked_in_forms(hass, air):
    air.devices = {OLD: (-70, True)}
    air.own_address = OLD
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert_masked(flow["data_schema"], "password")

    entry = make_entry(hass, options={"unlock_code": "1234"})
    await setup(hass, entry)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert_masked(flow["data_schema"], "unlock_code")

    flow = await entry.start_reauth_flow(hass)
    assert_masked(flow["data_schema"], "password")


async def test_diagnostics_hide_the_bike_name(hass, air):
    from custom_components.vanmoof_sa5.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    air.devices = {OLD: (-70, True)}
    air.own_address = OLD
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.data.bikes["F1"].name = "Bike (shared by Jane Doe)"
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["bikes"][0]["bike"]["name"] == "**REDACTED**"
    assert "Jane Doe" not in str(result)
    # Topic names are needed to read the dump
    assert result["bikes"][0]["raw_topics"]["24"]["name"] == "battery_level"


async def test_diagnostics_hide_addresses_in_errors(hass, air):
    """The Bluetooth library puts the address into its error messages."""
    from bleak_retry_connector import ble_device_description
    from custom_components.vanmoof_sa5.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    air.devices = {OLD: (-70, True)}
    description = ble_device_description(
        SimpleNamespace(address=OLD, name="VANMOOF", details={"source": NEW.lower()})
    )
    assert OLD in description
    entry = make_entry(hass)
    with patch.object(
        air, "connect", side_effect=VanMoofBleConnectError(f"{description}: Failed to connect")
    ):
        await setup(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert "Failed to connect" in result["bikes"][0]["state"]["errors"]
    assert OLD not in str(result) and NEW.lower() not in str(result)
