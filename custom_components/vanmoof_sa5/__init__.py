"""The VanMoof SA5 Home Assistant integration."""
from __future__ import annotations
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .api import VanMoofApiClient, VanMoofApiError, VanMoofLoginError
from .const import DOMAIN, PLATFORMS, REMOVED_ENTITY_SUFFIXES
from .coordinator import VanMoofDataUpdateCoordinator, async_get_state_store

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up VanMoof SA5 from a config entry."""
    api = VanMoofApiClient(async_get_clientsession(hass), dict(entry.data))
    try:
        await api.async_initialize()
    except VanMoofApiError as err:
        login_failed = isinstance(err, VanMoofLoginError)
        if not any(bike.has_valid_certificate for bike in api.bikes.values()):
            if login_failed:
                raise ConfigEntryAuthFailed(str(err)) from err
            raise ConfigEntryNotReady(str(err)) from err
        # The bike itself is local: carry on with the stored certificates
        _LOGGER.warning("VanMoof cloud not usable, using stored certificates: %s", err)
        if login_failed:
            entry.async_start_reauth(hass)
    coordinator = VanMoofDataUpdateCoordinator(hass, entry, api)
    await coordinator.async_restore_states()
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_start_presence_tracking()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(
        entry, [Platform(platform) for platform in PLATFORMS]
    )
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    _async_remove_obsolete_entities(hass, entry)
    return True

def _async_remove_obsolete_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete registry entries of entities this integration no longer provides."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id.endswith(REMOVED_ENTITY_SUFFIXES):
            registry.async_remove(entity.entity_id)

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(
        entry, [Platform(platform) for platform in PLATFORMS]
    )
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unloaded

async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the stored bike states."""
    await async_get_state_store(hass, entry).async_remove()

async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change."""
    coordinator: VanMoofDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    # Token and certificate updates also change entry.data; those need no reload
    if dict(entry.options) == coordinator.options:
        return
    await hass.config_entries.async_reload(entry.entry_id)
