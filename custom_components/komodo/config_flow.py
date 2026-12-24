"""Config flow for Komodo integration."""

import logging
from typing import Any

import voluptuous as vol
from aiohttp import ClientConnectionError
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from komodo_api.exceptions import KomodoException
from komodo_api.lib import ApiKeyInitOptions, KomodoClient
from komodo_api.types import GetVersion

from .config_flow_base import BaseConfigFlow, BaseOptionsFlow
from .const import (
    CONF_API_KEY,
    CONF_API_SECRET,
    CONF_GITHUB_TOKEN,
    CONF_HOST,
    CONF_REGISTRY_UPDATE_CHECK,
    CONTAINER_CATEGORIES,
    DEFAULT_REGISTRY_UPDATE_CHECK,
    DOMAIN,
    enabled_container_categories,
)
from .utils import fix_host

_LOGGER = logging.getLogger(__name__)


def _komodo_schema(
    host: str | None = None,
    api_key: str | None = None,
    api_secret: str | None = None,
):
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Required(CONF_API_KEY, default=api_key): str,
            vol.Required(CONF_API_SECRET, default=api_secret): str,
        }
    )


def _container_entities_schema(enabled: frozenset[str] = frozenset()):
    return {
        vol.Optional(category, default=category in enabled): bool
        for category in CONTAINER_CATEGORIES
    }


def _update_options_schema(options: dict[str, Any] | None = None):
    opts = options or {}
    return {
        vol.Optional(
            CONF_REGISTRY_UPDATE_CHECK,
            default=bool(opts.get(CONF_REGISTRY_UPDATE_CHECK, DEFAULT_REGISTRY_UPDATE_CHECK)),
        ): bool,
        vol.Optional(
            CONF_GITHUB_TOKEN,
            default=str(opts.get(CONF_GITHUB_TOKEN) or ""),
        ): str,
    }


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect.

    Data has the keys from _komodo_schema with values provided by the user.
    """
    fixed_host = fix_host(data[CONF_HOST])
    async with KomodoClient(
        fixed_host, ApiKeyInitOptions(data[CONF_API_KEY], data[CONF_API_SECRET])
    ) as api:
        await api.read.getVersion(GetVersion())

    # Return info that you want to store in the config entry.
    return {"host": fixed_host, "title": "Komodo"}


class ConfigFlow(BaseConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for Komodo."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
                data = dict(user_input)
                data[CONF_HOST] = info["host"]
                options = {category: data.pop(category, False) for category in CONTAINER_CATEGORIES}
                options[CONF_REGISTRY_UPDATE_CHECK] = bool(
                    data.pop(CONF_REGISTRY_UPDATE_CHECK, DEFAULT_REGISTRY_UPDATE_CHECK)
                )
                if gh_tok := str(data.pop(CONF_GITHUB_TOKEN, "") or "").strip():
                    options[CONF_GITHUB_TOKEN] = gh_tok
                return await self.async_finish_with_privacy(
                    title=info["title"],
                    data=data,
                    options=options,
                )
            except ClientConnectionError:
                _LOGGER.exception("Connection error setting up the Komodo api")
                errors["base"] = "cannot_connect"
            except KomodoException as e:
                _LOGGER.exception("Api error setting up the Komodo api")
                if e.code == 401:
                    errors["base"] = "invalid_auth"
                    errors["details"] = e.error
                else:
                    errors["base"] = "unknown"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        schema = (
            _komodo_schema()
            if user_input is None
            else _komodo_schema(
                user_input[CONF_HOST],
                user_input[CONF_API_KEY],
                user_input[CONF_API_SECRET],
            )
        ).extend(
            _container_entities_schema(
                enabled_container_categories(user_input) if user_input else frozenset()
            )
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        """Manual reconfiguration to change a setting."""
        current = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
                user_input[CONF_HOST] = info["host"]
                self.hass.config_entries.async_update_entry(current, data=user_input)
                await self.hass.config_entries.async_reload(current.entry_id)
                return self.async_abort(reason="reconfiguration_successful")
            except ClientConnectionError:
                _LOGGER.exception("Connection error reconfiguring Komodo API")
                errors["base"] = "cannot_connect"
            except KomodoException as e:
                _LOGGER.exception("API error reconfiguring Komodo API")
                if e.code == 401:
                    errors["base"] = "invalid_auth"
                else:
                    errors["base"] = "unknown"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_komodo_schema(
                host=current.data[CONF_HOST],
                api_key=current.data[CONF_API_KEY],
                api_secret=current.data[CONF_API_SECRET],
            ),
            errors=errors,
        )


class OptionsFlowHandler(BaseOptionsFlow):
    """Handle Komodo options."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            cleaned = dict(user_input)
            if CONF_GITHUB_TOKEN in cleaned:
                cleaned[CONF_GITHUB_TOKEN] = str(cleaned[CONF_GITHUB_TOKEN] or "").strip()
            return self.async_create_entry(data=cleaned)

        schema = {
            **_container_entities_schema(enabled_container_categories(self.config_entry.options)),
            **_update_options_schema(dict(self.config_entry.options)),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),  # type: ignore[arg-type]
        )
