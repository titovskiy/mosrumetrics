# Mos.ru Metrics

Интеграция Home Assistant для передачи показаний счётчиков воды и электричества в личный кабинет mos.ru. Показания уходят на портал только после подтверждения кнопкой в Telegram или в приложении Home Assistant.

## Установка

1. Настройте канал уведомлений. Для Telegram нужна интеграция **Telegram bot** в режиме polling или webhooks (режим broadcast не принимает нажатия кнопок). Для приложения Home Assistant установите его на телефон и войдите в свой Home Assistant.
2. Скопируйте `custom_components/mosrumetrics` в `/config/custom_components/` и перезапустите Home Assistant.
3. Добавьте интеграцию **Mos.ru Metrics**.
4. Отсканируйте QR-код приложением «Госуслуги Москвы», подтвердите вход и нажмите кнопку в окне Home Assistant. При необходимости введите код из SMS или приложения-аутентификатора.
5. Выберите квартиру и привяжите к каждому счётчику и тарифу сенсор с текущим показанием.
6. Выберите, куда отправлять уведомления: Telegram, приложение Home Assistant или оба канала. Для Telegram укажите чат, для приложения — телефоны. Если телефоны не выбраны, уведомление уйдёт на все устройства с приложением. Затем задайте день ежемесячного запроса.

## Как пользоваться

Запрос подтверждения приходит:

- раз в месяц в выбранный день и время (0 — отключить расписание);
- по команде `/mosru` в чате с ботом, если выбран Telegram;
- по кнопке «Запросить отправку показаний» на устройстве интеграции;
- через действие `mosrumetrics.request_confirmation`.

Пример замены существующего уведомления в автоматизации:

```yaml
actions:
  - action: mosrumetrics.request_confirmation
```

В сообщении видны предыдущие и новые показания. Кнопка «Отправить в mos.ru» передаёт именно показанные значения. «Обновить» пересобирает показания, «Пропустить» отменяет запрос. Запрос действует 24 часа и переживает перезапуск Home Assistant.

В Telegram сообщение обновляется после каждого действия. Приложение Home Assistant не умеет менять отправленное уведомление, поэтому результат приходит новым уведомлением.

## Карточка расхода и стоимости

Ниже шаблон карточки Markdown. Она показывает разницу между текущим показанием и последним значением на mos.ru и считает стоимость по тарифу из `input_number`. Состояние сенсора `… на mos.ru` — это последняя передача: если показание за период уже принято, там текущее значение, иначе предыдущее.

Строки таблицы собираются в список и выводятся через `join`. Иначе Jinja оставляет пустые строки, и Markdown обрывает таблицу после первой строки.

Подставьте свои сенсоры и helper-ы. В примере два счётчика ХВС, два ГВС и трёхтарифное электричество. Если в платёжке вода считается вместе с водоотведением, в helper воды укажите сумму двух тарифов.

```yaml
type: markdown
title: Расход с последней передачи
content: |
  {% set rows = [
    {"name": "ХВС 1", "now": "sensor.neptun_smart_water_counter_s2_p1", "portal": "sensor.mosrumetrics_khvs_no63601505_na_mos_ru", "rate": "input_number.stoimost_khvs", "unit": "м³"},
    {"name": "ХВС 2", "now": "sensor.neptun_smart_water_counter_s4_p1", "portal": "sensor.mosrumetrics_khvs_no63601506_na_mos_ru", "rate": "input_number.stoimost_khvs", "unit": "м³"},
    {"name": "ГВС 1", "now": "sensor.neptun_smart_water_counter_s2_p2", "portal": "sensor.mosrumetrics_gvs_no63599658_na_mos_ru", "rate": "input_number.stoimost_gvs", "unit": "м³"},
    {"name": "ГВС 2", "now": "sensor.neptun_smart_water_counter_s4_p2", "portal": "sensor.mosrumetrics_gvs_no63600023_na_mos_ru", "rate": "input_number.stoimost_gvs", "unit": "м³"},
    {"name": "Электричество T1", "now": "sensor.elektrichestvo_pik", "portal": "sensor.mosrumetrics_elektrichestvo_t1_na_mos_ru", "rate": "input_number.stoimost_ee_t1", "unit": "кВт·ч"},
    {"name": "Электричество T2", "now": "sensor.elektrichestvo_night", "portal": "sensor.mosrumetrics_elektrichestvo_t2_na_mos_ru", "rate": "input_number.stoimost_ee_t2", "unit": "кВт·ч"},
    {"name": "Электричество T3", "now": "sensor.elektrichestvo_pp", "portal": "sensor.mosrumetrics_elektrichestvo_t3_na_mos_ru", "rate": "input_number.stoimost_ee_t3", "unit": "кВт·ч"}
  ] %}
  {% set ns = namespace(total=0, lines=[]) %}
  {% for row in rows %}
  {% set raw = states(row.now) %}
  {% set last = states(row.portal) %}
  {% if raw in ['unknown', 'unavailable', 'none'] or last in ['unknown', 'unavailable', 'none'] %}
  {% set ns.lines = ns.lines + ['| ' ~ row.name ~ ' | — | — | — | — |'] %}
  {% else %}
  {% set unit = state_attr(row.now, 'unit_of_measurement') %}
  {% set now = raw | float %}
  {% if unit in ['L', 'l', 'л'] %}{% set now = now / 1000 %}{% endif %}
  {% if unit == 'Wh' %}{% set now = now / 1000 %}{% endif %}
  {% if unit == 'MWh' %}{% set now = now * 1000 %}{% endif %}
  {% set delta = [now - (last | float), 0] | max %}
  {% set cost = delta * (states(row.rate) | float(0)) %}
  {% set ns.total = ns.total + cost %}
  {% set ns.lines = ns.lines + ['| ' ~ row.name ~ ' | ' ~ ('%.3f' | format(now)) ~ ' | ' ~ ('%.3f' | format(last | float)) ~ ' | ' ~ ('%.3f' | format(delta)) ~ ' ' ~ row.unit ~ ' | ' ~ ('%.2f' | format(cost)) ~ ' ₽ |'] %}
  {% endif %}
  {% endfor %}

  | Счётчик | Сейчас | На mos.ru | Расход | Сумма |
  |---|---:|---:|---:|---:|
  {{ ns.lines | join('\n') }}

  **Итого: {{ '%.2f' | format(ns.total) }} ₽**
```

## Автоматическая отправка

В настройках интеграции можно включить «Отправлять автоматически без подтверждения». Тогда в выбранный день показания сразу уходят в mos.ru, если расход по всем счётчикам укладывается в лимиты и остальные проверки пройдены. Результат приходит в выбранные каналы.

Если хотя бы один счётчик превысил лимит, недоступен или не прошёл проверку, вместо автоотправки приходит обычный запрос на подтверждение. Результат автоотправки тоже приходит в выбранные каналы. Ручные запросы всегда требуют подтверждения.

## Проверки

- Показание не может быть меньше предыдущего на портале.
- Расход за период ограничен настройками (по умолчанию 50 м³ и 2000 кВт·ч).
- Сенсор должен обновляться хотя бы раз в 48 часов.
- Литры переводятся в м³, Вт·ч и МВт·ч — в кВт·ч.
- По умолчанию дробная часть отбрасывается.
- Перед отправкой данные портала перечитываются. Если они изменились, отправка отменяется.
- Недоступный счётчик пропускается с указанием причины. Тарифы электричества отправляются только вместе.

## Как это работает

- Вход: QR-авторизация login.mos.ru. Сессия хранится в настройках интеграции и обновляется с заданным в настройках интервалом (по умолчанию 45 минут). Если она истечёт, придёт сообщение в выбранные каналы, а Home Assistant предложит войти заново.
- Вода и электричество: «Электронный дом» (`ed.mos.ru`).
- Если «Электронный дом» не показывает электросчётчик, при настройке можно указать лицевой счёт Мосэнергосбыта и номер счётчика. Тогда электричество передаётся через `www.mos.ru/pgu2/counters`.

API портала неофициальные и могут измениться. Авторизация основана на [hass-mosru-water](https://github.com/kostinos/hass-mosru-water) (MIT).

## Тесты

```bash
docker run --rm -v "$PWD":/w -w /w --entrypoint python3 ghcr.io/home-assistant/home-assistant:2026.7.0 tests/test_logic.py
docker run --rm -v "$PWD":/w -w /w --entrypoint python3 ghcr.io/home-assistant/home-assistant:2026.7.0 tests/test_ha.py
```
