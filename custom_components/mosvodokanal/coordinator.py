from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import MvkAuthError, MvkClient, MvkError, build_ssl_context
from .const import CONF_SOURCES, DOMAIN, RETRY_INTERVAL, UPDATE_INTERVAL, WATER_NAMES

_LOGGER = logging.getLogger(__name__)

type MvkConfigEntry = ConfigEntry[MvkCoordinator]


class MvkCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Data maps a contract number to its summary."""

    config_entry: MvkConfigEntry

    def __init__(self, hass: HomeAssistant, entry: MvkConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN,
                         update_interval=UPDATE_INTERVAL)
        self._client: MvkClient | None = None
        # login() replaces the client session
        self._lock = asyncio.Lock()

    async def _get_client(self) -> MvkClient:
        if self._client is None:
            ctx = await self.hass.async_add_executor_job(build_ssl_context)
            data = self.config_entry.data
            self._client = MvkClient(data[CONF_USERNAME], data[CONF_PASSWORD], ctx)
        return self._client

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        if self._client:
            await self._client.close()

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        # stays RETRY_INTERVAL if the fetch fails
        self.update_interval = RETRY_INTERVAL
        async with self._lock:
            data = await self._fetch()
        self.update_interval = UPDATE_INTERVAL
        return data

    async def _fetch(self) -> dict[str, dict[str, Any]]:
        client = await self._get_client()
        try:
            result: dict[str, dict[str, Any]] = {}
            for acc in await client.accounts():
                info: dict[str, Any] = {"account_id": acc.account_id, "contract": acc.contract,
                                        "address": acc.address, "active": acc.active, "meters": {}}
                try:
                    info.update(await client.contract_info(acc.account_id))
                except MvkAuthError:
                    raise
                except MvkError as err:
                    _LOGGER.debug("Contract %s: no contract card: %s", acc.contract, err)
                try:
                    info.update(await client.status(acc.account_id))
                except MvkAuthError:
                    raise
                except MvkError as err:  # terminated contracts lack some reports
                    _LOGGER.debug("Contract %s: no summary: %s", acc.contract, err)
                result[acc.contract] = info
            return result
        except MvkAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except MvkError as err:
            raise UpdateFailed(str(err)) from err

    @property
    def active_contracts(self) -> list[str]:
        return [c for c, d in (self.data or {}).items() if d.get("active")]

    def resolve_contract(self, contract: str | None) -> str:
        if contract:
            if contract not in (self.data or {}):
                raise HomeAssistantError(f"Contract {contract} is not in the cabinet")
            if not self.data[contract].get("active"):
                raise HomeAssistantError(f"Contract {contract} is terminated, readings cannot be sent")
            return contract
        active = self.active_contracts
        if len(active) != 1:
            raise HomeAssistantError(f"Set the contract: {len(active)} active contracts "
                                     f"({', '.join(active) or 'none'})")
        return active[0]

    def readings_from_sources(self, contract: str) -> tuple[dict[str, float], list[str]]:
        sources: dict[str, str] = self.config_entry.options.get(CONF_SOURCES, {}).get(contract, {})
        values, problems = {}, []
        for serial in self.data[contract].get("meters", {}):
            entity_id = sources.get(serial)
            if not entity_id:
                problems.append(f"no sensor is chosen for meter {serial} in the integration options")
                continue
            state = self.hass.states.get(entity_id)
            try:
                values[serial] = float(state.state if state else "")
            except ValueError:
                problems.append(f"{entity_id}: no reading ({state.state if state else 'no such sensor'})")
        return values, problems

    async def async_send(self, contract: str | None, dry_run: bool,
                         readings: dict[str, float] | None = None, notify: bool = True) -> dict[str, Any]:
        contract = self.resolve_contract(contract)
        if readings is None:
            readings, problems = self.readings_from_sources(contract)
            if problems:
                result = {"contract": contract, "dry_run": dry_run, "meters": [],
                          "error": "; ".join(problems)}
                if notify:
                    self._notify(result)
                return result
        client = await self._get_client()
        async with self._lock:
            try:
                result = await client.send_readings(self.data[contract]["account_id"], contract,
                                                    {str(k): float(v) for k, v in readings.items()},
                                                    dry_run=dry_run)
            except MvkAuthError as err:
                self.config_entry.async_start_reauth(self.hass)
                raise HomeAssistantError(f"Mosvodokanal: {err}") from err
            except MvkError as err:
                raise HomeAssistantError(f"Mosvodokanal: {err}") from err
        if notify:
            self._notify(result)
        if not dry_run and result.get("ok"):
            await self.async_request_refresh()
        return result

    def _notify(self, r: dict[str, Any]) -> None:
        if r.get("error"):
            title = "Mosvodokanal: readings not sent"
        elif r.get("dry_run"):
            title = "Mosvodokanal: check only, nothing sent"
        else:
            title = "Mosvodokanal: readings sent"
        lines = [f"Contract {r.get('contract')}"
                 + (f", submission period {r['period_start']} - {r['period_end']}." if r.get("period_start") else ".")]
        if r.get("error"):
            lines.append(f"\n**{r['error']}**\n")
        for m in r.get("meters", []):
            water = WATER_NAMES.get(m.get("water"), m.get("water") or "")
            lines.append(f"- {m['serial']} ({water}): **{m['value']}** m³, was {int(m['prev'] or 0)}")
        resp = r.get("response")
        if isinstance(resp, dict):
            lines.append(f"\nMosvodokanal answer: {resp.get('requestStatus', '?')}"
                         + (f", not accepted: {resp['invalidCount']}" if resp.get("invalidCount") else ""))
        persistent_notification.async_create(self.hass, "\n".join(lines), title,
                                             notification_id=f"{DOMAIN}_{r.get('contract')}")
