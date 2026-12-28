"""Подготовка и проверка показаний перед отправкой."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal
import math
from typing import Any

from .const import ELECTRICITY, WATER

UNITS = {WATER: "м³", ELECTRICITY: "кВт·ч"}
_FACTORS = {
    WATER: {"m³": 1, "м³": 1, "m3": 1, "L": 0.001, "l": 0.001, "л": 0.001},
    ELECTRICITY: {"kWh": 1, "кВт·ч": 1, "кВт*ч": 1, "Wh": 0.001, "MWh": 1000},
}
_DECIMALS = {WATER: 3, ELECTRICITY: 2}
_LIMIT = {WATER: 100_000, ELECTRICITY: 1_000_000}


class ReadingError(ValueError):
    """Показание нельзя отправить."""


def meter_key(kind: str, meter_id: str) -> str:
    return f"{kind}:{meter_id}"


def convert(kind: str, value: float, unit: str | None) -> float:
    if not math.isfinite(value) or value < 0:
        raise ReadingError("некорректное значение")
    if not unit:
        return value
    factor = _FACTORS[kind].get(unit)
    if factor is None:
        raise ReadingError(f"неподдерживаемая единица «{unit}», нужна {UNITS[kind]}")
    return value * factor


def normalize(kind: str, value: float, fractional: bool, limit: int | None = None) -> float | int:
    digits = _DECIMALS[kind] if fractional else 0
    quantum = Decimal(1).scaleb(-digits)
    result = Decimal(str(value)).quantize(quantum, rounding=ROUND_FLOOR)
    if result >= (limit or _LIMIT[kind]):
        raise ReadingError("значение больше, чем принимает портал")
    return float(result) if digits else int(result)


def fmt(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.3f}".rstrip("0").rstrip(".")


def check(value: float, previous: float | None, max_delta: float) -> None:
    if previous is None:
        raise ReadingError("портал не вернул предыдущее показание")
    if value < previous:
        raise ReadingError(f"{fmt(value)} меньше предыдущего {fmt(previous)}")
    if max_delta and value - previous > max_delta:
        raise ReadingError(f"расход {fmt(value - previous)} больше допустимого {fmt(max_delta)}")


def build_preview(
    portal: dict[str, Any],
    bindings: dict[str, str],
    sources: dict[str, float | str],
    *,
    period: str,
    fractional: bool,
    max_water: float,
    max_power: float,
    mes: bool,
) -> dict[str, Any]:
    """Собрать снимок показаний. sources: ключ счётчика -> значение или текст ошибки."""
    items: list[dict[str, Any]] = []
    skipped: list[str] = []
    done: list[str] = []

    def add(kind: str, meter_id: str, label: str, info: dict, max_delta: float) -> dict | None:
        source = sources.get(meter_key(kind, meter_id), "нет значения")
        try:
            if isinstance(source, str):
                raise ReadingError(source)
            use_mes = kind == ELECTRICITY and mes
            value = normalize(kind, source, fractional and not use_mes, 100_000 if use_mes else None)
            previous = info.get("previous")
            if not use_mes and previous is not None and value < previous <= source:
                value = normalize(kind, source, True)
            check(value, info.get("previous"), max_delta)
        except ReadingError as err:
            skipped.append(f"{label}: {err}")
            return None
        return {
            "kind": kind, "id": meter_id, "label": label,
            "previous": info["previous"], "value": value,
        }

    water = portal.get("water") or {}
    for key in bindings:
        kind, meter_id = key.split(":", 1)
        if kind != WATER:
            continue
        info = water.get(meter_id)
        if info is None:
            skipped.append(f"Вода {meter_id}: {portal.get('water_error') or 'счётчик не найден'}")
            continue
        if info["blocked"]:
            (done if info.get("done") else skipped).append(f"{info['label']}: {info['blocked']}")
            continue
        limit = min(max_water, info["max_delta"]) if info.get("max_delta") else max_water
        if item := add(WATER, meter_id, info["label"], info, limit):
            item.update(counter_id=info["id"], num=info["num"])
            items.append(item)

    power_keys = [k.split(":", 1)[1] for k in bindings if k.startswith(f"{ELECTRICITY}:")]
    power = portal.get("electricity")
    if power_keys:
        if not power:
            skipped.append(f"Электричество: {portal.get('electricity_error') or 'счётчик не найден'}")
        elif power["blocked"]:
            finished = all(t["done"] for t in power["tariffs"].values())
            (done if finished else skipped).append(f"Электричество: {power['blocked']}")
        else:
            pending = {t: i for t, i in power["tariffs"].items() if not i["done"]}
            missing = [t for t in pending if t not in power_keys]
            if missing:
                skipped.append(f"Электричество: не привязан сенсор для {', '.join(missing)}")
            else:
                group = [
                    add(ELECTRICITY, t, f"Электричество {t}", info, max_power)
                    for t, info in pending.items()
                ]
                if all(group):
                    items.extend(group)
                else:
                    skipped.append("Электричество: тарифы отправляются только вместе")

    return {"period": period, "items": items, "skipped": done + skipped, "problems": skipped}


def can_auto_submit(preview: dict[str, Any]) -> bool:
    """Автоотправка допустима, только если все счётчики прошли проверки."""
    return bool(preview["items"]) and not preview["problems"]


def verify_unchanged(preview: dict[str, Any], portal: dict[str, Any], period: str) -> str | None:
    """Перед отправкой убедиться, что данные на портале не изменились."""
    if preview["period"] != period:
        return "сменился расчётный период"
    for item in preview["items"]:
        if item["kind"] == WATER:
            info = (portal.get("water") or {}).get(item["id"])
            blocked = info is None or bool(info["blocked"])
        else:
            power = portal.get("electricity") or {}
            info = (power.get("tariffs") or {}).get(item["id"])
            blocked = info is None or bool(power.get("blocked")) or info["done"]
        if blocked or info["previous"] != item["previous"]:
            return f"{item['label']}: данные на портале изменились"
    return None


def render(preview: dict[str, Any], title: str) -> str:
    lines = [f"Показания счётчиков — {title}", ""]
    for item in preview["items"]:
        unit = UNITS[item["kind"]]
        delta = item["value"] - item["previous"]
        lines.append(
            f"{item['label']}: {fmt(item['previous'])} → {fmt(item['value'])} {unit} (+{fmt(delta)})"
        )
    if not preview["items"]:
        lines.append("Нечего отправлять.")
    if preview["skipped"]:
        lines += ["", "Не будут отправлены:"] + [f"• {s}" for s in preview["skipped"]]
    return "\n".join(lines)
