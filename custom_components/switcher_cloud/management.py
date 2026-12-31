"""HA administration actions for Switcher accounts."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .account import StaleSelection
from .api import SwitcherApiError, SwitcherAuthError
from .const import DOMAIN
from .coordinator import SwitcherCloudCoordinator
from .inbox import RelatedDecision


def coordinator_for(hass: HomeAssistant, entry_id: str) -> SwitcherCloudCoordinator:
    entry = hass.config_entries.async_get_entry(entry_id)
    if not entry or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="account_unavailable"
        )
    return entry.runtime_data


@callback
def register_invitations(hass: HomeAssistant) -> None:
    """On-demand admin actions. No inbox text in the recorder or diagnostics."""

    async def handle(call: ServiceCall) -> dict:
        co = coordinator_for(hass, call.data["config_entry_id"])
        try:
            if call.service == "watch_invitations":
                return await co.inbox.async_watch(call.data["action"])
            if call.service == "list_invitations":
                view = await co.inbox.async_list(cached_only=call.data["cached_only"])
                return {
                    "invitations": [
                        {
                            "message_id": str(item.message_id),
                            "title": item.title,
                            "content": item.content,
                            "created": item.created,
                            "saved_only": str(item.message_id) in view.saved,
                            "use_until": view.expires.get(str(item.message_id)),
                            "related": view.related.get(str(item.message_id), []),
                            "recent": view.recent.get(str(item.message_id), []),
                        }
                        for item in view.offers
                    ],
                    "remaining_messages": view.remaining,
                    "last_read": None if call.data["cached_only"] else co.inbox.status()["last_read"],
                }
            await co.inbox.async_respond(
                call.data["message_id"],
                accept=call.data["decision"] == "accept",
                allow_saved=call.data["allow_saved"],
                reviewed_related=frozenset(call.data["reviewed_related"]),
            )
        except RelatedDecision as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="related_changed"
            ) from exc
        except StaleSelection as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="stale"
            ) from exc
        except SwitcherAuthError as exc:
            co.config_entry.async_start_reauth(hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from exc
        except (SwitcherApiError, OSError) as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="account_failed"
            ) from exc
        await co.async_refresh()
        return {"acknowledged": True, "refreshed": co.last_update_success}

    entry = {vol.Required("config_entry_id"): cv.string}
    async_register_admin_service(
        hass,
        DOMAIN,
        "watch_invitations",
        handle,
        vol.Schema({**entry, vol.Required("action"): vol.In(["status", "start", "stop"])}),
        SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "list_invitations",
        handle,
        vol.Schema({**entry, vol.Optional("cached_only", default=False): cv.boolean}),
        SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "respond_to_invitation",
        handle,
        vol.Schema(
            {
                **entry,
                vol.Required("message_id"): vol.All(cv.string, vol.Match(r"^[1-9][0-9]{0,9}$")),
                vol.Optional("allow_saved", default=False): cv.boolean,
                vol.Optional("reviewed_related", default=list): vol.All(
                    [vol.All(cv.string, vol.Match(r"^[1-9][0-9]{0,9}$"))], vol.Length(max=100)
                ),
                vol.Required("decision"): vol.In(["accept", "decline"]),
            }
        ),
        SupportsResponse.OPTIONAL,
    )
