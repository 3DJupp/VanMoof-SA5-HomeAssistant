"""Config flow for the VanMoof SA5 integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    VanMoofApiClient,
    VanMoofApiError,
    VanMoofAuthError,
    VanMoofNoSupportedBikesError,
)
from .const import (
    CONF_ALLOW_REGION_CHANGE,
    CONF_APP_TOKEN,
    CONF_AUTH_TOKEN,
    CONF_LOCATION_NAMES,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_UNLOCK_CODE,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)
from .location import async_get_scanner_areas

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(
        type=TextSelectorType.PASSWORD, autocomplete="current-password"
    )
)
# Not a login, so browsers should not offer to fill in a saved password
UNLOCK_CODE_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
)

STEP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Optional(CONF_POLL_INTERVAL, default=DEFAULT_POLL_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=60, max=3600)
        ),
    }
)


class VanMoofConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for VanMoof SA5."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        error_detail = ""

        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_EMAIL].lower())
            self._abort_if_unique_id_configured()
            try:
                client = VanMoofApiClient(
                    async_get_clientsession(self.hass),
                    {
                        CONF_EMAIL: user_input[CONF_EMAIL],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
                await client.async_initialize()
            except VanMoofAuthError as err:
                _LOGGER.warning("VanMoof config flow auth failed: %s", err)
                _LOGGER.debug("VanMoof config flow auth failed", exc_info=True)
                errors["base"] = "invalid_auth"
                error_detail = str(err)
            except VanMoofNoSupportedBikesError as err:
                _LOGGER.warning("VanMoof config flow found no supported bikes: %s", err)
                _LOGGER.debug("VanMoof config flow found no supported bikes", exc_info=True)
                errors["base"] = "no_supported_bikes"
                error_detail = str(err)
            except VanMoofApiError as err:
                _LOGGER.error("VanMoof config flow failed: %s", err)
                _LOGGER.debug("VanMoof config flow failed", exc_info=True)
                errors["base"] = "cannot_connect"
                error_detail = str(err)
            else:
                return self.async_create_entry(
                    title=user_input[CONF_EMAIL],
                    data=client.export_entry_data(),
                    options={CONF_POLL_INTERVAL: user_input[CONF_POLL_INTERVAL]},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_SCHEMA,
            errors=errors,
            description_placeholders={
                "error_detail": error_detail or "None",
            },
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]):
        """Handle a login that VanMoof no longer accepts."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None):
        """Ask for the new password."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            # Keep the bikes: they hold the keys and the learned addresses
            client = VanMoofApiClient(
                async_get_clientsession(self.hass),
                {
                    **entry.data,
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_AUTH_TOKEN: None,
                    CONF_APP_TOKEN: None,
                    CONF_REFRESH_TOKEN: None,
                },
            )
            try:
                await client.async_initialize()
            except VanMoofAuthError:
                errors["base"] = "invalid_auth"
            except VanMoofNoSupportedBikesError:
                errors["base"] = "no_supported_bikes"
            except VanMoofApiError as err:
                _LOGGER.warning("VanMoof login failed: %s", err)
                errors["base"] = "cannot_connect"
            else:
                self.hass.config_entries.async_update_entry(
                    entry, data=client.export_entry_data()
                )
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            errors=errors,
            description_placeholders={"email": entry.data[CONF_EMAIL]},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return VanMoofOptionsFlow(config_entry)


class VanMoofOptionsFlow(config_entries.OptionsFlow):
    """Handle VanMoof SA5 options."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        # Kept under a private name: ``config_entry`` is a read-only property
        # on newer Home Assistant versions and missing on older ones.
        self._entry = config_entry
        self._data: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        options = self._entry.options
        if user_input is not None:
            data = dict(user_input)
            data[CONF_UNLOCK_CODE] = str(data.get(CONF_UNLOCK_CODE) or "").strip()
            data[CONF_LOCATION_NAMES] = dict(options.get(CONF_LOCATION_NAMES) or {})
            self._data = data
            return await self.async_step_locations()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_POLL_INTERVAL,
                        default=int(options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=60, max=3600)),
                    vol.Optional(
                        CONF_UNLOCK_CODE,
                        description={
                            "suggested_value": str(options.get(CONF_UNLOCK_CODE) or "")
                        },
                    ): UNLOCK_CODE_SELECTOR,
                    vol.Optional(
                        CONF_ALLOW_REGION_CHANGE,
                        default=options.get(CONF_ALLOW_REGION_CHANGE) is True,
                    ): bool,
                }
            ),
        )

    async def async_step_locations(self, user_input: dict[str, Any] | None = None):
        """Let the user rename the places where Bluetooth scanners hear the bike."""
        names: dict[str, str] = self._data[CONF_LOCATION_NAMES]
        # The area names are the field labels, there is nothing to translate
        areas = {
            area.name: area.id
            for area in sorted(
                async_get_scanner_areas(self.hass).values(), key=lambda area: area.name
            )
        }
        if user_input is None and areas:
            return self.async_show_form(
                step_id="locations",
                data_schema=vol.Schema(
                    {
                        vol.Optional(
                            name, description={"suggested_value": names.get(area_id, "")}
                        ): str
                        for name, area_id in areas.items()
                    }
                ),
            )

        # Areas without a scanner right now keep their name
        for name, area_id in areas.items():
            if location := str((user_input or {}).get(name) or "").strip():
                names[area_id] = location
            else:
                names.pop(area_id, None)
        return self.async_create_entry(title="", data=self._data)
