"""Базовая сущность."""

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MosRuCoordinator


class MosRuEntity(CoordinatorEntity[MosRuCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: MosRuCoordinator, key: str, name: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"Mos.ru {entry.title}",
            manufacturer="mos.ru",
            entry_type=DeviceEntryType.SERVICE,
        )
