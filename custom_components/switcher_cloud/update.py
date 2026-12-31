"""Read-only update entities for Switcher models with an identified catalog."""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SwitcherCloudConfigEntry, SwitcherCloudCoordinator
from .devices import model_code
from .entity import SwitcherCloudEntity, async_add_new_devices
from .firmware import CATALOG, cached_version, display_version, is_newer

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SwitcherCloudConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """The app only identifies a catalog for the four models in CATALOG."""
    co = entry.runtime_data

    def factory(did: str, st: dict[str, Any]) -> list[UpdateEntity]:
        code = model_code(st.get("device_type"))
        if code not in CATALOG:
            return []
        return [SwitcherFirmware(co, did, code)]

    async_add_new_devices(co, entry, async_add_entities, factory)


class SwitcherFirmware(SwitcherCloudEntity, UpdateEntity):
    """No install flag. The app transmits firmware over the LAN."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "firmware"

    def __init__(self, co: SwitcherCloudCoordinator, did: str, code: str) -> None:
        super().__init__(co, did)
        self._code = code
        self._attr_unique_id = f"switcher_cloud_{did}_firmware"

    @property
    def available(self) -> bool:
        return super().available and model_code(self._st().get("device_type")) == self._code

    @property
    def installed_version(self) -> str | None:
        return display_version(self._st().get("firmware"))

    @property
    def latest_version(self) -> str | None:
        return cached_version(self.coordinator, self._code)

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        return is_newer(latest_version, installed_version)
