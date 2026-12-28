"""Сквозная проверка интеграции внутри Home Assistant с подменённым mos.ru."""

import asyncio
import json
import os
import sys
import tempfile
from unittest.mock import patch

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from homeassistant import config_entries, loader  # noqa: E402
from homeassistant.bootstrap import async_setup_hass  # noqa: E402
from homeassistant.core import SupportsResponse  # noqa: E402
from homeassistant.runner import RuntimeConfig  # noqa: E402


def response(body, status=200, url="https://ed.mos.ru/"):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.url = url
    return r


class Portal:
    def __init__(self):
        self.calls = []
        self.water = {"counters": [
            {"counterId": 11, "num": "A1", "typeName": "ХВС", "isActive": True,
             "lastPeriodValue": 100.0, "currentPeriodValue": None, "hasDateTransferred": False,
             "waterConsumptionLimitCount": 5},
            {"counterId": 12, "num": "B2", "typeName": "ГВС", "isActive": True,
             "lastPeriodValue": 50, "currentPeriodValue": None, "hasDateTransferred": False},
        ]}
        self.power = {"meterNumber": "777", "enableTransfer": True, "nameT1": "T1", "nameT2": "T2",
                      "lastMounthValueT1": 1000, "lastMounthValueT2": 500,
                      "currentValueT1": None, "currentValueT2": None}

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if url.endswith("getInfo/"):
            return response({"data": {"addresses": [{"userPlaceId": 5, "fls": 1, "flat": 2, "addressCaption": "Дом"}]}})
        if url.endswith("/addresses"):
            return response({"data": [{"userPlaceId": 5, "accessState": "ACCESSIBLE"}]})
        if url.endswith("getWaterInformation"):
            return response({"data": self.water})
        if url.endswith("getLastIndication/"):
            return response({"data": self.power})
        if url.endswith("addIndicationsList/"):
            for c in kw["json"]["counters"]:
                for w in self.water["counters"]:
                    if w["counterId"] == c["counterId"]:
                        w["currentPeriodValue"] = c["indication"]
            return response({"data": {"result": True}})
        if url.endswith("addIndication/"):
            self.power["currentValueT1"] = kw["params"]["t1"]
            self.power["currentValueT2"] = kw["params"]["t2"]
            return response({"data": {"result": True}})
        return response({"error": "nope"}, 404)


async def main():
    cfg = tempfile.mkdtemp()
    os.symlink(os.path.join(ROOT, "custom_components"), os.path.join(cfg, "custom_components"))
    with open(os.path.join(cfg, "configuration.yaml"), "w") as f:
        f.write("homeassistant:\n  time_zone: Europe/Moscow\n")
    hass = await async_setup_hass(RuntimeConfig(config_dir=cfg, skip_pip=True))
    await hass.async_start()
    from custom_components.mosrumetrics import api, config_flow

    portal = Portal()

    def init(self):
        orig(self)
        self._session.request = portal.request

    orig = api.MosRuClient.__init__
    sent, edits, answers = [], [], []

    async def send(call):
        sent.append(dict(call.data))
        return {"chats": [{"chat_id": 42, "message_id": len(sent)}]}

    async def edit(call):
        edits.append(dict(call.data))

    async def answer(call):
        answers.append(dict(call.data))

    hass.services.async_register("telegram_bot", "send_message", send, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register("telegram_bot", "edit_message", edit)
    hass.services.async_register("telegram_bot", "answer_callback_query", answer)
    bot = config_entries.ConfigEntry(
        version=1, minor_version=1, domain="telegram_bot", title="bot", data={}, options={},
        source="user", unique_id=None, discovery_keys={}, subentries_data=[
            {"data": {"chat_id": 42}, "subentry_type": "allowed_chat_ids", "title": "me", "unique_id": "42"}],
        state=config_entries.ConfigEntryState.NOT_LOADED, disabled_by=config_entries.ConfigEntryDisabler.USER,
    )
    hass.config_entries._entries[bot.entry_id] = bot

    for e, v, u in [("sensor.cold", "105.7", "m³"), ("sensor.hot", "53000", "L"),
                    ("sensor.t1", "1100.4", "kWh"), ("sensor.t2", "540", "kWh")]:
        hass.states.async_set(e, v, {"unit_of_measurement": u})

    with patch.object(api.MosRuClient, "__init__", init), \
         patch.object(api.MosRuClient, "start_qr_session", lambda s: {"link": "https://login.mos.ru/qr"}), \
         patch.object(api.MosRuClient, "poll_qr", lambda s: "needComplete"), \
         patch.object(api.MosRuClient, "complete_qr_auth", lambda s: "done"), \
         patch.object(api.MosRuClient, "authorize_ed", lambda s: None), \
         patch.object(api.MosRuClient, "try_refresh_acst", lambda s: True), \
         patch.object(api.MosRuClient, "restore_session", lambda s, c: None):
        flow = hass.config_entries.flow
        r = await flow.async_init("mosrumetrics", context={"source": "user"})
        assert r["step_id"] == "qr", r
        r = await flow.async_configure(r["flow_id"], {})
        assert r["step_id"] == "meters", r
        labels = [str(k) for k in r["data_schema"].schema]
        print(labels)
        r = await flow.async_configure(r["flow_id"], dict(zip(labels, ["sensor.cold", "sensor.hot", "sensor.t1", "sensor.t2"])))
        assert r["step_id"] == "settings", r
        r = await flow.async_configure(r["flow_id"], {})
        assert r["type"] == "create_entry", r
        await hass.async_block_till_done()
        entry = r["result"]
        assert entry.runtime_data.update_interval.total_seconds() == 45 * 60
        assert entry.state is config_entries.ConfigEntryState.LOADED, entry.state
        print([s.entity_id + "=" + s.state for s in hass.states.async_all() if "mos_ru" in s.entity_id])

        def press(msg, row, col=0, chat=42):
            data = msg["inline_keyboard"][row][col][1]
            cmd, *args = data.split()
            hass.bus.async_fire("telegram_callback", {
                "id": "123", "chat_id": chat, "data": data, "command": cmd, "args": args,
                "message": {"message_id": sent.index(msg) + 1}, "bot": {"config_entry_id": bot.entry_id}})

        hass.bus.async_fire("telegram_command", {"command": "/mosru", "chat_id": 42, "bot": {"config_entry_id": bot.entry_id}})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(sent) == 1, sent
        print(sent[0]["message"])
        press(sent[0], 0, chat=99)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not any(m != "GET" for m, _, _ in portal.calls)

        press(sent[0], 1, 0)  # refresh
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(sent) == 2
        press(sent[0], 0)  # stale
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not any(m != "GET" for m, _, _ in portal.calls)

        press(sent[1], 0)
        press(sent[1], 0)
        await hass.async_block_till_done(wait_background_tasks=True)
        writes = [(m, u, kw) for m, u, kw in portal.calls if m != "GET"]
        assert len(writes) == 2, writes
        assert [c["indication"] for c in writes[0][2]["json"]["counters"]] == [105, 53]
        assert writes[1][2]["params"] == {"userPlaceId": "5", "t1": 1100, "t2": 540}
        print(edits[-1]["message"])

        res = await hass.services.async_call("mosrumetrics", "request_confirmation", {}, blocking=True, return_response=True)
        assert res["items"] == [] and len(res["skipped"]) == 3, res

        o = await hass.config_entries.options.async_init(entry.entry_id)
        labels = [str(k) for k in o["data_schema"].schema]
        o = await hass.config_entries.options.async_configure(o["flow_id"], {labels[0]: "sensor.cold"})
        o = await hass.config_entries.options.async_configure(o["flow_id"], {"notify_day": 0, "update_interval": 120})
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.LOADED
        assert list(entry.options["bindings"]) == ["water:11"]
        assert entry.runtime_data.update_interval.total_seconds() == 120 * 60
        import datetime
        hass.config_entries.async_update_entry(entry, options={**entry.options, "notify_day": 20, "auto_submit": True})
        await hass.async_block_till_done()
        coord = entry.runtime_data
        cold = portal.water["counters"][0]
        cold["currentPeriodValue"] = None
        portal.calls.clear()
        hass.states.async_set("sensor.cold", "500", {"unit_of_measurement": "m³"})
        await coord._on_schedule(datetime.datetime(2027, 1, 20, 10))
        assert not any(m != "GET" for m, _, _ in portal.calls)
        assert sent[-1]["message"].startswith("Автоматическая отправка не выполнена")
        hass.states.async_set("sensor.cold", "110", {"unit_of_measurement": "m³"})
        await coord._on_schedule(datetime.datetime(2027, 2, 20, 10))
        assert cold["currentPeriodValue"] == 110
        assert "Автоматическая отправка:" in edits[-1]["message"]
        assert coord.pending is None
        count = len(sent)
        await coord._on_schedule(datetime.datetime(2027, 2, 20, 10))
        assert len(sent) == count
        mobile = []

        async def phone(call):
            mobile.append(dict(call.data))

        hass.services.async_register("notify", "mobile_app_phone", phone)
        hass.config_entries.async_update_entry(entry, options={**entry.options, "channels": ["mobile"], "mobile_entities": ["notify.mobile_app_phone"]})
        await hass.async_block_till_done()
        coord = entry.runtime_data
        cold["currentPeriodValue"] = None
        portal.calls.clear()
        tg_count = len(sent)
        await coord.async_request_confirmation()
        assert len(sent) == tg_count and mobile[-1]["data"]["actions"][0]["action"].startswith("MOSRUMETRICS_SEND_")
        pid = coord.pending["id"]
        hass.bus.async_fire("mobile_app_notification_action", {"action": f"MOSRUMETRICS_SEND_{pid}"})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert cold["currentPeriodValue"] == 110
        assert "Вода: показания приняты" in mobile[-1]["message"] and coord.pending is None
        hass.bus.async_fire("mobile_app_notification_action", {"action": f"MOSRUMETRICS_SEND_{pid}"})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len([1 for m, _, _ in portal.calls if m != "GET"]) == 1
        hass.config_entries.async_update_entry(entry, options={**entry.options, "mobile_entities": []})
        await hass.async_block_till_done()
        coord = entry.runtime_data
        cold["currentPeriodValue"] = None
        mobile.clear()
        await coord.async_request_confirmation()
        assert mobile and mobile[-1]["data"]["actions"]
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_stop()
    print("OK")


asyncio.run(main())
