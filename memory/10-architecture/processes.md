---
tags: [architecture, operations]
status: active
source: [run_live.py, run_executor.py, run_scalper.py, run_micro.py, run_hourly.py, run_monitor.py, run_news.py, run_tick_recorder.py, start_*.bat]
updated: 2026-12-12
---

# Processes & Entry Points

Каждый процесс — отдельное окно/задача. Запускать по одному экземпляру на счёт,
кроме случаев, где явно нужен параллельный A/B (тогда — разные счета и magic).

| Процесс | Назначение | Основной журнал |
|---|---|---|
| `run_live.py` | Сигналы M5, без сделок | `data/signals.csv` |
| `run_executor.py` | Исполнение сигналов | `data/executor.csv` |
| `run_scalper.py` | H1-зоны, лимитки | `data/scalper.csv` |
| `run_micro.py` | Micro-варианты | `data/micro_<variant>.csv` |
| `run_hourly.py` | Дайджест/аналитика | Telegram, без журнала сделок |
| `run_monitor.py` | Пересчёт исходов сигналов | `data/monitor_last.json` |
| `run_news.py` | Новости ForexFactory | `data/news_cache.json`, `news.log` |
| `run_tick_recorder.py` | Тики | `data/ticks/XAUUSDb_YYYYMMDD.csv.gz` |

## `.bat`-обёртки

В корне есть `start_bot.bat`, `start_bot_no_telegram.bat`, `start_executor.bat`,
`start_hourly.bat`, `start_micro.bat`, `start_news.bat`, `start_scalper.bat`,
`start_tick_recorder.bat`. Они запускают соответствующий `run_*.py` в текущем каталоге.

> [!warning] проверить
> Точные аргументы внутри `.bat` не перепроверялись в этой заметке. Перед запуском
> открой файл и сверь с [[runbooks]].

## Правила сосуществования

- Один терминал MT5 — один счёт. Нельзя запускать два процесса на один счёт, если
  они могут открыть сделки: будет конфликт магиков/позиций.
- `run_tick_recorder.py` — **только один экземпляр**. Дубли приводят к дублям тиков
  (дедуп по `time_msc` есть, но лишняя нагрузка не нужна).
- `run_news.py` и `run_hourly.py` могут работать рядом с торговлей: они не торгуют.
- `run_monitor.py` читает журналы и MT5; торговых действий не делает.

## Связанные заметки

[[overview]] · [[data-flow]] · [[runbooks]] · [[tick-recorder]]
