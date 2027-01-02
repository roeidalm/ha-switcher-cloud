"""Switcher Cloud integration."""

from __future__ import annotations

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, PLATFORMS
from .coordinator import SwitcherCloudConfigEntry, SwitcherCloudCoordinator
from .firmware_alerts import FirmwareAlerts
from .firmware_journal import async_setup_journal, journal_store
from .inbox import inbox_store
from .lan_cache import lan_store

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    from .account_actions import register_account_actions
    from .firmware import register_firmware
    from .firmware_fleet import register_fleet
    from .groups import register_groups
    from .history import async_register_history_services
    from .management import register_invitations
    from .notifications import register_notifications
    from .panel import setup_panel
    from .schedules import register_schedules
    from .settings import register_settings

    register_invitations(hass)
    register_account_actions(hass)
    register_groups(hass)
    register_schedules(hass)
    register_notifications(hass)
    register_firmware(hass)
    register_fleet(hass)
    register_settings(hass)
    async_register_history_services(hass)
    await setup_panel(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SwitcherCloudConfigEntry) -> bool:
    coordinator = SwitcherCloudCoordinator(hass, entry)
    # Stop the listener thread on unload and on failed setup. HA runs
    # on_unload callbacks in both cases, so a failed setup can't leak a
    # reconnect loop.
    entry.async_on_unload(coordinator.stop_realtime)

    @callback
    def _on_hass_stop(_: Event) -> None:
        coordinator.stop_realtime()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop))
    await coordinator.async_config_entry_first_refresh()
    await coordinator.inbox.async_load()
    entry.runtime_data = coordinator
    paired = entry.options.get("lan", {})

    async def _options_updated(_hass: HomeAssistant, updated: SwitcherCloudConfigEntry) -> None:
        nonlocal paired
        if (bindings := updated.options.get("lan", {})) != paired:
            paired = bindings
            await coordinator.lan.invalidate()
            await coordinator.async_refresh()

    entry.async_on_unload(entry.add_update_listener(_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_setup_journal(hass, entry)
    coordinator.firmware_alerts = FirmwareAlerts(hass, entry)
    coordinator.firmware_alerts.setup()
    from .panel import add_panel, remove_panel

    await add_panel(hass, entry.entry_id)
    entry.async_on_unload(lambda: remove_panel(hass, entry.entry_id))
    coordinator.start_realtime()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SwitcherCloudConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.inbox.async_close()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: SwitcherCloudConfigEntry) -> None:
    """Remove this account's saved inbox when its configuration is deleted."""
    await inbox_store(hass, entry.entry_id).async_remove()
    await lan_store(hass, entry.entry_id).async_remove()
    await journal_store(hass, entry.entry_id).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SwitcherCloudConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow deleting a device from the UI once it is gone from the account."""
    data = entry.runtime_data.data or {}
    # mix panel lines are keyed DID_Ln but share one device under the bare DID
    known = set(data) | {str(st.get("did")) for st in data.values()}
    return not any(ident[0] == DOMAIN and ident[1] in known for ident in device.identifiers)
