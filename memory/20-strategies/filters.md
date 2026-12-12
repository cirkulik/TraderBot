---
tags: [strategy, filters, micro]
status: active
source: [run_micro.py, goldbot/micro.py, config.example.json]
updated: 2026-12-12
---

# Filters

## Спред

- `max_spread_points = 18` в пресетах v3/v6/v7.
- При спреде выше — вход не ставится; висящая заявка может сниматься
  (`cancel_stale_orders`).
- Реальный спред AMarkets: медиана 12–14 пт, p90 15, всплески до ~98.
  См. [[spread-slippage]].

## Новости

- `news_filter: true` у v3/v6/v7.
- `news_impact: ["High", "Medium"]`, `news_currencies: ["USD"]`.
- Не входить за `news_before_minutes = 15` и `news_after_minutes = 15`.
- Закрывать позиции за `news_flatten_minutes = 2` до события.
- Кэш обновляется раз в `news_refresh_seconds = 1800`.
- Источник — ForexFactory через `goldbot/news.py`; на VPS свежий кэш лежит в
  `data/vps/news_cache.json`.

## Часы

- `skip_hours` — серверные часы (UTC+2), в которые вход запрещён.
- База v3: `[23, 0]` (из `config.example.json`).
- v7: `skip_hours` = всё, кроме `[1, 5, 7, 9, 11, 22]`.
- `_session_ok` использует `tick.time` (серверный час), не UTC.

## Тренд и режим

- `trend_filter: true`, EMA20 на M5, `trend_slope_bars = 3`.
- Режим: M5, `regime_minutes = 12`, диапазон `80…3000` пт.
- Импульс за 3 с: `8…200` пт. Слишком слабый = рынок стоит, слишком сильный =
  поздний вход.
- В пресете v3 анти-погоня (`max_bar_range_points`, `fast_move_max_points`) не
  задана; значения берутся из `config.json` (в `config.example.json` — 0).
  Проверять перед выводами.

## Паузы

- `cooldown_seconds = 300`, `cooldown_after_loss_seconds = 300`.
- `max_consecutive_losses = 3`, `loss_streak_pause_minutes = 15`.
- Дневные стоп/цель по умолчанию `0` — выключены ради статистики.

## Связанные заметки

[[entries-exits]] · [[micro-variants]] · [[mt5-server-time]] · [[known-bugs]]
