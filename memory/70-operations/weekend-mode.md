---
tags: [operations, telegram, weekend]
status: active
source: [goldbot/weekend.py, goldbot/telegram.py, goldbot/hourly.py, goldbot/news.py, run_hourly.py, goldbot/micro.py, goldbot/scalper.py]
updated: 2026-12-12
---

# Weekend Mode

Цель: в субботу и воскресенье бот не торгует, не считает отчёты и **не пишет
в Telegram**. Лишние сообщения в выходные не нужны.

## Как определяется выходной

- По умолчанию — `Europe/Moscow`.
- Проверка: `goldbot/weekend.py` → `is_weekend()` / `weekend_now()`.
- Секции могут отключить проверку: `skip_weekend: false`.
- Свой пояс: `tz` (hourly/daily/news) или `weekend_tz` (telegram).

## Что блокируется

| Компонент | Поведение |
|---|---|
| `TelegramBot.send` / `send_photo` / `broadcast` | Не отправляют в выходные, если `telegram.skip_weekend = true` (по умолчанию). |
| `run_hourly --loop` | Не считает и не отправляет 30/60-минутные отчёты; итоги дня переносятся. |
| `run_hourly --once` | Может посчитать, но `TelegramBot` не отправит сообщение в выходной. |
| `run_news --loop` | Уже пропускал выходные (`news.skip_weekend`). |
| `news.send_daily` | Теперь блокирует и ручной `--once`/`--resend` в выходной. |
| `micro` / `scalper` | Уже имеют `skip_weekend: true`. |
| `run_tick_recorder` | Не пишет в выходные (серверная проверка). |

## Что остаётся доступным

- `run_hourly --once --no-telegram` — только консоль/картинка.
- `run_news --once --print` — только текст, без отправки.
- `telegram_setup.py` — прямой `TelegramBot(...)` с `skip_weekend=False`,
  поэтому настройка не блокируется.

## Конфиг

```json
"telegram": { "skip_weekend": true, "weekend_tz": "Europe/Moscow" },
"hourly":   { "skip_weekend": true, "tz": "Europe/Moscow" },
"daily":    { "skip_weekend": true, "tz": "Europe/Moscow" },
"news":     { "skip_weekend": true, "tz": "Europe/Moscow" }
```

Если нужно снова разрешить сообщения в выходные — поставить
`skip_weekend: false` в нужной секции (или `telegram.skip_weekend = false`).

## Проверка

```powershell
py -3.13 -c "from datetime import datetime; from goldbot.weekend import is_weekend; print(is_weekend('Europe/Moscow', datetime(2026,12,12,12,0)))"
```

Ожидаемо: `True` для субботы, `False` для понедельника.

## Связанные заметки

[[runbooks]] · [[processes]] · [[known-bugs]]
