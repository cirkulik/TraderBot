---
tags: [strategy, micro, execution]
status: active
source: [goldbot/micro.py, run_micro.py, docs/micro_scalper_2026-11-30.md]
updated: 2026-12-12
---

# Entries & Exits (Micro)

## Режимы входа (`entry_mode`)

| Режим | Как работает | Где используется |
|---|---|---|
| `adaptive` | Одна Stop-отложка в сторону импульса и EMA-тренда. Без фиксированного расписания. | v1, v3, v6, v7 |
| `limit` | Лимитка на откате в сторону EMA-тренда M5; ждёт подход, а не догоняет. | v2 |
| `breakout` | Stop за границу сжатия последних M1-баров. | v4 |
| `bracket` | Две отложки в обе стороны (старое поведение). | legacy |
| `random` | Сторона и момент по пуассоновскому планировщику; те же выходы, что у образца. | v5a/v5b/v6b/v7b |

### Adaptive / limit / breakout

- **Adaptive**: проверяет спред, новости, режим волатильности, импульс, тренд;
  затем ставит Stop на `trigger_points` от середины, SL — `sl_offset_points`.
- **Limit**: сторона по EMA-тренду M5; лимит на `limit_offset_points` от середины;
  требует импульс в сторону тренда; SL от цены лимита.
- **Breakout**: ждёт сжатие 5 баров, ставит Stop за границу; SL/буфер — из пресета.

## Выходы (порядок проверки в `_manage_real`)

1. **NEWS** — закрыть всё за `news_flatten_minutes` до события.
2. **BE** — при `profit_pts >= be_trigger_points` перевести SL в безубыток + буфер.
3. **TRAIL** — при `profit_pts >= trail_start_points` вести SL за ценой на `trail_points`.
4. **PROFIT** — при `max_profit_points > 0` и `profit_pts >= max_profit_points`
   закрыть по рынку. Это не TP-ордер.
5. **FADE** — импульс развернулся, а прибыль ещё есть — забрать.
6. **STALL** — возраст `>= stall_seconds` и прибыль `< stall_min_points` — закрыть.
7. **TIME** — возраст `>= max_hold_seconds` — закрыть.

> [!important] Ноль = выключено
> Для BE/TRAIL/STALL/FADE в коде стоят guard-ы `> 0`. Поэтому `0` в пресете
> действительно отключает механизм, а не «срабатывает на нуле».

## MFE / MAE

На каждом тике обновляются `mfe` (максимальная прибыль за жизнь сделки) и `mae`
(максимальная просадка). Они пишутся в state и журнал; по ним видно, доходила ли
сделка до BE-порога и сколько давала до разворота.

## Связанные заметки

[[micro-variants]] · [[filters]] · [[forward-analysis]] · [[micro-results]]
