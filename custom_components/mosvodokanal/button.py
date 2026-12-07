from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MvkConfigEntry, MvkCoordinator
from .entity import MvkEntity


async def async_setup_entry(hass: HomeAssistant, entry: MvkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    async_add_entities(MvkRefreshButton(coordinator, contract) for contract in coordinator.data)


class MvkRefreshButton(MvkEntity, ButtonEntity):
    _attr_translation_key = "refresh"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: MvkCoordinator, contract: str) -> None:
        super().__init__(coordinator, contract, "button_refresh")

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()
