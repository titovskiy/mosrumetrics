"""Интеграция передачи показаний счётчиков в mos.ru."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import MosRuCoordinator

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type MosRuConfigEntry = ConfigEntry[MosRuCoordinator]

_REQUEST = vol.Schema({vol.Optional("config_entry_id"): cv.string})
_PREVIEW = _REQUEST.extend({vol.Required("preview_id"): cv.string})


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> MosRuCoordinator:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if entry_id := call.data.get("config_entry_id"):
        entries = [e for e in entries if e.entry_id == entry_id]
    if len(entries) != 1:
        raise ServiceValidationError("Укажите config_entry_id настроенной интеграции Mos.ru Metrics")
    return entries[0].runtime_data


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def request(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).async_request_confirmation()

    async def confirm(call: ServiceCall) -> ServiceResponse:
        result = await _coordinator(hass, call).async_confirm(call.data["preview_id"])
        return {"result": result}

    async def cancel(call: ServiceCall) -> None:
        await _coordinator(hass, call).async_cancel(call.data["preview_id"])

    hass.services.async_register(
        DOMAIN, "request_confirmation", request, _REQUEST, SupportsResponse.OPTIONAL
    )
    async_register_admin_service(
        hass, DOMAIN, "confirm_submission", confirm, _PREVIEW, SupportsResponse.OPTIONAL
    )
    hass.services.async_register(DOMAIN, "cancel_submission", cancel, _PREVIEW)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MosRuConfigEntry) -> bool:
    coordinator = MosRuCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await coordinator.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    options = dict(entry.options)

    async def _updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
        if dict(entry.options) != options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MosRuConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
