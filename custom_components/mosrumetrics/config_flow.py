"""Мастер настройки mosrumetrics."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .api import MosRuApiError, MosRuAuthError, MosRuClient, place_label
from .const import (
    CONF_AUTO,
    CHANNEL_MOBILE,
    CHANNEL_TELEGRAM,
    CONF_BINDINGS,
    CONF_CHANNELS,
    CONF_MOBILE,
    CONF_COOKIES,
    CONF_DAY,
    CONF_FRACTIONAL,
    CONF_INTERVAL,
    CONF_MAX_POWER,
    CONF_MAX_WATER,
    CONF_MES_ACCOUNT,
    CONF_MES_METER,
    CONF_METERS,
    CONF_PLACE,
    CONF_TELEGRAM,
    CONF_TIME,
    DEFAULT_DAY,
    DEFAULT_MAX_POWER,
    DEFAULT_MAX_WATER,
    DEFAULT_TIME,
    DOMAIN,
    ELECTRICITY,
    UPDATE_MINUTES,
    WATER,
)
from .coordinator import fetch_portal
from .readings import ReadingError, convert, fmt, meter_key

_LOGGER = logging.getLogger(__name__)


def _opt(key: str, value: Any) -> vol.Optional:
    if value in (None, ""):
        return vol.Optional(key)
    return vol.Optional(key, description={"suggested_value": value})


def _meters_from(portal: dict[str, Any]) -> dict[str, str]:
    meters: dict[str, str] = {}
    for meter_id, info in portal["water"].items():
        meters[meter_key(WATER, meter_id)] = f"{info['label']} (сейчас {fmt(info['previous'])} м³)"
    power = portal.get("electricity")
    if power:
        for tariff, info in power["tariffs"].items():
            meters[meter_key(ELECTRICITY, tariff)] = (
                f"Электричество №{power['number']} {tariff} (сейчас {fmt(info['previous'])} кВт·ч)"
            )
    return meters


def _bindings_schema(meters: dict[str, str], bindings: dict[str, str]) -> vol.Schema:
    entity = selector.EntitySelector(
        selector.EntitySelectorConfig(domain=["sensor", "input_number", "number"])
    )
    return vol.Schema({_opt(label, bindings.get(key)): entity for key, label in meters.items()})


def _read_bindings(
    hass: HomeAssistant, meters: dict[str, str], user_input: dict[str, Any]
) -> tuple[dict[str, str], dict[str, str]]:
    bindings: dict[str, str] = {}
    errors: dict[str, str] = {}
    for key, label in meters.items():
        entity_id = user_input.get(label)
        if not entity_id:
            continue
        state = hass.states.get(entity_id)
        if entity_id in bindings.values():
            errors[label] = "duplicate_entity"
        elif state is not None:
            try:
                convert(key.split(":", 1)[0], 0, state.attributes.get("unit_of_measurement"))
            except ReadingError:
                errors[label] = "wrong_unit"
        bindings[key] = entity_id
    if not bindings:
        errors["base"] = "no_bindings"
    power = [k for k in meters if k.startswith(f"{ELECTRICITY}:")]
    chosen = [k for k in power if k in bindings]
    if chosen and len(chosen) != len(power):
        errors["base"] = "all_tariffs"
    return bindings, errors


def _number(low: int, high: int) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(min=low, max=high, step=1, mode=selector.NumberSelectorMode.BOX)
    )


def _settings_schema(opts: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_CHANNELS, default=opts.get(CONF_CHANNELS, [CHANNEL_TELEGRAM])): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=CHANNEL_TELEGRAM, label="Telegram"),
                    selector.SelectOptionDict(value=CHANNEL_MOBILE, label="Приложение Home Assistant"),
                ],
                multiple=True,
                translation_key="channels",
            )
        ),
        _opt(CONF_TELEGRAM, opts.get(CONF_TELEGRAM)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="notify", integration="telegram_bot")
        ),
        _opt(CONF_MOBILE, opts.get(CONF_MOBILE)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="notify", integration="mobile_app", multiple=True)
        ),
        vol.Required(CONF_DAY, default=opts.get(CONF_DAY, DEFAULT_DAY)): _number(0, 28),
        vol.Required(CONF_TIME, default=opts.get(CONF_TIME, DEFAULT_TIME)): selector.TimeSelector(),
        vol.Required(CONF_AUTO, default=opts.get(CONF_AUTO, False)): selector.BooleanSelector(),
        vol.Required(CONF_FRACTIONAL, default=opts.get(CONF_FRACTIONAL, False)): selector.BooleanSelector(),
        vol.Required(CONF_MAX_WATER, default=opts.get(CONF_MAX_WATER, DEFAULT_MAX_WATER)): _number(1, 10000),
        vol.Required(CONF_MAX_POWER, default=opts.get(CONF_MAX_POWER, DEFAULT_MAX_POWER)): _number(1, 100000),
        vol.Required(CONF_INTERVAL, default=opts.get(CONF_INTERVAL, UPDATE_MINUTES)): _number(5, 1440),
    })


class MosRuConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._client = MosRuClient()
        self._qr_link = ""
        self._qr_task: asyncio.Task[str] | None = None
        self._data: dict[str, Any] = {}
        self._bindings: dict[str, str] = {}
        self._places: list[dict] = []
        self._portal: dict[str, Any] = {}
        self._mes_hint: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MosRuOptionsFlow()

    @callback
    def async_remove(self) -> None:
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()

    async def _run(self, func, *args):
        return await self.hass.async_add_executor_job(func, *args)

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        return await self.async_step_qr()

    async def async_step_reauth(self, entry_data: dict) -> ConfigFlowResult:
        return await self.async_step_qr()

    # ── Вход ─────────────────────────────────────────────────────────────

    async def _watch_qr(self) -> str:
        for _ in range(180):
            await asyncio.sleep(1.5)
            try:
                command = await self._run(self._client.poll_qr)
                if command == "needComplete":
                    return await self._run(self._client.complete_qr_auth)
                if command == "needRefresh":
                    return "expired"
            except MosRuAuthError as err:
                _LOGGER.error("Вход в mos.ru не завершён: %s", err)
                return "incomplete"
            except MosRuApiError:
                return "error"
        return "expired"

    async def async_step_qr(self, user_input: dict | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if self._qr_task is None:
            self._client = MosRuClient()
            try:
                self._qr_link = (await self._run(self._client.start_qr_session))["link"]
            except MosRuApiError:
                return self.async_abort(reason="cannot_connect")
            self._qr_task = self.hass.async_create_background_task(self._watch_qr(), "mosru_qr")
        elif user_input is not None:
            await asyncio.wait({self._qr_task}, timeout=15)
            if not self._qr_task.done():
                errors["base"] = "qr_pending"
            else:
                status = self._qr_task.result()
                self._qr_task = None
                if status == "done":
                    return await self._after_login()
                if status == "sms_required":
                    return await self.async_step_delivery()
                if status == "totp_required":
                    return await self.async_step_totp()
                if status == "incomplete":
                    return self.async_abort(reason="login_incomplete")
                if status == "error":
                    return self.async_abort(reason="cannot_connect")
                return await self.async_step_qr_expired()
        return self.async_show_form(
            step_id="qr",
            data_schema=vol.Schema({
                vol.Optional("qr"): selector.QrCodeSelector(
                    selector.QrCodeSelectorConfig(data=self._qr_link, scale=5)
                )
            }),
            errors=errors,
            description_placeholders={"link": self._qr_link},
        )

    async def async_step_qr_expired(self, user_input: dict | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_qr()
        return self.async_show_form(step_id="qr_expired", data_schema=vol.Schema({}))

    async def async_step_delivery(self, user_input: dict | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="delivery", menu_options=["sms", "request_sms"])

    async def async_step_request_sms(self, user_input: dict | None = None) -> ConfigFlowResult:
        try:
            await self._run(self._client.request_sms_code)
        except (MosRuApiError, MosRuAuthError):
            return self.async_show_form(
                step_id="sms", data_schema=vol.Schema({vol.Required("code"): str}),
                errors={"base": "sms_failed"},
            )
        return await self.async_step_sms()

    async def async_step_sms(self, user_input: dict | None = None) -> ConfigFlowResult:
        return await self._code_step("sms", self._client.submit_sms_and_trust, user_input)

    async def async_step_totp(self, user_input: dict | None = None) -> ConfigFlowResult:
        return await self._code_step("totp", self._client.submit_totp, user_input)

    async def _code_step(self, step: str, submit, user_input: dict | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._run(submit, user_input["code"].strip())
            except MosRuAuthError:
                errors["code"] = "invalid_code"
            except MosRuApiError:
                return self.async_abort(reason="cannot_connect")
            else:
                return await self._after_login()
        return self.async_show_form(
            step_id=step, data_schema=vol.Schema({vol.Required("code"): str}), errors=errors
        )

    async def _after_login(self) -> ConfigFlowResult:
        try:
            await self._run(self._client.authorize_ed)
            self._places = await self._run(self._client.list_places)
        except (MosRuApiError, MosRuAuthError) as err:
            _LOGGER.error("Не удалось открыть «Электронный дом»: %s", err)
            return self.async_abort(reason="cannot_connect")
        if self.source == "reauth":
            entry = self._get_reauth_entry()
            if entry.data[CONF_PLACE] not in {p["user_place_id"] for p in self._places}:
                return self.async_abort(reason="wrong_account")
            return self.async_update_reload_and_abort(
                entry, data_updates={CONF_COOKIES: self._client.get_session_cookies()}
            )
        if not self._places:
            return self.async_abort(reason="no_places")
        if len(self._places) == 1:
            return await self._select_place(self._places[0]["user_place_id"])
        return await self.async_step_place()

    # ── Квартира и счётчики ──────────────────────────────────────────────

    async def async_step_place(self, user_input: dict | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._select_place(user_input[CONF_PLACE])
        options = [
            selector.SelectOptionDict(value=p["user_place_id"], label=place_label(p))
            for p in self._places
        ]
        return self.async_show_form(step_id="place", data_schema=vol.Schema({
            vol.Required(CONF_PLACE): selector.SelectSelector(selector.SelectSelectorConfig(options=options))
        }))

    async def _select_place(self, place_id: str) -> ConfigFlowResult:
        await self.async_set_unique_id(place_id)
        self._abort_if_unique_id_configured()
        self._data[CONF_PLACE] = place_id
        place = next(p for p in self._places if p["user_place_id"] == place_id)
        self._title = place.get("address") or place_label(place)
        try:
            self._portal = await self._run(fetch_portal, self._client, place_id, None)
        except (MosRuApiError, MosRuAuthError) as err:
            _LOGGER.error("Не удалось получить счётчики: %s", err)
            return self.async_abort(reason="cannot_connect")
        if not self._portal.get("electricity"):
            try:
                accounts = await self._run(self._client.list_mes_accounts)
                self._mes_hint = accounts[0] if accounts else {}
            except (MosRuApiError, MosRuAuthError):
                self._mes_hint = {}
            return await self.async_step_mes()
        return await self.async_step_meters()

    async def async_step_mes(self, user_input: dict | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            account = (user_input.get(CONF_MES_ACCOUNT) or "").strip()
            meter = (user_input.get(CONF_MES_METER) or "").strip()
            if not account and not meter:
                return await self.async_step_meters()
            try:
                self._portal["electricity"] = await self._run(
                    self._client.get_mes_electricity, account, meter
                )
            except (MosRuApiError, MosRuAuthError) as err:
                _LOGGER.warning("Электросчётчик не найден: %s", err)
                errors["base"] = "mes_not_found"
                self._mes_hint = {"account": account, "meter": meter}
            else:
                self._data.update({CONF_MES_ACCOUNT: account, CONF_MES_METER: meter})
                return await self.async_step_meters()
        return self.async_show_form(
            step_id="mes",
            data_schema=vol.Schema({
                _opt(CONF_MES_ACCOUNT, self._mes_hint.get("account")): str,
                _opt(CONF_MES_METER, self._mes_hint.get("meter")): str,
            }),
            errors=errors,
            description_placeholders={"reason": self._portal.get("electricity_error") or "—"},
        )

    async def async_step_meters(self, user_input: dict | None = None) -> ConfigFlowResult:
        meters = _meters_from(self._portal)
        if not meters:
            return self.async_abort(reason="no_meters")
        errors: dict[str, str] = {}
        if user_input is not None:
            self._bindings, errors = _read_bindings(self.hass, meters, user_input)
            if not errors:
                self._data[CONF_METERS] = meters
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="meters", data_schema=_bindings_schema(meters, self._bindings), errors=errors
        )

    async def async_step_settings(self, user_input: dict | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title=self._title,
                data={**self._data, CONF_COOKIES: self._client.get_session_cookies()},
                options={**user_input, CONF_BINDINGS: self._bindings},
            )
        return self.async_show_form(step_id="settings", data_schema=_settings_schema({}))


class MosRuOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._bindings: dict[str, str] | None = None

    def _meters(self) -> dict[str, str]:
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is not None and coordinator.data:
            if meters := _meters_from(coordinator.data):
                return {**self.config_entry.data.get(CONF_METERS, {}), **meters}
        return dict(self.config_entry.data.get(CONF_METERS, {}))

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        meters = self._meters()
        errors: dict[str, str] = {}
        current = self.config_entry.options.get(CONF_BINDINGS, {})
        if user_input is not None:
            current, errors = _read_bindings(self.hass, meters, user_input)
            if not errors:
                self._bindings = current
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="init", data_schema=_bindings_schema(meters, current), errors=errors
        )

    async def async_step_settings(self, user_input: dict | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**user_input, CONF_BINDINGS: self._bindings})
        return self.async_show_form(
            step_id="settings", data_schema=_settings_schema(dict(self.config_entry.options))
        )
