from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .api import Account, MvkAuthError, MvkCaptchaError, MvkClient, MvkError, build_ssl_context
from .const import CONF_SOURCES, DOMAIN, WATER_NAMES
from .coordinator import MvkConfigEntry

USER_SCHEMA = vol.Schema({
    vol.Required(CONF_USERNAME): selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL, autocomplete="username")),
    vol.Required(CONF_PASSWORD): selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD,
                                    autocomplete="current-password")),
})
CAPTCHA_SCHEMA = vol.Schema({vol.Required("captcha"): selector.TextSelector()})


class MvkConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._client: MvkClient | None = None
        self._input: dict[str, Any] = {}

    async def _close(self) -> None:
        if self._client:
            await self._client.close()
        self._client = None

    @callback
    def async_remove(self) -> None:
        if self._client:
            self.hass.async_create_task(self._close())

    async def _login(self, captcha: str = "") -> list[Account] | str:
        """Accounts or an error key. On "captcha" the client keeps its session for the captcha step."""
        if not captcha or self._client is None:
            await self._close()
            ctx = await self.hass.async_add_executor_job(build_ssl_context)
            self._client = MvkClient(self._input[CONF_USERNAME], self._input[CONF_PASSWORD], ctx)
        try:
            await self._client.login(captcha)
            accounts = await self._client.accounts()
        except MvkCaptchaError:
            return "captcha"
        except MvkAuthError:
            error = "invalid_auth"
        except MvkError:
            error = "cannot_connect"
        else:
            await self._close()
            return accounts
        await self._close()
        return error

    async def _submit(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        self._input = user_input
        return await self._handle(await self._login())

    async def _handle(self, result: list[Account] | str) -> ConfigFlowResult:
        if result == "captcha":
            return await self.async_step_captcha()
        if isinstance(result, str):
            return self._credentials_form({"base": result})
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data_updates=self._input)
        if not result:
            return self.async_abort(reason="no_contracts")
        await self.async_set_unique_id(self._input[CONF_USERNAME].lower())
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=self._input[CONF_USERNAME], data=self._input)

    def _credentials_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        step_id = "reauth_confirm" if self.source == SOURCE_REAUTH else "user"
        username = self._input.get(CONF_USERNAME)
        if username is None and self.source == SOURCE_REAUTH:
            username = self._get_reauth_entry().data[CONF_USERNAME]
        return self.async_show_form(step_id=step_id, data_schema=self.add_suggested_values_to_schema(
            USER_SCHEMA, {CONF_USERNAME: username}), errors=errors or {})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._credentials_form()
        return await self._submit(user_input)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._credentials_form()
        await self.async_set_unique_id(user_input[CONF_USERNAME].lower())
        self._abort_if_unique_id_mismatch(reason="wrong_account")
        return await self._submit(user_input)

    async def async_step_captcha(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._login(user_input["captcha"].strip())
            if result != "captcha":
                return await self._handle(result)
            errors["base"] = "invalid_captcha"
        try:
            if self._client is None:
                raise MvkError("no cabinet session")
            content_type, image = await self._client.captcha_image()
        except MvkError:
            await self._close()
            return self._credentials_form({"base": "cannot_connect"})
        url = f"data:{content_type};base64,{base64.b64encode(image).decode()}"
        return self.async_show_form(step_id="captcha", data_schema=CAPTCHA_SCHEMA, errors=errors,
                                    description_placeholders={"captcha": f"![captcha]({url})"})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: MvkConfigEntry) -> OptionsFlow:
        return MvkOptionsFlow()


class MvkOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        data = self.config_entry.runtime_data.data or {}
        active = {c: d for c, d in data.items() if d.get("active")}
        if user_input is not None:
            sources: dict[str, dict[str, str]] = {}
            for key, entity_id in user_input.items():
                contract, _, serial = key.partition("_")
                if entity_id:
                    sources.setdefault(contract, {})[serial] = entity_id
            return self.async_create_entry(data={CONF_SOURCES: sources})
        current = self.config_entry.options.get(CONF_SOURCES, {})
        schema, lines = {}, []
        for contract, d in sorted(active.items()):
            lines.append(f"**Contract {contract}**: {d.get('address', '')}")
            for serial, m in sorted(d.get("meters", {}).items()):
                key = f"{contract}_{serial}"
                schema[vol.Optional(key, description={"suggested_value": current.get(contract, {}).get(serial)})] = \
                    selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
                lines.append(f"- {key}: {WATER_NAMES.get(m.get('water'), m.get('water'))}, "
                             f"accepted {m.get('value')} m³")
        if not schema:
            return self.async_abort(reason="no_active_contracts")
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema),
                                    description_placeholders={"meters": "\n".join(lines)})
