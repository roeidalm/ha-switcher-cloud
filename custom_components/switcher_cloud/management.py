"""HA administration actions for Switcher accounts."""

from __future__ import annotations

from functools import partial

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .account import StaleSelection, invitations, respond
from .api import SwitcherApiError, SwitcherAuthError
from .const import DOMAIN
from .coordinator import SwitcherCloudCoordinator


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
            offers, remaining = await hass.async_add_executor_job(invitations, co.client)
            if call.service == "list_invitations":
                return {
                    "invitations": [
                        {
                            "message_id": str(item.message_id),
                            "title": item.title,
                            "content": item.content,
                            "created": item.created,
                        }
                        for item in offers
                    ],
                    "remaining_messages": remaining,
                }
            match = next(
                (offer for offer in offers if str(offer.message_id) == call.data["message_id"]),
                None,
            )
            if not match:
                raise StaleSelection
            await hass.async_add_executor_job(
                partial(respond, co.client, match, accept=call.data["decision"] == "accept")
            )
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
        hass, DOMAIN, "list_invitations", handle, vol.Schema(entry), SupportsResponse.ONLY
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
                vol.Required("decision"): vol.In(["accept", "decline"]),
            }
        ),
        SupportsResponse.OPTIONAL,
    )
