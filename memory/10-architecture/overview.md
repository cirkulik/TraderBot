---
tags: [architecture, overview]
status: active
source: [README.md, TRADING_BOTS_FULL.md, run_*.py, goldbot/]
updated: 2026-12-12
---

# Architecture Overview

GoldBot — набор процессов на Windows, которые подключаются к запущенному терминалу
MetaTrader 5 через Python-пакет `MetaTrader5`. Один терминал = один счёт; процессы
различаются `magic` и журналами.

## Компоненты

| Компонент | Точка входа | Что делает | Торгует? |
|---|---|---|---|
| Live signals | `run_live.py` → `goldbot/live.py` | Ищет сетапы на закрытых M5-барах, пишет сигналы в `data/signals.csv`, ведёт их до TP/SL/time. | Нет |
| Executor | `run_executor.py` → `goldbot/executor.py` | Берёт сигналы live и открывает сделки. Magic `770001`. | Да, demo |
| H1 scalper | `run_scalper.py` → `goldbot/scalper.py` | Лимитки от часовых зон H1, TP 2R, удержание до суток. Magic `770002`. | Да, demo |
| Micro scalper | `run_micro.py` → `goldbot/micro.py` | Тиковые входы/выходы, варианты v1…v7b. Свой magic на вариант. | Да, demo |
| Hourly digest | `run_hourly.py` → `goldbot/hourly.py` | Аналитика/дайджест в Telegram, сделок не открывает. | Нет |
| Monitor | `run_monitor.py` | Пересчитывает исходы сигналов по свежим данным, статистика 7/14 дней. | Нет |
| News | `run_news.py` → `goldbot/news.py` | Тянет ForexFactory, кэширует, отправляет в Telegram. | Нет |
| Tick recorder | `run_tick_recorder.py` | Пишет тики XAUUSD в `data/ticks/*.csv.gz`. Один экземпляр. | Нет |

## Модули `goldbot/`

- `config.py` — загрузка/валидация `config.json`, пути, `ROOT`.
- `data.py` — подключение к MT5, символы, тики, `copy_rates`, счета.
- `strategy.py` — сигнальная логика 14 сетапов и расчёт SL/TP.
- `backtest.py` — исторический прогон, `next_open`, издержки.
- `micro.py` — весь micro-движок: входы, выходы, новости, часы, журнал.
- `executor.py`, `scalper.py`, `live.py` — торговые/сигнальные циклы.
- `telegram.py`, `i18n.py`, `news_i18n.py` — уведомления и локализация.
- `zones.py`, `indicators.py`, `candles.py`, `chart.py` — зоны, индикаторы, графики.
- `stats.py`, `subscribers.py` — статистика и подписчики.

## Принципы

- Сигналы и торговля разделены: `run_live.py` только сигналит, `run_executor.py` исполняет.
- У каждого торгового процесса свой `magic`, чтобы не трогать чужие сделки.
- `allow_live` по умолчанию `false`; реальный счёт требует явного разрешения в конфиге.
- Все параметры micro-варианта фиксируются пресетом в `run_micro.py`, а не текущим
  `config.json`, чтобы A/B-тест не зависел от правок конфига.

## Связанные заметки

[[processes]] · [[data-flow]] · [[micro-variants]] · [[risk-policy]]
