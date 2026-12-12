---
tags: [decision, adr, setups]
status: active
source: [docs/stack_20261210.md, config.example.json, git b4c3030]
updated: 2026-12-12
---

# 2026-12-10 — Remove `pullback_cross`

## Контекст

На окнах 14/7 дней `pullback_cross` был отрицательным и соло, и в портфеле:

- 14 д: −0.07R на 16 сделках, PF 0.86;
- 7 д: −0.18R на 7 сделках, PF 0.70;
- в портфеле давал −1.10R за 14 дней.

Остальные сетапы портфеля были в плюсе, но `pullback_cross` тянул вниз.

## Решение

Выключить `pullback_cross` в `config.json` и `config.example.json`
(`enabled: false`). Рабочий портфель — 5 сетапов:
`dip_london`, `dip_late`, `sell_break`, `fade_late`, `evening_break`.

## Последствия

| Метрика | Было (6) | Стало (5) |
|---|---:|---:|
| 14 д avg R | +0.20 | **+0.43** |
| 14 д PF | 1.53 | **2.57** |
| 7 д avg R | +0.25 | **+0.30** |
| 7 д PF | 1.68 | **1.87** |
| Сделок/день | ~2.45 | ~1.36 |

- Частотность падает; это цена качества.
- `evening_break` оставлен, хотя за 14 дней не торговал.
- Коммит: `b4c3030`.

## Связанные заметки

[[signal-stack]] · [[signal-setups]] · [[methodology]]
