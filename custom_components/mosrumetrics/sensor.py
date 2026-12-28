"""Показания, сохранённые на mos.ru."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MosRuConfigEntry
from .const import CONF_BINDINGS, WATER
from .coordinator import MosRuCoordinator
from .entity import MosRuEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: MosRuConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [StatusSensor(coordinator)]
    entities += [MeterSensor(coordinator, key) for key in entry.options.get(CONF_BINDINGS, {})]
    async_add_entities(entities)


class StatusSensor(MosRuEntity, SensorEntity):
    _attr_icon = "mdi:send-check"

    def __init__(self, coordinator: MosRuCoordinator) -> None:
        super().__init__(coordinator, "status", "Статус отправки")

    @property
    def native_value(self) -> str:
        return "ожидает подтверждения" if self.coordinator.pending else "нет запроса"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pending = self.coordinator.pending
        return {
            "preview_id": pending["id"] if pending else None,
            "last_result": self.coordinator.last_result,
        }


class MeterSensor(MosRuEntity, SensorEntity):
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator: MosRuCoordinator, key: str) -> None:
        self._kind, self._id = key.split(":", 1)
        if self._kind == WATER:
            info = (coordinator.data.get("water") or {}).get(self._id) or {}
            name = f"{info.get('label') or self._id} на mos.ru"
            self._attr_device_class = SensorDeviceClass.WATER
            self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
        else:
            name = f"Электричество {self._id} на mos.ru"
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        super().__init__(coordinator, key, name)

    def _info(self) -> tuple[dict, dict]:
        data = self.coordinator.data or {}
        if self._kind == WATER:
            info = (data.get("water") or {}).get(self._id) or {}
            return info, info
        power = data.get("electricity") or {}
        return (power.get("tariffs") or {}).get(self._id) or {}, power

    @property
    def available(self) -> bool:
        return super().available and bool(self._info()[0])

    @property
    def native_value(self) -> float | None:
        info, _ = self._info()
        current = info.get("current")
        return current if current is not None else info.get("previous")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info, meta = self._info()
        return {
            "previous": info.get("previous"),
            "period": meta.get("period"),
            "checkup_date": meta.get("checkup"),
            "can_submit": not meta.get("blocked"),
            "blocked_reason": meta.get("blocked") or None,
        }
