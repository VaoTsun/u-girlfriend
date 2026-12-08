# Память ассистента «Подружка» (глобальная)

Памятка агента. Грузится в **каждую** сессию на этой машине (подключена через
`~/.config/opencode/opencode.json`, см. README). Держи файл коротким:
чуть больше памяти — не больше пользы. Детали — в дневниках и знаниях ниже.

## Карта репозиториев (D:\_d)

| Папка | Что это |
| --- | --- |
| `u-barn/` | бывший `voltage`: веб-сервер мониторинга: Node.js, `web.server.js`, `crons.js`, `ns.bot.js`; dev `http://localhost:90`, прод `http://192.168.88.171:90`; PostgreSQL `192.168.88.171:5432` (база `d`, схемы `ar`/`dev`/`public`) |
| `u-girlfriend/` | эта память (бывший `girlfriend`): навыки (skills/), журналы решений (journal/), знания (knowledge/), инструменты (tools/) |
| `u-sluxa4/` | бывший `sluxach`: голосовой ассистент «Слухач» (Vosk, wake-word «подружка», диктовка, озвучка) |
| `bravenew/` | прочее |

## Где что лежит (память между сессиями)

- `u-girlfriend/journal/voltage.md` — дневник решений по u-barn (новые записи сверху)
- `u-girlfriend/knowledge/voltage-db.md` — структура БД (генерится `node tools/dbdoc.js`, руками не править)
- `u-girlfriend/skills/journal/` — скилл «завершение сессии» (фраза «зафиксируй итоги»)
- Навыки голосового ассистента — `u-girlfriend/skills/` (подключены глобальным конфигом)

## Фоновые задачи (с 19.10.2026 — на проде)

**Правило: любой новый алерт/проверка/фоновая задача → сразу на прод
(Linux, cron, Python), НЕ на Windows.** Windows = дев-среда, прод = всё
фоновое. Порядок: пишем Python-скрипт в u-girlfriend, git push, git pull
на проде, строка в crontab (SSH `ubarn171`). Секреты — из `/home/vao/u-barn/.env`.
u-girlfriend склонирован на прод: `/home/vao/u-girlfriend` (деплой
`git push` + `ssh ubarn171 "cd /home/vao/u-girlfriend && git pull --ff-only"`).
В `crontab` vao на проде:

| Интервал | Задача |
| --- | --- |
| `*/5` | `alerts/check_alerts.py` — отопление < 40 °C, qoltec < 52.5 В → Telegram |
| `*/30` | `skills/kotel-guard/scripts/kotel-guard.py` — котёл разожжён → Telegram |
| `*/30` | `skills/well-guard/scripts/well-guard.py` — колодец: не включался ≥ 6.5 ч / работает ≥ 30 мин / мёртв датчик → Telegram |
| `0 0 * * *` | `skills/router-sms/scripts/router_sms.py` — непрочитанные SMS ZTE (Device + SIM) через API → Telegram, затем Device SMS помечаются прочитанными; локально хранятся только ID |
| `30 7 * *` | `skills/morning-digest/scripts/morning-digest.py` — план на день: насущное + календарь → Telegram |
| `0 7 * * *` | `skills/weather-forecast/scripts/weather_forecast.py` — прогноз погоды OWM в dev.weather.forecast |
| `30 7 * * *` | `skills/weather-forecast/scripts/weather_actual.py` — факт за вчера по ar.vals (src=23 Банановая) в dev.weather.actual |
| `0 3 * * 0` | `skills/ups-compress/scripts/ups_compress.py` — сжатие исторических замеров dev.upsd в events/hourly (dry-run по умолчанию, для apply добавить --apply) |
| `0 9 * *` | `prices/check_prices.py` — цены роботов-газонокосилок |
| `0 23/6` | `u-barn/jobs/zte.5goff.night.py` — ночной off/on ZTE (venv) |
| `*/10` | `tools/tg-flush.py` — досылка очереди Telegram (`state/tg_outbox.jsonl`) |

**Отправка в Telegram — только через `tools/tg.py`.** `send()` делает пару
попыток, а если сети/DNS нет — кладёт сообщение в очередь и возвращает
`ok=True, queued=True` (задача считает, что уведомила). Очередь разгребает
`tools/tg-flush.py` по cron. Отказ самого Telegram (400/403) в очередь не
ставится. Журнал — `logs/tg.log`. **Диагностика:** страница `/logs.html` на
проде (`GET /logs`, `GET /logs?check=1` — DNS и api.telegram.org): там видны
все логи задач, последняя строка, возраст, ошибки. Не спрашивать «что
случилось» — сначала смотреть эту страницу.

**Не cron:** напоминания («напомни ... через ...») — внутри `ns.bot.js` на
проде (процесс `crons.js`, таймер 30 с): входящие сообщения принимает только
бот с polling. Скилл `skills/reminder/`.

`config.json` kotel-guard и state-файлы — только на проде (в .gitignore).
Windows-задачи (OpenCode-alerts/prices, kotel-guard) удалены; осталась только
демка `OpenCode-demo` (scheduler/). Логи задач — рядом со скриптами + `cron.log`.

## Правила (voltage)

- Деплой: `git push` + `ssh ubarn171 "cd /home/vao/u-barn && git pull --ff-only"` + `ssh ubarn171 "touch /home/vao/u-barn/web.server.js"` (nodemon рестартит `web.server.js`, который сам поднимает `crons.js`). **Симлинк `/home/vao/voltage → u-barn` не удалять** — nodemon следит по старым путям, без него рестарты умрут (19.10.2026). Изменения только в документации - не деплоить.
- Скрипты для cron — в `u-barn/jobs/` (pg/crontab-бэкапы, `zte.5goff.night.py`), пути в crontab ведут туда, а не в корень репо (30.10.2026).
- Секреты только в `.env` (не в git); `vals.json`/`vals.js` не трогать.
- Проверять результат чистыми запросами, не «сбросом кэша».
- Кракозябры в PowerShell — кодировка консоли; сами файлы в UTF-8.
- Бот отвечает только чату владельца `5002583838`.
- `ns.bot` отвечает «не понимаю» на нераспознанный текст владельца (помощь — словом «помощь»/«покажи, что умеешь»), **кроме** фраз, которые обслуживает crons.js: «Вода …», «вольт», «водографик»/«график …», «понял», «покажи/показать …» (иначе два ответа на одно сообщение). Голосовое без команды остаётся заметкой. Лог — `nsbot.log`.
- Задачи по программированию сайта и языковым моделям — в `dev.devprocess`
  (страница `/dev.html`, «Разработка» в меню), **не в «Насущное»**. Колонки:
  `i, ts, title, details, raw_output, done` (done = момент завершения, null = в работе).
- iHost (`192.168.88.104:80`) офлайн: `EHOSTUNREACH` каждую минуту — процесс жив, лог в `crons.err.log` (свёртка при 1 МБ).

## Память между сессиями: правила

- Новое решение/инцидент → запись сверху в журнал (`journal/voltage.md`), формат «Зачем».
- Структура БД изменилась → `node tools/dbdoc.js` (перегенерит `knowledge/voltage-db.md`).
- «Зафиксируй итоги» в конце работы → скилл `journal`.
