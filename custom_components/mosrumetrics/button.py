"""Кнопка запроса подтверждения."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MosRuConfigEntry
from .entity import MosRuEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: MosRuConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([RequestButton(entry.runtime_data, "request", "Запросить отправку показаний")])


class RequestButton(MosRuEntity, ButtonEntity):
    _attr_icon = "mdi:telegram"

    async def async_press(self) -> None:
        await self.coordinator.async_request_confirmation()
