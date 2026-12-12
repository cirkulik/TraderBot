---
tags: [strategy, setups]
status: active
source: [config.example.json, goldbot/strategy.py, docs/stack_20261210.md, docs/stack_2026-12-07.md]
updated: 2026-12-12
---

# Signal Setups (M5)

14 сетапов в `config.example.json`. Все времена — **серверные** (UTC+2 у AMarkets).
`enabled=true` — рабочий портфель на 2026-12-12; остальные оставлены в конфиге,
но выключены.

| Setup | Enabled | Dir | Session | Trigger | RR | Time exit |
|---|---:|---|---|---|---:|---:|
| `dip_london` | ✅ | BUY | 9–15 | `drop` | 1.0 | 24 бара |
| `dip_late` | ✅ | BUY | 11–15 | `drop` | 1.0 | 24 |
| `sell_noon` | — | SELL | 12–13 | `clock` | 1.2 | 6 |
| `rsi_ny` | — | BUY | 15–18 | `rsi` | 1.5 | 24 |
| `stretch_ny` | — | BUY | 15–18 | `stretch` | 1.0 | 24 |
| `sell_break` | ✅ | SELL | 12–18 | `breakout` | 1.0 | 24 |
| `short_rally_london` | — | SELL | 9–15 | `drop` | 1.0 | 24 |
| `swing_high` | — | SELL | 9–18 | `swing_high` | 1.5 | 24 |
| `pullback_cross` | — | BUY | 9–18 | `pullback_cross` | 1.0 | 24 |
| `keltner` | — | SELL | 9–18 | `keltner` | 1.0 | 24 |
| `fade_late` | ✅ | SELL | 15–20 | `fade_break` | 1.0 | 24 |
| `evening_break` | ✅ | SELL | 20–22 | `breakout` | 1.0 | 24 |
| `zone_bounce_buy` | — | BUY | 0–22 | `zone_bounce` | 1.0 | 24 |
| `zone_bounce_sell` | — | SELL | 0–22 | `zone_bounce` | 1.0 | 24 |

## Рабочий портфель

После решения 2026-12-10 (`pullback_cross` выключен) включены 5 сетапов:

`dip_london`, `dip_late`, `sell_break`, `fade_late`, `evening_break`.

> [!note] `evening_break`
> Включён, но за 14 дней 2026-12-10 дал 0 сделок. На цифры не влияет; оставлен
> «на всякий случай». Проверить, не является ли это мёртвым условием.

## Коротко о логике

- `drop` — покупаем после падения на N баров/ATR (лонг отката).
- `breakout` — пробой диапазона/уровня; `sell_break` смотрит на M15-тренд и ADX.
- `clock` — вход по времени (полдень).
- `rsi` — перепроданность RSI.
- `stretch` — растяжение от EMA.
- `swing_high` — продажа от локального максимума.
- `pullback_cross` — покупка на откате с пересечением.
- `keltner` — продажа от канала Keltner.
- `fade_break` — продажа ложного пробоя вечером.
- `zone_bounce` — отскок от часовой зоны (лонг/шорт).

Точные параметры — в `config.example.json`, код — в `goldbot/strategy.py`.

## Связанные заметки

[[signal-stack]] · [[entries-exits]] · [[filters]] · [[2026-12-10-remove-pullback-cross]]
