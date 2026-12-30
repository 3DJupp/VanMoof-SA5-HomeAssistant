"""Coordinator for the VanMoof SA5 integration."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import VanMoofApiClient, VanMoofApiError, VanMoofLoginError
from .ble import (
    CandidateBackoff,
    VanMoofBikeBleClient,
    VanMoofBleConnectError,
    VanMoofBleError,
    VanMoofBleNotFoundError,
    is_vanmoof_advertisement,
)
from .const import (
    CONF_POLL_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MAX_FAST_RETRIES,
    RETRY_POLL_INTERVAL,
    SERVICE_UUID,
    STORAGE_VERSION,
)
from .models import BikeState, VanMoofBike
from .protocol import BleWrite, write_touch_unlock

_LOGGER = logging.getLogger(__name__)


def _connection_state_for(err: VanMoofBleError) -> str:
    if isinstance(err, VanMoofBleConnectError):
        return "unreachable"
    if isinstance(err, VanMoofBleNotFoundError):
        return "out_of_range"
    return "error"


def async_get_state_store(
    hass: HomeAssistant, entry: ConfigEntry
) -> Store[dict[str, dict[str, Any]]]:
    """Return the store with the last known state of every bike."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")


@dataclass(slots=True)
class VanMoofCoordinatorData:
    """Coordinator payload."""

    bikes: dict[str, VanMoofBike]
    states: dict[str, BikeState]


@dataclass(slots=True)
class TouchUnlockSettings:
    """Touch unlock settings. The bike cannot report them, so HA remembers them.

    ``None`` means unknown: not set from Home Assistant yet.
    """

    enabled: bool | None = None
    distance: str | None = None


class VanMoofDataUpdateCoordinator(DataUpdateCoordinator[VanMoofCoordinatorData]):
    """Coordinator that refreshes bikes sequentially over BLE."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: VanMoofApiClient,
    ) -> None:
        self.entry = entry
        self.api = api
        self.options = dict(entry.options)
        self.touch_unlock: dict[str, TouchUnlockSettings] = {}
        self._ble_locks: dict[str, asyncio.Lock] = {}
        self._tracked_addresses: set[str] = set()
        self._backoff = CandidateBackoff()
        # Trying unknown bikes can take minutes, so not while the entry is set up
        self._search_unknown = False
        self._store = async_get_state_store(hass, entry)
        self._base_interval = timedelta(
            seconds=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        self._failed_polls = 0
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=self._base_interval,
        )

    async def async_restore_states(self) -> None:
        """Load the last known values, so a restart does not lose them."""
        stored = await self._store.async_load() or {}
        states: dict[str, BikeState] = {}
        for bike_id, values in stored.items():
            if bike_id not in self.api.bikes:
                continue
            try:
                states[bike_id] = BikeState.from_storage(values)
            except (TypeError, ValueError, AttributeError):
                _LOGGER.debug("Ignoring unreadable stored bike state", exc_info=True)
        if states:
            self.data = VanMoofCoordinatorData(bikes=dict(self.api.bikes), states=states)

    @callback
    def _async_save_states(self, states: dict[str, BikeState]) -> None:
        self.hass.async_create_task(
            self._store.async_save(
                {
                    bike_id: state.to_storage()
                    for bike_id, state in states.items()
                    if state.available
                }
            )
        )

    def _lock_for(self, bike_id: str) -> asyncio.Lock:
        return self._ble_locks.setdefault(bike_id, asyncio.Lock())

    @callback
    def async_start_presence_tracking(self) -> None:
        """Follow bike advertisements passively via the Bluetooth integration."""
        self._search_unknown = True
        self.entry.async_on_unload(
            bluetooth.async_register_callback(
                self.hass,
                self._async_handle_advertisement,
                bluetooth.BluetoothCallbackMatcher(
                    service_uuid=SERVICE_UUID, connectable=False
                ),
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        )
        for bike in self.api.bikes.values():
            self._async_track_unavailable(bike)

    @callback
    def _async_track_unavailable(self, bike: VanMoofBike) -> None:
        address = bike.ble_address
        if not address or address.upper() in self._tracked_addresses:
            return
        self._tracked_addresses.add(address.upper())
        self.entry.async_on_unload(
            bluetooth.async_track_unavailable(
                self.hass,
                self._async_handle_unavailable,
                address,
                connectable=False,
            )
        )

    @callback
    def _async_handle_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        if not is_vanmoof_advertisement(service_info) or not self.data:
            return
        bike = self._bike_for_address(service_info.address)
        if bike is None:
            # Bikes change their address now and then, so an unknown one may be
            # ours as long as one of our bikes is missing
            if (
                not self._backoff.is_blocked(service_info.address)
                and any(not self._is_present(known) for known in self.api.bikes.values())
                # Without an adapter that can connect there is nothing to verify
                and bluetooth.async_ble_device_from_address(
                    self.hass, service_info.address, connectable=True
                )
            ):
                self._async_refresh_in_background()
            return
        state = self.data.states.get(bike.unique_id)
        if state is None or state.in_range:
            return
        _LOGGER.debug("Bike came into range, refreshing")
        state.in_range = True
        self.async_update_listeners()
        self._async_refresh_in_background()

    @callback
    def _async_handle_unavailable(
        self, service_info: bluetooth.BluetoothServiceInfoBleak
    ) -> None:
        if not self.data:
            return
        bike = self._bike_for_address(service_info.address)
        if bike is None:
            return
        state = self.data.states.get(bike.unique_id)
        if state is None or not state.in_range:
            return
        _LOGGER.debug("Bike went out of range")
        state.in_range = False
        state.connection_state = "out_of_range"
        self.async_update_listeners()

    @callback
    def _async_refresh_in_background(self) -> None:
        """Request a refresh without holding up the start of Home Assistant."""
        self.entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN} refresh"
        )

    def _is_present(self, bike: VanMoofBike) -> bool:
        return bool(bike.ble_address) and bluetooth.async_address_present(
            self.hass, bike.ble_address, connectable=False
        )

    def _client_for(self, bike: VanMoofBike) -> VanMoofBikeBleClient:
        return VanMoofBikeBleClient(
            bike,
            self.hass,
            backoff=self._backoff,
            exclude=[
                other.ble_address
                for other in self.api.bikes.values()
                if other is not bike and other.ble_address
            ],
            search=self._search_unknown,
        )

    @callback
    def _async_learn_address(self, bike: VanMoofBike, address: str | None) -> None:
        """Remember the address a bike authenticated with."""
        if address and bike.ble_address != address:
            _LOGGER.debug("Bike uses a new Bluetooth address")
            bike.ble_address = address
            self._async_track_unavailable(bike)

    async def _async_ensure_certificate(self, bike: VanMoofBike) -> None:
        """Renew the certificate if needed; a still valid one survives cloud errors."""
        try:
            await self.api.async_ensure_certificates([bike])
        except VanMoofApiError as err:
            if not bike.has_valid_certificate:
                raise
            _LOGGER.debug("Certificate renewal failed, using the current one: %s", err)
            if isinstance(err, VanMoofLoginError):
                self.entry.async_start_reauth(self.hass)

    def _bike_for_address(self, address: str) -> VanMoofBike | None:
        for bike in self.api.bikes.values():
            if bike.ble_address and bike.ble_address.upper() == address.upper():
                return bike
        return None

    async def _async_update_data(self) -> VanMoofCoordinatorData:
        try:
            for bike in self.api.bikes.values():
                await self._async_ensure_certificate(bike)
        except VanMoofLoginError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except VanMoofApiError as err:
            raise UpdateFailed(str(err)) from err

        states: dict[str, BikeState] = {}
        for bike in self.api.bikes.values():
            previous_state = self.data.states.get(bike.unique_id) if self.data else None

            try:
                async with self._lock_for(bike.unique_id):
                    state, address = await self._client_for(bike).async_fetch_state()
                self._async_learn_address(bike, address)
                state.last_seen = dt_util.utcnow()
                state.carry_over(previous_state)
                states[bike.unique_id] = state
            except VanMoofBleNotFoundError:
                # Bike is away: its next advertisement triggers a refresh
                states[bike.unique_id] = self._stale_state(
                    previous_state, in_range=False, connection_state="out_of_range"
                )
            except VanMoofBleError as err:
                states[bike.unique_id] = self._stale_state(
                    previous_state,
                    in_range=self._is_present(bike),
                    connection_state=_connection_state_for(err),
                    errors=str(err),
                )

        self._update_poll_interval(states)
        if any(state.connection_state == "connected" for state in states.values()):
            self._async_save_states(states)
        self.hass.async_create_task(self._async_persist_entry())
        return VanMoofCoordinatorData(
            bikes=dict(self.api.bikes), states=states
        )

    def _update_poll_interval(self, states: dict[str, BikeState]) -> None:
        """Retry a few times soon if a bike is nearby but could not be read."""
        if any(
            state.connection_state in ("unreachable", "error") for state in states.values()
        ):
            self._failed_polls += 1
        else:
            self._failed_polls = 0
        self.update_interval = (
            min(self._base_interval, timedelta(seconds=RETRY_POLL_INTERVAL))
            if 0 < self._failed_polls <= MAX_FAST_RETRIES
            else self._base_interval
        )

    @staticmethod
    def _stale_state(
        previous_state: BikeState | None,
        *,
        in_range: bool,
        connection_state: str,
        errors: str | None = None,
    ) -> BikeState:
        """Return the last known state, marked as not freshly fetched."""
        if previous_state is None or not previous_state.available:
            state = BikeState(
                available=False,
                in_range=in_range,
                connection_state=connection_state,
                errors=errors,
            )
            state.carry_over(previous_state)
            return state
        return replace(
            previous_state,
            in_range=in_range,
            connection_state=connection_state,
            errors=errors if errors is not None else previous_state.errors,
        )

    async def _async_persist_entry(self) -> None:
        new_data = {
            **self.api.export_entry_data(),
            # Never overwrite a login that was just renewed
            CONF_EMAIL: self.entry.data[CONF_EMAIL],
            CONF_PASSWORD: self.entry.data[CONF_PASSWORD],
        }
        if new_data != self.entry.data:
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    async def async_manual_refresh(self) -> None:
        """Run an immediate refresh that also retries unknown bikes."""
        self._backoff.clear()
        await self.async_request_refresh()

    async def async_send_writes(self, bike_id: str, writes: list[BleWrite]) -> None:
        """Send ``writes`` to a bike and publish the state read back afterwards."""
        bike = self.api.bikes.get(bike_id)
        if bike is None:
            raise HomeAssistantError(f"Unknown VanMoof bike {bike_id}")

        try:
            await self._async_ensure_certificate(bike)
            async with self._lock_for(bike_id):
                state, address = await self._client_for(bike).async_execute(writes)
        except (VanMoofApiError, VanMoofBleError) as err:
            raise HomeAssistantError(f"Could not send command to {bike.name}: {err}") from err

        self._async_learn_address(bike, address)

        if state is not None and self.data is not None:
            previous = self.data.states.get(bike_id)
            state.last_seen = dt_util.utcnow()
            state.carry_over(previous)
            states = dict(self.data.states)
            states[bike_id] = state
            self._async_save_states(states)
            self.async_set_updated_data(
                VanMoofCoordinatorData(
                    bikes=dict(self.api.bikes), states=states
                )
            )

    # ------------------------------------------------------------------
    # Touch unlock (write-only on the bike, so the settings live in HA)
    # ------------------------------------------------------------------

    def touch_unlock_for(self, bike_id: str) -> TouchUnlockSettings:
        """Return the remembered touch unlock settings for a bike."""
        return self.touch_unlock.setdefault(bike_id, TouchUnlockSettings())

    async def async_set_touch_unlock(
        self,
        bike_id: str,
        *,
        enabled: bool,
        distance: str | None = None,
    ) -> None:
        """Update and send the touch unlock configuration.

        The bike takes both values in one write, so without a known distance
        this would replace the one set in the VanMoof app.
        """
        settings = self.touch_unlock_for(bike_id)
        new_distance = settings.distance if distance is None else distance
        if new_distance is None:
            raise ServiceValidationError(
                "The bike does not report its touch unlock distance. Pick a touch "
                "unlock distance in Home Assistant first"
            )
        await self.async_send_writes(bike_id, [write_touch_unlock(enabled, new_distance)])
        settings.enabled = enabled
        settings.distance = new_distance
        self.async_update_listeners()
