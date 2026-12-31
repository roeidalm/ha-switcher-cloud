"""Config flow for Switcher Cloud (cloud credentials + reauth)."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .account import (
    Rejected,
    register_account,
    request_reset_code,
    reset_password,
    valid_email,
    valid_nickname,
    valid_password,
)
from .api import SwitcherApiError, SwitcherAuthError, SwitcherClient
from .const import CONF_ACCOUNT, DOMAIN
from .options import ManagementFlow

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): vol.All(
            TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")),
            vol.Length(max=32),  # protocol field is 32 bytes
        ),
        vol.Required(CONF_PASSWORD): vol.All(
            TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
            ),
            vol.Length(max=32),
        ),
    }
)
STEP_REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): vol.All(
            TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
            ),
            vol.Length(max=32),
        ),
    }
)


async def validate_input(hass: HomeAssistant, account: str, password: str) -> dict[str, Any]:
    client = SwitcherClient(account, password)
    try:
        await hass.async_add_executor_job(client.connect)
    except SwitcherAuthError as err:
        raise InvalidAuth from err
    except OSError as err:
        raise CannotConnect from err
    except Exception as err:
        raise CannotConnect from err
    finally:
        await hass.async_add_executor_job(client.close)
    return {"uid": client.uid}


class SwitcherCloudConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Switcher Cloud."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> ManagementFlow:
        return ManagementFlow()

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_login(user_input)
        return self.async_show_menu(step_id="user", menu_options=["login", "register", "reset"])

    async def async_step_reset(self, user_input=None) -> ConfigFlowResult:
        """The code goes to the account owner. No password is stored in this flow."""
        errors = {}
        if user_input is not None:
            account = user_input[CONF_EMAIL].strip()
            if not valid_email(account):
                errors[CONF_EMAIL] = "invalid_email"
            elif user_input.get("send_code") is not True:
                errors["send_code"] = "reset_confirm"
            else:
                try:
                    await self.hass.async_add_executor_job(request_reset_code, account)
                except Rejected as exc:
                    return self.async_abort(
                        reason="rejected", description_placeholders={"code": str(exc.code)}
                    )
                except (OSError, ValueError, SwitcherApiError):
                    return self.async_abort(reason="code_uncertain")
                self._reset_email = account
                return await self.async_step_reset_finish()
        return self.async_show_form(
            step_id="reset",
            errors=errors,
            data_schema=vol.Schema({
                vol.Required(CONF_EMAIL): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
                vol.Required("send_code", default=False): bool,
            }),
            last_step=False,
        )

    async def async_step_reset_finish(self, user_input=None) -> ConfigFlowResult:
        """Require the six-digit code and a repeated password before submitting."""
        errors = {}
        if user_input is not None:
            code, password = user_input["code"], user_input[CONF_PASSWORD]
            if not (len(code) == 6 and code.isascii() and code.isdecimal()):
                errors["code"] = "reset_code"
            elif not valid_password(password):
                errors[CONF_PASSWORD] = "password_length"
            elif password != user_input["repeat_password"]:
                errors["repeat_password"] = "reset_mismatch"
            elif user_input.get("confirm") is not True:
                errors["confirm"] = "reset_confirm"
            else:
                try:
                    await self.hass.async_add_executor_job(
                        reset_password, self._reset_email, code, password
                    )
                except Rejected as exc:
                    return self.async_abort(
                        reason="rejected", description_placeholders={"code": str(exc.code)}
                    )
                except (OSError, ValueError, SwitcherApiError):
                    return self.async_abort(reason="reset_uncertain")
                return self.async_abort(reason="password_reset")
        secret = TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="new-password")
        )
        return self.async_show_form(
            step_id="reset_finish",
            errors=errors,
            data_schema=vol.Schema({
                vol.Required("code"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="one-time-code")
                ),
                vol.Required(CONF_PASSWORD): secret,
                vol.Required("repeat_password"): secret,
                vol.Required("confirm", default=False): bool,
            }),
            last_step=True,
        )

    async def async_step_register(self, user_input=None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            account = user_input[CONF_EMAIL].strip()
            nickname = user_input["nickname"].strip()
            password = user_input[CONF_PASSWORD]
            if not user_input.get("agree"):
                errors["agree"] = "terms_required"
            elif not valid_email(account):
                errors[CONF_EMAIL] = "invalid_email"
            elif not valid_nickname(nickname):
                errors["nickname"] = "nickname"
            elif not valid_password(password):
                errors[CONF_PASSWORD] = "password_length"
            else:
                self._async_abort_entries_match({CONF_ACCOUNT: account})
                try:
                    await self.hass.async_add_executor_job(
                        register_account, account, password, nickname
                    )
                except Rejected as exc:
                    return self.async_abort(
                        reason="rejected", description_placeholders={"code": str(exc.code)}
                    )
                except (OSError, ValueError, SwitcherApiError):
                    return self.async_abort(reason="registration_uncertain")
                self._signup_email = account
                return await self.async_step_activate()
        return self.async_show_form(
            step_id="register",
            description_placeholders={
                "terms_url": "https://switcher.co.il/תנאי-שימוש-באתר/",
                "privacy_url": "https://switcher.co.il/privacy-policy/",
            },
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL)
                    ),
                    vol.Required("nickname"): str,
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD, autocomplete="new-password"
                        )
                    ),
                    vol.Required("agree", default=False): bool,
                }
            ),
        )

    async def async_step_activate(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_login()
        return self.async_show_form(
            step_id="activate",
            data_schema=vol.Schema({}),
            description_placeholders={"email": self._signup_email},
        )

    async def async_step_login(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            account = user_input[CONF_EMAIL].strip()  # keep case: vendor may compare exactly
            password = user_input[CONF_PASSWORD]
            if not account or not password or "\0" in account or "\0" in password:
                errors["base"] = "invalid_auth"
            elif len(account.encode()) > 32 or len(password.encode()) > 32:
                errors["base"] = "too_long"
            else:
                try:
                    info = await validate_input(self.hass, account, password)
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except Exception:
                    _LOGGER.exception("unexpected error")
                    errors["base"] = "unknown"
                else:
                    await self.async_set_unique_id(f"switcher_{info['uid']}")
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=account,
                        data={CONF_ACCOUNT: account, CONF_PASSWORD: password},
                    )
        return self.async_show_form(step_id="login", data_schema=STEP_USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """HA-initiated reauthentication after ConfigEntryAuthFailed."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        account = entry.data[CONF_ACCOUNT]
        if user_input is not None:
            try:
                info = await validate_input(self.hass, account, user_input[CONF_PASSWORD])
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("unexpected error during reauth")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(f"switcher_{info['uid']}")
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={CONF_EMAIL: account},
        )


class CannotConnect(HomeAssistantError):
    """Failure to connect."""


class InvalidAuth(HomeAssistantError):
    """Authentication failure."""
