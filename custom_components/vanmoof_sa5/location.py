"""Work out where a bike is from the Bluetooth scanners that hear it.

Only advertisements that Home Assistant receives anyway are used, so this never
connects to the bike.
"""

from __future__ import annotations

from collections.abc import Mapping

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr

# Weight of a new reading; lower is smoother but slower
SMOOTHING = 0.3
# Another location has to be this much stronger (dB) ...
SWITCH_MARGIN = 4.0
# ... for this many samples in a row before the bike counts as moved
SWITCH_SAMPLES = 3
# Reported by scanners that do not know the signal strength
INVALID_RSSI = -127


class LocationTracker:
    """Pick the location with the strongest signal without jumping around."""

    def __init__(self) -> None:
        self.location: str | None = None
        self._levels: dict[str, float] = {}
        self._candidate: str | None = None
        self._candidate_samples = 0

    def reset(self) -> None:
        """Forget everything, for example because the bike left."""
        self.location = None
        self._levels = {}
        self._candidate = None
        self._candidate_samples = 0

    def update(
        self, readings: Mapping[str, int], locations: Mapping[str, str]
    ) -> dict[str, float]:
        """Add one sample and return the smoothed signal per location.

        ``readings`` maps scanners to their RSSI, ``locations`` maps scanners to
        the name of their location. Scanners without a location are ignored.
        """
        self._levels = {
            source: rssi
            if (previous := self._levels.get(source)) is None
            else previous + SMOOTHING * (rssi - previous)
            for source, rssi in readings.items()
            if source in locations
        }
        signals: dict[str, float] = {}
        for source, level in self._levels.items():
            location = locations[source]
            signals[location] = max(level, signals.get(location, level))
        self._choose(signals)
        return signals

    def _choose(self, signals: dict[str, float]) -> None:
        if not signals:
            # Nothing heard right now; the caller resets once the bike is gone
            return
        best = max(signals, key=signals.__getitem__)
        if self.location is None:
            self.location = best
        current = signals.get(self.location)
        if best == self.location or (
            current is not None and signals[best] < current + SWITCH_MARGIN
        ):
            self._candidate = None
            self._candidate_samples = 0
            return
        if best != self._candidate:
            self._candidate = best
            self._candidate_samples = 0
        self._candidate_samples += 1
        if self._candidate_samples >= SWITCH_SAMPLES:
            self.location = best
            self._candidate = None
            self._candidate_samples = 0


@callback
def async_get_readings(hass: HomeAssistant, address: str) -> dict[str, int]:
    """Return the signal strength of ``address`` at every scanner that hears it."""
    return {
        device.scanner.source: device.advertisement.rssi
        for device in bluetooth.async_scanner_devices_by_address(
            hass, address, connectable=False
        )
        if device.advertisement.rssi is not None
        and device.advertisement.rssi > INVALID_RSSI
    }


@callback
def async_get_scanner_areas(hass: HomeAssistant) -> dict[str, ar.AreaEntry]:
    """Return the area of every Bluetooth scanner that has one."""
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    result: dict[str, ar.AreaEntry] = {}
    # Scanners have one Bluetooth config entry each, with their source as unique id
    for entry in hass.config_entries.async_entries(bluetooth.DOMAIN):
        if entry.unique_id is None:
            continue
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
            area_id = device.area_id
            if (
                area_id is None
                and device.via_device_id
                and (parent := devices.async_get(device.via_device_id))
            ):
                area_id = parent.area_id
            if area_id and (area := areas.async_get_area(area_id)):
                result[entry.unique_id] = area
                break
    return result


@callback
def async_get_scanner_locations(
    hass: HomeAssistant, names: Mapping[str, str]
) -> dict[str, str]:
    """Return the location name of every scanner.

    That is the name the user gave the area in the options (``names``, by area
    id), otherwise the name of the area itself.
    """
    return {
        source: names.get(area.id) or area.name
        for source, area in async_get_scanner_areas(hass).items()
    }
