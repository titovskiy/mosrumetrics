"""Координатор: сессия mos.ru, предпросмотр и подтверждение в уведомлениях."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import logging
import secrets
import time
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util, slugify

from .api import (
    MosRuApiError,
    MosRuAuthError,
    MosRuClient,
    MosRuTemporaryError,
    submission_period,
)
from .const import (
    CALLBACK_PREFIX,
    CHANNEL_MOBILE,
    CHANNEL_TELEGRAM,
    MOBILE_PREFIX,
    COMMAND,
    CONF_AUTO,
    CONF_BINDINGS,
    CONF_COOKIES,
    CONF_DAY,
    CONF_FRACTIONAL,
    CONF_INTERVAL,
    CONF_MAX_POWER,
    CONF_CHANNELS,
    CONF_MOBILE,
    CONF_MAX_WATER,
    CONF_MES_ACCOUNT,
    CONF_MES_METER,
    CONF_PLACE,
    CONF_TELEGRAM,
    CONF_TIME,
    DEFAULT_DAY,
    DEFAULT_MAX_POWER,
    DEFAULT_MAX_WATER,
    DEFAULT_TIME,
    DOMAIN,
    ED_REFRESH_SECONDS,
    ELECTRICITY,
    PREVIEW_TTL,
    STALE_SENSOR,
    UPDATE_MINUTES,
    WATER,
)
from .readings import ReadingError, build_preview, can_auto_submit, convert, render, verify_unchanged

_LOGGER = logging.getLogger(__name__)
_MOSCOW = ZoneInfo("Europe/Moscow")


def _today() -> date:
    return dt_util.now(_MOSCOW).date()


def fetch_portal(
    client: MosRuClient, place_id: str, mes: tuple[str, str] | None
) -> dict[str, Any]:
    """Прочитать воду и электричество; недоступность одного раздела не мешает другому."""
    result: dict[str, Any] = {"water": {}, "electricity": None}
    errors: list[MosRuApiError] = []
    try:
        result["water"] = client.get_water(place_id)
    except MosRuApiError as err:
        errors.append(err)
        result["water_error"] = str(err)
    try:
        result["electricity"] = (
            client.get_mes_electricity(*mes) if mes else client.get_electricity(place_id)
        )
    except MosRuApiError as err:
        errors.append(err)
        result["electricity_error"] = str(err)
    for err in errors:
        if isinstance(err, MosRuTemporaryError):
            raise err
    return result


class MosRuCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Одна запись — одна квартира."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN,
            update_interval=timedelta(minutes=int(entry.options.get(CONF_INTERVAL, UPDATE_MINUTES))),
        )
        self._client = MosRuClient()
        self._client.restore_session(entry.data.get(CONF_COOKIES) or [])
        self._ed_at: float | None = None
        self._lock = asyncio.Lock()
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self._state: dict[str, Any] = {}
        self._busy: set[str] = set()
        self.place_id: str = entry.data[CONF_PLACE]
        account, meter = entry.data.get(CONF_MES_ACCOUNT), entry.data.get(CONF_MES_METER)
        self.mes = (account, meter) if account and meter else None

    @property
    def options(self) -> dict[str, Any]:
        return dict(self.config_entry.options)

    @property
    def last_result(self) -> str:
        return self._state.get("last_result") or "—"

    @property
    def pending(self) -> dict[str, Any] | None:
        preview = self._state.get("pending")
        if preview and time.time() - preview["created"] <= PREVIEW_TTL:
            return preview
        return None

    async def async_start(self) -> None:
        self._state = await self._store.async_load() or {}
        entry = self.config_entry
        entry.async_on_unload(self.hass.bus.async_listen("telegram_callback", self._on_callback))
        entry.async_on_unload(self.hass.bus.async_listen("telegram_command", self._on_command))
        entry.async_on_unload(self.hass.bus.async_listen("mobile_app_notification_action", self._on_mobile))
        if int(self.options.get(CONF_DAY, DEFAULT_DAY)):
            at = dt_util.parse_time(self.options.get(CONF_TIME, DEFAULT_TIME))
            if at:
                entry.async_on_unload(async_track_time_change(
                    self.hass, self._on_schedule, hour=at.hour, minute=at.minute, second=0
                ))

    # ── Работа с порталом ────────────────────────────────────────────────

    def _ensure_session(self, force: bool = False) -> None:
        if not self._client.try_refresh_acst():
            raise MosRuAuthError("Сессия mos.ru истекла")
        if force or self._ed_at is None or time.monotonic() - self._ed_at > ED_REFRESH_SECONDS:
            self._client.authorize_ed()
            self._ed_at = time.monotonic()

    def _fetch(self) -> dict[str, Any]:
        self._ensure_session()
        try:
            return fetch_portal(self._client, self.place_id, self.mes)
        except MosRuAuthError:
            self._ensure_session(force=True)
            return fetch_portal(self._client, self.place_id, self.mes)

    async def _run(self, func, *args):
        try:
            return await self.hass.async_add_executor_job(func, *args)
        finally:
            cookies = self._client.get_session_cookies()
            if cookies and cookies != self.config_entry.data.get(CONF_COOKIES):
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data={**self.config_entry.data, CONF_COOKIES: cookies}
                )

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._lock:
            try:
                return await self._run(self._fetch)
            except MosRuAuthError as err:
                await self._notify_auth()
                raise ConfigEntryAuthFailed(str(err)) from err
            except MosRuTemporaryError as err:
                if self.data:
                    _LOGGER.warning("mos.ru временно недоступен: %s", err)
                    return self.data
                raise UpdateFailed(str(err)) from err
            except MosRuApiError as err:
                raise UpdateFailed(str(err)) from err

    async def _fresh(self) -> dict[str, Any]:
        try:
            data = await self._run(self._fetch)
        except MosRuAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError("Сессия mos.ru истекла. Войдите заново в Home Assistant.") from err
        except MosRuApiError as err:
            raise HomeAssistantError(f"mos.ru: {err}") from err
        self.async_set_updated_data(data)
        return data

    def _sources(self) -> dict[str, float | str]:
        sources: dict[str, float | str] = {}
        for key, entity_id in self.options.get(CONF_BINDINGS, {}).items():
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable", ""):
                sources[key] = f"сенсор {entity_id} недоступен"
                continue
            age = (dt_util.utcnow() - state.last_reported).total_seconds()
            if state.domain == "sensor" and age > STALE_SENSOR:
                sources[key] = f"сенсор {entity_id} не обновлялся больше 48 часов"
                continue
            try:
                sources[key] = convert(
                    key.split(":", 1)[0], float(state.state),
                    state.attributes.get("unit_of_measurement"),
                )
            except ReadingError as err:
                sources[key] = str(err)
            except ValueError:
                sources[key] = f"сенсор {entity_id} вернул не число"
        return sources

    # ── Предпросмотр и отправка ──────────────────────────────────────────

    def _build(self, portal: dict[str, Any]) -> dict[str, Any]:
        opts = self.options
        return build_preview(
            portal, opts.get(CONF_BINDINGS, {}), self._sources(),
            period=submission_period(_today()),
            fractional=bool(opts.get(CONF_FRACTIONAL, False)),
            max_water=float(opts.get(CONF_MAX_WATER, DEFAULT_MAX_WATER)),
            max_power=float(opts.get(CONF_MAX_POWER, DEFAULT_MAX_POWER)),
            mes=self.mes is not None,
        )

    async def async_auto_submit(self) -> None:
        """Плановая отправка без подтверждения; при любой проблеме — обычный запрос."""
        async with self._lock:
            try:
                portal = await self._fresh()
            except HomeAssistantError as err:
                await self._send(f"Не удалось подготовить показания: {err}")
                raise
            preview = self._build(portal)
            if can_auto_submit(preview):
                old = self._state.pop("pending", None)
                if old:
                    await self._edit(old, render(old, self.config_entry.title) + "\n\nЗаменено автоматической отправкой.")
                await self._save()
                text = render(preview, self.config_entry.title)
                sent = await self._send(text + "\n\n⏳ Отправляю автоматически…")
                preview.update(chat_id=sent.get("chat_id"), message_id=sent.get("message_id"))
                await self._deliver(preview, "Автоматическая отправка:")
                return
        await self.async_request_confirmation(
            note="Автоматическая отправка не выполнена: есть проблемы с показаниями."
            if preview["problems"] else ""
        )

    async def async_request_confirmation(self, note: str = "") -> dict[str, Any]:
        async with self._lock:
            try:
                portal = await self._fresh()
            except HomeAssistantError as err:
                await self._send(f"Не удалось подготовить показания: {err}")
                raise
            preview = self._build(portal)
            old = self._state.get("pending")
            if old:
                await self._edit(old, render(old, self.config_entry.title) + "\n\nЗаменено новым запросом.")
            preview.update(id=secrets.token_hex(6), created=time.time())
            text = render(preview, self.config_entry.title)
            if note:
                text = f"{note}\n\n{text}"
            buttons = [[("🔄 Обновить", self._cb("refresh", preview)), ("✖ Пропустить", self._cb("skip", preview))]]
            if preview["items"]:
                text += "\n\nОтправить эти показания в личный кабинет mos.ru?"
                buttons.insert(0, [("✅ Отправить в mos.ru", self._cb("send", preview))])
            sent = await self._send(text, buttons)
            preview.update(chat_id=sent.get("chat_id"), message_id=sent.get("message_id"))
            self._state["pending"] = preview
            await self._save()
            return {"preview_id": preview["id"], "items": preview["items"], "skipped": preview["skipped"]}

    async def async_confirm(self, preview_id: str) -> str:
        async with self._lock:
            preview = self.pending
            if not preview or preview["id"] != preview_id:
                raise HomeAssistantError("Запрос устарел. Запросите показания заново.")
            if not preview["items"]:
                raise HomeAssistantError("Нечего отправлять.")
            portal = await self._fresh()
            if problem := verify_unchanged(preview, portal, submission_period(_today())):
                self._state.pop("pending", None)
                await self._save()
                raise HomeAssistantError(f"Отправка отменена: {problem}. Запросите показания заново.")

            # Запрос одноразовый: повторное нажатие не отправит показания ещё раз.
            self._state.pop("pending", None)
            await self._save()
            await self._edit(preview, render(preview, self.config_entry.title) + "\n\n⏳ Отправляю…")
            return await self._deliver(preview)

    async def _deliver(self, preview: dict[str, Any], heading: str = "") -> str:
        results: list[str] = []
        water = [i for i in preview["items"] if i["kind"] == WATER]
        power = [i for i in preview["items"] if i["kind"] == ELECTRICITY]
        if water:
            counters = [
                {"counterId": i["counter_id"], "num": i["num"], "indication": i["value"]}
                for i in water
            ]
            results.append(await self._submit(
                "Вода", self._client.send_water, self.place_id, preview["period"], counters
            ))
        if power:
            values = {i["id"]: i["value"] for i in power}
            if self.mes:
                results.append(await self._submit(
                    "Электричество", self._client.send_mes_electricity, *self.mes, values
                ))
            else:
                results.append(await self._submit(
                    "Электричество", self._client.send_electricity, self.place_id, values
                ))
        summary = "\n".join(results)
        self._state["last_result"] = f"{dt_util.now().strftime('%d.%m.%Y %H:%M')}: {summary}"
        await self._save()
        footer = f"{heading}\n{summary}" if heading else summary
        text = render(preview, self.config_entry.title) + "\n\n" + footer
        if preview.get("message_id"):
            await self._edit(preview, text)
        else:
            await self._send(text)
        try:
            self.async_set_updated_data(await self._run(self._fetch))
        except (MosRuApiError, MosRuAuthError):
            self.async_update_listeners()
        return summary

    async def _submit(self, label: str, func, *args) -> str:
        try:
            await self._run(func, *args)
        except MosRuTemporaryError as err:
            return f"⚠️ {label}: результат неизвестен ({err}). Проверьте в личном кабинете."
        except (MosRuApiError, MosRuAuthError) as err:
            return f"❌ {label}: {err}"
        return f"✅ {label}: показания приняты"

    async def async_cancel(self, preview_id: str) -> None:
        async with self._lock:
            preview = self._state.get("pending")
            if not preview or preview["id"] != preview_id:
                return
            self._state.pop("pending")
            await self._save()
            await self._edit(preview, render(preview, self.config_entry.title) + "\n\nОтправка пропущена.")

    async def _save(self) -> None:
        await self._store.async_save(self._state)
        self.async_update_listeners()

    # ── Уведомления ──────────────────────────────────────────────────────

    def _cb(self, action: str, preview: dict[str, Any]) -> str:
        return f"{CALLBACK_PREFIX} {action} {preview['id']}"

    def _channels(self) -> list[str]:
        opts = self.options
        if channels := opts.get(CONF_CHANNELS):
            return list(channels)
        # Записи до появления выбора канала отправляли в Telegram.
        return [CHANNEL_TELEGRAM] if self.hass.services.has_service("telegram_bot", "send_message") else []

    def _tg_target(self) -> dict[str, Any] | None:
        if CHANNEL_TELEGRAM not in self._channels():
            return None
        if not self.hass.services.has_service("telegram_bot", "send_message"):
            return None
        entity_id = self.options.get(CONF_TELEGRAM)
        return {"entity_id": entity_id} if entity_id else {}

    def _mobile_service(self, entity_id: str) -> str | None:
        """Сущность телефона → действие notify.mobile_app_*, которому можно передать кнопки."""
        domain, _, name = entity_id.partition(".")
        if domain == "notify" and name.startswith("mobile_app_") and self.hass.services.has_service(domain, name):
            return entity_id
        reg = er.async_get(self.hass).async_get(entity_id)
        entry = self.hass.config_entries.async_get_entry(reg.config_entry_id) if reg and reg.config_entry_id else None
        device = (entry.data.get("device_name") if entry and entry.domain == "mobile_app" else None)
        if not device:
            return None
        service = f"mobile_app_{slugify(device)}"
        return f"notify.{service}" if self.hass.services.has_service("notify", service) else None

    def _mobile_targets(self) -> list[str]:
        if CHANNEL_MOBILE not in self._channels():
            return []
        chosen = list(self.options.get(CONF_MOBILE) or [])
        if not chosen:
            return [
                f"notify.{name}"
                for name in self.hass.services.async_services().get("notify", {})
                if name.startswith("mobile_app_")
            ]
        targets: list[str] = []
        for entity_id in chosen:
            if service := self._mobile_service(entity_id):
                if service not in targets:
                    targets.append(service)
        return targets

    def _bot_entry_id(self) -> str | None:
        entity_id = self.options.get(CONF_TELEGRAM)
        if entity_id:
            entry = er.async_get(self.hass).async_get(entity_id)
            return entry.config_entry_id if entry else None
        entries = self.hass.config_entries.async_entries("telegram_bot")
        return entries[0].entry_id if len(entries) == 1 else None

    def _chat_id(self) -> int | None:
        bot = self._bot_entry_id()
        entry = self.hass.config_entries.async_get_entry(bot) if bot else None
        if entry is None:
            return None
        entity_id = self.options.get(CONF_TELEGRAM)
        if entity_id:
            reg = er.async_get(self.hass).async_get(entity_id)
            sub = entry.subentries.get(reg.config_subentry_id) if reg else None
        else:
            sub = next(iter(entry.subentries.values()), None)
        return int(sub.data["chat_id"]) if sub and "chat_id" in sub.data else None

    async def _send(self, text: str, buttons: list | None = None) -> dict[str, Any]:
        """Отправить во все выбранные каналы. Возвращает данные сообщения Telegram."""
        sent: dict[str, Any] = {}
        delivered = False
        errors: list[str] = []
        if (target := self._tg_target()) is not None:
            data: dict[str, Any] = {**target, "message": text, "parse_mode": "plain_text"}
            if buttons:
                data["inline_keyboard"] = [[list(b) for b in row] for row in buttons]
            try:
                response = await self.hass.services.async_call(
                    "telegram_bot", "send_message", data, blocking=True, return_response=True
                )
                sent = dict(((response or {}).get("chats") or [{}])[0])
                delivered = True
            except HomeAssistantError as err:
                errors.append(f"Telegram: {err}")
        preview_id = buttons[0][0][1].split()[2] if buttons else None
        actions = []
        if buttons:
            actions = [
                {"action": f"{MOBILE_PREFIX}{cb.split()[1].upper()}_{preview_id}", "title": label}
                for row in buttons for label, cb in row
            ]
        for entity_id in self._mobile_targets():
            domain, service = entity_id.split(".", 1)
            data = {"title": "Mos.ru Metrics", "message": text, "data": {"tag": f"{DOMAIN}_{self.config_entry.entry_id}"}}
            if actions:
                data["data"]["actions"] = actions
            try:
                await self.hass.services.async_call(domain, service, data, blocking=True)
                delivered = True
            except HomeAssistantError as err:
                errors.append(f"{entity_id}: {err}")
        if not delivered:
            if errors:
                raise HomeAssistantError("; ".join(errors))
            persistent_notification.async_create(
                self.hass, text, title="Mos.ru Metrics", notification_id=f"{DOMAIN}_{self.config_entry.entry_id}"
            )
        for err in errors:
            _LOGGER.warning("Уведомление не отправлено: %s", err)
        return sent

    async def _edit(self, preview: dict[str, Any], text: str) -> None:
        target = self._tg_target()
        if target is not None and preview.get("message_id"):
            try:
                await self.hass.services.async_call("telegram_bot", "edit_message", {
                    **target, "message_id": preview["message_id"], "message": text,
                    "parse_mode": "plain_text",
                }, blocking=True)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Не удалось обновить сообщение Telegram: %s", err)
        if self._mobile_targets():
            # Уведомление приложения нельзя отредактировать — отправляем новое.
            try:
                await self._send_mobile_only(text)
            except HomeAssistantError as err:
                _LOGGER.warning("Не удалось обновить уведомление приложения: %s", err)

    async def _send_mobile_only(self, text: str) -> None:
        for entity_id in self._mobile_targets():
            domain, service = entity_id.split(".", 1)
            await self.hass.services.async_call(domain, service, {
                "title": "Mos.ru Metrics", "message": text,
                "data": {"tag": f"{DOMAIN}_{self.config_entry.entry_id}"},
            }, blocking=True)

    async def _answer(self, event: Event, text: str) -> None:
        data: dict[str, Any] = {"callback_query_id": event.data["id"], "message": text}
        if bot := (event.data.get("bot") or {}).get("config_entry_id"):
            data["config_entry_id"] = bot
        try:
            await self.hass.services.async_call("telegram_bot", "answer_callback_query", data, blocking=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("answer_callback_query: %s", err)

    async def _notify_auth(self) -> None:
        if self._state.get("auth_notified") == _today().isoformat():
            return
        self._state["auth_notified"] = _today().isoformat()
        await self._store.async_save(self._state)
        try:
            await self._send("Сессия mos.ru истекла. Войдите заново в настройках интеграции Mos.ru Metrics.")
        except HomeAssistantError:
            pass

    def _from_my_bot(self, event: Event) -> bool:
        bot = (event.data.get("bot") or {}).get("config_entry_id")
        mine = self._bot_entry_id()
        return mine is not None and bot == mine

    @callback
    def _on_callback(self, event: Event) -> None:
        if event.data.get("command") != CALLBACK_PREFIX or not self._from_my_bot(event):
            return
        args = event.data.get("args") or []
        if len(args) != 2:
            return
        preview = self._state.get("pending")
        if not preview or preview["id"] != args[1]:
            # Чужие записи интеграции и уже обработанные запросы.
            if event.data.get("chat_id") == self._chat_id() and not self._owned_elsewhere(args[1]):
                self.config_entry.async_create_background_task(
                    self.hass, self._answer(event, "Запрос уже обработан или устарел"), "mosru_answer"
                )
            return
        message = event.data.get("message") or {}
        if event.data.get("chat_id") != preview.get("chat_id") or message.get("message_id") != preview.get("message_id"):
            return
        if args[1] in self._busy:
            return
        self._busy.add(args[1])
        self.config_entry.async_create_background_task(
            self.hass, self._handle(event, args[0], args[1]), "mosru_callback"
        )

    def _owned_elsewhere(self, preview_id: str) -> bool:
        for other in self.hass.config_entries.async_loaded_entries(DOMAIN):
            pending = other.runtime_data._state.get("pending")
            if pending and pending["id"] == preview_id:
                return True
        return False

    async def _handle(self, event: Event | None, action: str, preview_id: str) -> None:
        if event is not None:
            await self._answer(event, {"send": "Отправляю…", "refresh": "Обновляю…"}.get(action, "Пропущено"))
        try:
            if action == "send":
                await self.async_confirm(preview_id)
            elif action == "refresh":
                await self.async_request_confirmation()
            elif action == "skip":
                await self.async_cancel(preview_id)
        except HomeAssistantError as err:
            if action == "send":
                await self._send(str(err))
        finally:
            self._busy.discard(preview_id)

    @callback
    def _on_mobile(self, event: Event) -> None:
        action_id = str(event.data.get("action") or "")
        if not action_id.startswith(MOBILE_PREFIX):
            return
        action, _, preview_id = action_id[len(MOBILE_PREFIX):].lower().partition("_")
        preview = self._state.get("pending")
        if not preview or preview["id"] != preview_id or preview_id in self._busy:
            return
        self._busy.add(preview_id)
        self.config_entry.async_create_background_task(
            self.hass, self._handle(None, action, preview_id), "mosru_mobile"
        )

    @callback
    def _on_command(self, event: Event) -> None:
        command = str(event.data.get("command") or "").split("@", 1)[0]
        if command != COMMAND or not self._from_my_bot(event):
            return
        if event.data.get("chat_id") != self._chat_id():
            return
        self.config_entry.async_create_background_task(self.hass, self._safe_request(), "mosru_command")

    async def _safe_request(self) -> None:
        try:
            await self.async_request_confirmation()
        except HomeAssistantError as err:
            _LOGGER.warning("Запрос подтверждения не отправлен: %s", err)

    async def _on_schedule(self, now) -> None:
        day = int(self.options.get(CONF_DAY, DEFAULT_DAY))
        month = now.strftime("%Y-%m")
        if now.day != day or self._state.get("notified_month") == month:
            return
        auto = bool(self.options.get(CONF_AUTO, False))
        if auto:
            # Отмечаем месяц заранее, чтобы автоотправка не повторилась.
            self._state["notified_month"] = month
            await self._save()
        try:
            if auto:
                await self.async_auto_submit()
            else:
                await self.async_request_confirmation()
        except HomeAssistantError as err:
            _LOGGER.warning("Плановая отправка не выполнена: %s", err)
            return
        self._state["notified_month"] = month
        await self._save()
