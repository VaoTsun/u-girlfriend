#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""morning-digest.py — утренний «план на день» в Telegram («Ужукомка»).

Склеивает две таблицы u-barn в одно сообщение:
  • /nas.html (dev.nasushchnoe) — верхние приоритеты «насущного»;
  • /org.html (dev.organizer)   — задания, у которых СЕГОДНЯ подошёл срок.

Данные берём через тот же /sql endpoint, что и сами страницы (SQL-файлы из
SQL_ALLOWLIST в web.server.js): не нужен psql и одинаково работает на проде
(Linux) и в дев-среде (Windows).

Запуск:
  python3 morning-digest.py                    # обычный прогон (cron 7:30)
  python3 morning-digest.py --dry-run          # показать сообщение, не слать
  python3 morning-digest.py --date 2026-11-05  # проверить разбор календаря
  python3 morning-digest.py --test             # только проверить канал

Правила «подошло сегодня» для колонки cron в органайзере:
  • настоящий cron (5 полей, цифры) — совпали день месяца + месяц + день
    недели; время (минуты/часы) игнорируется, сводка и так утренняя;
    английские месяцы и диапазоны через границу года понимаются
    («0 0 1 NOV-MAR *» = ноябрь…март);
  • «Октябрь, ноябрь.» / «весной» / «осенью» — текущий месяц/сезон;
  • «Ноябрь 5» — конкретный день (5 ноября);
  • сезон в ПРИМЕЧАНИЯХ («почистить котел» — «зимой») уточняет расписание:
    задача показывается только в свой сезон, хоть расписание и «круглое»;
  • если в «Насущном» есть СДЕЛАННАЯ задача с тем же названием в этом сезоне
    (название — в любой форме: «закрыть/закрыл/закрыта», зима/отопление с
    1 ноября и через Новый год), сезонное дело из календаря повторно не
    показываем: сделал — значит, на этот сезон всё;
    правило только для дел «раз в сезон» (месячные/дневные так не закрыть);
  • «С началом отопления.» — проверяем ночную температуру теплоносителя
    («Отопление», gr=16, cels) за 7 дней: отопление считается начавшимся, если
    не меньше N ночей подряд/за окно, когда ночью было > 50 °C >= 3 точек за ночь.
  • всё остальное — не угадываем, показываем отдельной строкой
    «не понял расписание», чтобы поправить в органайзере.
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))        # .../skills/morning-digest/scripts
SKILL_DIR = os.path.dirname(HERE)                        # .../skills/morning-digest
REPO_DIR = os.path.dirname(os.path.dirname(SKILL_DIR))   # .../u-girlfriend
CONFIG_PATH = os.path.join(SKILL_DIR, "config.json")
LOG_PATH = os.path.join(SKILL_DIR, "morning-digest.log")

# Общая отправка в Telegram (повторы + очередь недоставленного) — tools/tg.py
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)
from tools import tg  # noqa: E402

DEFAULTS = {
    "api": "http://192.168.88.171:90",
    "chat_id": 5002583838,          # личка владельца; группа — -5453305680
    "top_n": 5,
    "show_unknown": True,
    "timeout": 30,
    # не повторять сезонное дело из календаря, если в «Насущном» оно уже
    # сделано в этом сезоне (сравнение по названию, порядок слов не важен)
    "hide_done_this_season": True,
    # секреты (токен бота, пароль БД) — в u-barn/.env, здесь их нет
    "env_file": "",
    # отопительный сезон: ночная температура теплоносителя («Отопление», gr=16)
    "heating_gr": 16,
    "heating_col": "cels",
    "heating_threshold_c": 50,
    "heating_min_points": 3,
    "heating_need_nights": 3,
    "heating_window_days": 7,
    "heating_night_hours": [22, 23, 0, 1, 2, 3, 4, 5, 6],
}

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

# «насущное» и «органайзер» — те же SQL-файлы, что отдают страницы
SQL_NAS = "dev.nasushchnoe.list.sql"
SQL_ORG = "organizer.list.sql"


def log(msg):
    line = "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line)


# ---------------------------------------------------------------- конфиг/секреты

def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except Exception as e:
            log("Предупреждение: не прочитал %s (%s) — беру умолчания." % (path, e))
    if not cfg.get("env_file"):
        candidates = [
            os.path.abspath(os.path.join(REPO_DIR, "..", "u-barn", ".env")),
            "/home/vao/u-barn/.env",
        ]
        for c in candidates:
            if os.path.exists(c):
                cfg["env_file"] = c
                break
    return cfg


def load_env(path):
    env = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    except OSError as e:
        log("Предупреждение: не прочитал %s (%s)" % (path, e))
    return env


# ---------------------------------------------------------------- данные u-barn

def fetch_url(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "morning-digest/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_any(api, path_query, timeout):
    """GET к u-barn с фолбэком на локальный dev и 3 попытками."""
    bases = [api]
    if "192.168.88.171" in api:
        bases.append("http://127.0.0.1:90")
    last = None
    for base in bases:
        for attempt in range(1, 4):
            try:
                return fetch_url(base.rstrip("/") + path_query, timeout)
            except Exception as e:
                last = e
                log("Не получил %s с %s (попытка %d): %s" % (path_query, base, attempt, e))
                if attempt < 3:
                    time.sleep(10)
    raise last


def fetch_rows(api, sql_name, timeout):
    data = fetch_any(api, "/sql?" + urllib.parse.urlencode({"sql": sql_name}), timeout)
    if not isinstance(data, list):
        raise RuntimeError("неожиданный ответ /sql: %r" % (data,))
    return data


# ---------------------------------------------------------------- разбор cron

def expand_field(spec, lo, hi, wrap=False):
    """'1-5', '*/2', '1,3,7' -> множество чисел. ValueError — не cron.

    wrap=True — диапазон через границу (только для месяцев): NOV-MAR =
    ноябрь…декабрь плюс январь…март, как в cal.js у u-barn. Так набирают
    в органайзере («0 0 1 NOV-MAR *» — «зимой раз в месяц»).
    """
    out = set()
    for part in str(spec).split(","):
        if not part:
            raise ValueError("пустое поле")
        step = 1
        if "/" in part:
            part, st = part.split("/", 1)
            step = int(st)
            if step <= 0:
                raise ValueError("шаг <= 0")
        if part in ("*", "?"):
            a, b = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a), int(b)
        else:
            a = b = int(part)
        if a > b:
            if wrap:
                out.update(range(a, hi + 1, step))
                out.update(range(lo, b + 1, step))
                continue
            raise ValueError("диапазон наоборот")
        out.update(range(a, b + 1, step))
    return out


# Английские месяцы в 4-м поле cron: NOV-MAR -> 11-3 (как в cal.js u-barn).
# Неизвестное слово остаётся как есть — поле не разберётся и уйдёт в текстовый
# разбор, а при полной неудаче — в блок «не понял расписание».
MONTH_EN = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}


def normalize_month_field(spec):
    """'NOV-MAR' -> '11-3' (только буквы меняются на числа)."""
    return re.sub(r"[A-Za-z]+",
                  lambda m: str(MONTH_EN.get(m.group(0).lower(), m.group(0))),
                  str(spec))


def cron_due(expr, d):
    """True/False — совпал ли день; None — это не cron."""
    parts = str(expr or "").split()
    if len(parts) < 5:
        return None
    f = parts[:5]
    f[3] = normalize_month_field(f[3])       # NOV-MAR -> 11-3
    if not all(re.fullmatch(r"[\d*/,\-?]+", p) for p in f):
        return None
    try:
        minutes = expand_field(f[0], 0, 59)
        hours = expand_field(f[1], 0, 23)
        dom = expand_field(f[2], 1, 31)
        mon = expand_field(f[3], 1, 12, wrap=True)
        dow = expand_field(f[4], 0, 7)
    except ValueError:
        return None
    if not minutes or not hours or not dom or not mon or not dow:
        return None
    dow = {x % 7 for x in dow}             # 7 = воскресенье = 0
    dom_ok = d.day in dom
    mon_ok = d.month in mon
    dow_ok = (d.isoweekday() % 7) in dow
    if f[2] not in ("*", "?") and f[4] not in ("*", "?"):
        return mon_ok and (dom_ok or dow_ok)
    return mon_ok and dom_ok and dow_ok


MONTHS = [
    ("январ", 1), ("феврал", 2), ("март", 3), ("апрел", 4), ("ма[йя]", 5),
    ("июн", 6), ("июл", 7), ("август", 8), ("сентябр", 9), ("октябр", 10),
    ("ноябр", 11), ("декабр", 12),
]
SEASONS = [
    ("зим", {12, 1, 2}),
    ("весн", {3, 4, 5}),
    ("лет", {6, 7, 8}),
    ("осен", {9, 10, 11}),
]


def text_due(text, d):
    """Русское расписание («октябрь», «весной», «ноябрь 5») -> True/False/None."""
    t = str(text or "").lower().replace("ё", "е")
    if not t.strip():
        return None
    months = {num for stem, num in MONTHS if re.search(r"\b" + stem, t)}
    seasons = set()
    for stem, mset in SEASONS:
        if re.search(r"\b" + stem, t):
            seasons |= mset
    if months:
        if d.month not in months:
            return False
        days = [int(x) for x in re.findall(r"(?<!\d)(\d{1,2})(?!\d)", t)
                if 1 <= int(x) <= 31]
        return (d.day in days) if days else True
    if seasons:
        return d.month in seasons
    return None


# ── Сезон в ПРИМЕЧАНИЯХ задачи ────────────────────────────────────────────
# В органайзере у части задач расписание «круглогодичное» («0 10 1 * *»),
# а сезон написан в примечаниях: «почистить котел» — «зимой». Без этого
# фильтра такая задача показывалась бы в сводке летом. Слова берём по
# списку ЦЕЛИКОМ, а не подстрокой: «замерзало» не должно читаться как
# «зима», «отлетает» — как «лето». Прилагательные («зимний лавр»,
# «осенний сад») намеренно НЕ в списке: часто это название предмета,
# а не указание, когда делать.
SEASON_MONTHS = {stem: months for stem, months in SEASONS}
SEASON_WORDS = {
    "зим": ("зимой", "зима", "зиму", "зиме"),
    "весн": ("весной", "весна", "весну", "весне"),
    "лет": ("летом", "лето", "лету", "лете"),
    "осен": ("осенью", "осень", "осени"),
}


def notes_season(notes):
    """Множество месяцев сезона, названного в примечаниях; None — сезона нет."""
    words = set(re.sub(r"[^а-яё]+", " ",
                       str(notes or "").lower().replace("ё", "е")).split())
    months = set()
    for stem, names in SEASON_WORDS.items():
        if words & set(names):
            months |= SEASON_MONTHS[stem]
    return months or None


def notes_season_ok(row, d):
    """False — в примечаниях назван сезон и сегодня не он (задачу не показываем)."""
    months = notes_season((row or {}).get("notes"))
    return not months or d.month in months


# ---------------------------------------------------------------- «уже сделано»
# Сезонное дело из календаря не должно приходить повторно, если в «Насущном»
# за этот же сезон уже есть СДЕЛАННАЯ задача с тем же названием: закрыл
# продухи с началом отопления — и сводка больше не просит их закрыть.
# Сезон считаем календарным окном, но зима начинается 1 НОЯБРЯ (отопительный
# сезон стартует раньше календарной зимы) и переходит через Новый год:
# закрытое в ноябре/декабре действует и в январской сводке.

def season_start(d):
    """Первый день текущего сезона (зима/отопление: 1 ноября, в т.ч. прошлого года)."""
    m = d.month
    if m in (11, 12):
        return date(d.year, 11, 1)
    if m in (1, 2):
        return date(d.year - 1, 11, 1)
    if m in (3, 4, 5):
        return date(d.year, 3, 1)
    if m in (6, 7, 8):
        return date(d.year, 6, 1)
    return date(d.year, 9, 1)


def season_end(d):
    """Последний день текущего сезона (день перед началом следующего)."""
    s = season_start(d)
    if s.month == 11:
        nxt = date(s.year + 1, 3, 1)
    elif s.month == 3:
        nxt = date(s.year, 6, 1)
    elif s.month == 6:
        nxt = date(s.year, 9, 1)
    else:
        nxt = date(s.year + 1, 11, 1)
    return nxt - timedelta(days=1)


def oneoff_schedule(expr, d):
    """Дело случается в сезоне примерно один раз (а не каждый день/месяц)?

    Пропуск «уже сделано в этом сезоне» нужен только для таких дел: раз в
    месяц полить лавр или объехать территорию нельзя «закрыть» на всю зиму,
    а «закрыть продухи» с началом отопления — можно.
    """
    e = str(expr or "").strip()
    if is_heating_schedule(e):
        return True
    if "солнеч" in e.lower():            # «солнечный день зимой» — бывает многократно
        return False
    if len(e.split()) < 5:
        # «весной», «Ноябрь», «Ноябрь 5» — напоминание на сезон/месяц/дату,
        # а не регулярный повтор
        return True
    # 5-польный cron: считаем, сколько раз он срабатывает за сезон
    cur, end = season_start(d), season_end(d)
    hits = 0
    while cur <= end:
        if schedule_due(e, cur, {"state": True}) is True:
            hits += 1
            if hits > 1:
                return False
        cur += timedelta(days=1)
    return True


def norm_title(s):
    s = str(s or "").lower().replace("ё", "е")
    s = re.sub(r"[^0-9a-zа-я]+", " ", s)
    return " ".join(s.split())


# --- грубый русский стеммер (Porter для русского, усечённый вариант) -------
# Нужен, чтобы название сравнивалось в ЛЮБОЙ форме: «закрыть продухи» =
# «закрыл продухи» = «продухи закрыта/закрыты», «сделано» = «сделана».
_STEM_VOWELS = "аеиоуыэюя"
_STEM_PERFECTIVE = ("вшись", "ывшись", "ившись", "ывши", "ивши", "ыв", "ив", "вши", "в")
_STEM_ADJECTIVE = ("ыми", "ими", "его", "ого", "ему", "ому", "ее", "ие", "ые", "ое",
                   "ей", "ий", "ый", "ой", "ем", "им", "ым", "ом", "их", "ых",
                   "ую", "юю", "ая", "яя", "ою", "ею")
_STEM_PARTICIPLE = ("ющую", "ющего", "ющим", "ющих", "ющ", "ем", "нн", "вш", "щ",
                    "ивш", "ывш", "ующ")
_STEM_REFLEXIVE = ("ся", "сь")
_STEM_VERB = ("ейте", "уйте", "ила", "ыла", "ена", "ите", "или", "ыли", "ило",
              "ыло", "ено", "ует", "уют", "ять", "ыть", "ить", "ешь", "йте",
              "ила", "ола", "ей", "уй", "ил", "ыл", "им", "ым", "ен", "ят", "ит",
              "ыт", "ены", "ую", "ла", "на", "ли", "й", "л", "ем", "н", "ло",
              "но", "ет", "ют", "ны", "ть", "нно", "ю")
_STEM_NOUN = ("иями", "ями", "ами", "ией", "иям", "ием", "иях", "ев", "ов", "ие",
              "ье", "еи", "ии", "ей", "ой", "ий", "ям", "ем", "ам", "ом", "ах",
              "ях", "ию", "ью", "ия", "ья", "а", "е", "и", "й", "о", "у", "ы",
              "ь", "ю", "я")
_STEM_SUPERLATIVE = ("ейше", "ейш")
_STEM_DERIVATIONAL = ("ость", "ост")


def _stem_region(w, start=0):
    """Начало следующего региона после «гласная + негласная» (R1/R2 по Porter)."""
    n, i = len(w), start
    while i < n and w[i] not in _STEM_VOWELS:
        i += 1
    while i < n and w[i] in _STEM_VOWELS:
        i += 1
    return i + 1 if i < n else n


def _stem_rv(w):
    """Начало RV — сразу после первой гласной."""
    for i, ch in enumerate(w):
        if ch in _STEM_VOWELS:
            return i + 1
    return len(w)


def _stem_cut(w, group, region):
    """Убрать самое длинное окончание из группы, если оно лежит в регионе."""
    best = ""
    for end in group:
        if len(end) > len(best) and w.endswith(end) and len(w) - len(end) >= region:
            best = end
    return w[:-len(best)] if best else w


def stem_word(word):
    """Основа слова: «продухи/продухов/продухам» -> «продух», «сделано/сделана» -> «сделан»."""
    w = str(word or "")
    if len(w) < 3 or not any(ch in _STEM_VOWELS for ch in w):
        return w
    rv = _stem_rv(w)

    # «-ов/-ев» — родительный падеж мн. числа, а не деепричастие на «-в»:
    # иначе «продухов» превращалось в «продухо» и не совпадало с «продухи».
    perfective = _STEM_PERFECTIVE
    if w.endswith(("ов", "ев")) and not w.endswith(("ыв", "ив")):
        perfective = tuple(end for end in _STEM_PERFECTIVE if end != "в")
    cut = _stem_cut(w, perfective, rv)
    if cut != w:
        w = cut
    else:
        w = _stem_cut(w, _STEM_REFLEXIVE, rv)
        for group in (_STEM_ADJECTIVE, _STEM_PARTICIPLE, _STEM_VERB, _STEM_NOUN):
            cut = _stem_cut(w, group, rv)
            if cut != w:
                w = cut
                break
        if w.endswith("и"):
            w = w[:-1]

    r2 = _stem_region(w, _stem_region(w))
    w = _stem_cut(w, _STEM_DERIVATIONAL, r2)
    if w.endswith("нн"):
        w = w[:-1]
    w = _stem_cut(w, _STEM_SUPERLATIVE, r2)
    if w.endswith("ь"):
        w = w[:-1]
    return w


def title_key(s):
    """Ключ «те же слова в любой форме»: порядок слов не важен."""
    return " ".join(sorted(stem_word(x) for x in norm_title(s).split()))


def _tokens_same(a, b):
    """Списки слов совпадают с точностью до формы (основы или начало основы)."""
    sa = [stem_word(x) for x in norm_title(a).split()]
    sb = [stem_word(x) for x in norm_title(b).split()]
    if not sa or not sb or len(sa) != len(sb):
        return False
    if sorted(sa) == sorted(sb):
        return True
    used = [False] * len(sb)
    for x in sa:
        for j, y in enumerate(sb):
            if used[j]:
                continue
            # «закры»/«закрыт», «побел»/«побелк» — тот же корень, разные формы
            if x == y or (len(x) >= 4 and len(y) >= 4
                          and (x.startswith(y) or y.startswith(x))):
                used[j] = True
                break
        else:
            return False
    return True


def as_date(v):
    """Дата из значения строки списка (ISO-время, «2026-12-13», Date); None — не дата."""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", str(v or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def done_this_season(nas_rows, title, d):
    """Сделанная задача «Насущного» с тем же названием (в любой форме) в этом сезоне?"""
    if not norm_title(title):
        return None
    start = season_start(d)
    for r in nas_rows or []:
        if not r.get("done"):
            continue
        if not _tokens_same(r.get("title"), title):
            continue
        when = as_date(r.get("done_at")) or as_date(r.get("done"))
        if when and start <= when <= d:
            return r
    return None


HEATING_RE = re.compile(r"отоплен")


def is_heating_schedule(expr):
    """«С началом отопления.» — решаем по ночной температуре теплоносителя."""
    return bool(HEATING_RE.search(str(expr or "").lower().replace("ё", "е")))


def night_heating(cfg):
    """Начался ли отопительный сезон по ночному теплоносителю («Отопление», gr=16).

    Учитываем не одну ночь, а heating_need_nights за heating_window_days,
    когда ночных точек > heating_threshold_c >= heating_min_points.
    """
    gr = as_int(cfg.get("heating_gr"), 16)
    col = str(cfg.get("heating_col") or "cels")
    try:
        threshold = float(cfg.get("heating_threshold_c") or 50)
    except (TypeError, ValueError):
        threshold = 50.0
    hours = cfg.get("heating_night_hours") or [22, 23, 0, 1, 2, 3, 4, 5, 6]
    night = {as_int(h, -1) for h in hours}
    min_points = max(1, as_int(cfg.get("heating_min_points"), 3))
    need_nights = max(1, as_int(cfg.get("heating_need_nights"), 3))
    window_days = max(need_nights, as_int(cfg.get("heating_window_days"), 7))

    info = {"state": None, "max": None, "hot_nights": 0, "nights": 0,
            "threshold": threshold, "need_nights": need_nights,
            "window_days": window_days, "reason": ""}

    qs = urllib.parse.urlencode({"gr": gr, "col": col, "back": window_days * 24 * 60,
                                 "gsCoef": 240})
    try:
        rows = fetch_any(cfg["api"], "/getdots?" + qs, cfg.get("timeout", 30))
    except Exception as e:
        info["reason"] = "нет данных отопления (%s)" % e
        log("Отопление: %s" % info["reason"])
        return info

    by_day = {}
    for r in rows if isinstance(rows, list) else []:
        ts = str(r.get("ts") or "")
        m = re.search(r"(\d{4}-\d{2}-\d{2})T(\d{2}):", ts)
        if not m:
            continue
        day_key, h = m.group(1), int(m.group(2))
        if h not in night:
            continue
        try:
            v = float(r.get("val"))
        except (TypeError, ValueError):
            continue
        slot = by_day.setdefault(day_key, {"hot": 0, "max": -10 ** 18})
        if v > threshold:
            slot["hot"] += 1
        if v > slot["max"]:
            slot["max"] = v

    hot_nights = []
    for day_key in sorted(by_day.keys()):
        slot = by_day[day_key]
        info["nights"] += 1
        if slot["hot"] >= min_points and slot["max"] > threshold:
            hot_nights.append((day_key, slot["max"]))

    info["hot_nights"] = len(hot_nights)
    if hot_nights:
        info["max"] = max(x[1] for x in hot_nights)

    if info["hot_nights"] < need_nights:
        if info["nights"] == 0:
            info["reason"] = "ночных замеров теплоносителя за %d дн. нет" % window_days
        else:
            info["reason"] = ("отопительный сезон не подтверждён: тёплых ночей %d из %d за %d дн. "
                              "(нужно >= %d, >%g °C — >= %d точек)"
                              % (info["hot_nights"], info["nights"], window_days,
                                 need_nights, threshold, min_points))
        log("Отопление ночами: %s" % info["reason"])
        return info

    info["state"] = True
    log("Отопление ночами: %d тёплых ночей из %d за %d дн., макс %.1f °C -> сезон начался"
        % (info["hot_nights"], info["nights"], window_days, info["max"]))
    return info


def schedule_due(expr, d, heating=None):
    if is_heating_schedule(expr):
        return (heating or {}).get("state")
    due = cron_due(expr, d)
    if due is not None:
        return due
    return text_due(expr, d)


# ---------------------------------------------------------------- сообщение

def esc(s):
    return html.escape(str(s if s is not None else ""))


def short(s, limit=170):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


def as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def int_list(v):
    if not isinstance(v, (list, tuple)):
        return []
    return [as_int(x) for x in v]


def fmt_c(v):
    try:
        return ("%.1f" % float(v)).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "?"


def build_message(nas_rows, org_rows, d, cfg, heating=None):
    top_n = max(1, as_int(cfg.get("top_n"), 5))
    done_map = {as_int(r.get("i")): bool(r.get("done")) for r in nas_rows}

    free = [r for r in nas_rows if not r.get("done")]
    free.sort(key=lambda r: (
        -as_int(r.get("prio")),
        1 if as_int(r.get("blocked_by")) > 0 else 0,
        0 if r.get("location") else 1,
        str(r.get("location") or ""),
        as_int(r.get("i")),
    ))
    top = free[:top_n]

    need_heating = any(not r.get("complete_this_period") and is_heating_schedule(r.get("cron"))
                       for r in org_rows)
    if heating is None and need_heating:
        heating = night_heating(cfg)

    due, pending, unknown = [], [], []
    hide_done = cfg.get("hide_done_this_season", True)
    for r in org_rows:
        if r.get("complete_this_period"):
            continue
        # уже сделано в этом сезоне (в «Насущном» есть закрытая задача с тем же
        # названием): повторно не просим — но только если дело сезонное, т.е.
        # в сезоне случается один раз (иначе месячное/дневное так не «закрыть»)
        if hide_done and oneoff_schedule(r.get("cron"), d):
            prev = done_this_season(nas_rows, r.get("title"), d)
            if prev is not None:
                log("Календарь: «%s» уже сделано в этом сезоне (насущное #%s, %s) — пропуск"
                    % (r.get("title"), prev.get("i"), as_date(prev.get("done_at") or prev.get("done"))))
                continue
        # сезон в примечаниях («зимой») уточняет расписание: летом не показываем
        if is_heating_schedule(r.get("cron")):
            state = (heating or {}).get("state")
            if state is True and notes_season_ok(r, d):
                due.append((r, heating))
            elif state is None:
                pending.append((r, heating))
            continue
        state = schedule_due(r.get("cron"), d)
        if state is True and notes_season_ok(r, d):
            due.append((r, None))
        elif state is None:
            unknown.append(r)

    lines = ["☀️ <b>План на день</b> — %s, %s" %
             (d.strftime("%d.%m.%Y"), WEEKDAYS[d.weekday()])]

    lines.append("")
    lines.append("📌 <b>Насущное — верхние приоритеты</b>")
    if not top:
        lines.append("— пусто 🎉")
    for n, r in enumerate(top, 1):
        blocked = as_int(r.get("blocked_by")) > 0
        waiting = [i for i in int_list(r.get("deps")) if not done_map.get(i)]
        tail = ""
        if r.get("location"):
            tail += " · " + esc(short(r.get("location"), 40))
        if waiting:
            tail += " (ждёт " + ", ".join("#%d" % i for i in waiting) + ")"
        lines.append("%d. %s%s%s" % (n, "⛔ " if blocked else "",
                                     esc(short(r.get("title"), 120)), tail))
    if len(free) > len(top):
        lines.append("<i>…и ещё %d в насущном</i>" % (len(free) - len(top)))

    lines.append("")
    lines.append("📅 <b>Календарь — подошло сегодня</b>")
    if not due:
        lines.append("— по расписанию на сегодня ничего")
    for r, h in due:
        line = "• <b>%s</b> <i>(%s)</i>" % (
            esc(short(r.get("title"), 140)), esc(short(r.get("cron"), 60)))
        if h and h.get("max") is not None:
            line += " — макс %s °C" % fmt_c(h["max"])
        lines.append(line)
        if r.get("notes"):
            lines.append("   ↳ " + esc(short(r.get("notes"), 170)))

    if pending:
        lines.append("")
        lines.append("⚠️ <i>Не смог проверить отопительный сезон:</i>")
        for r, h in pending:
            reason = (h or {}).get("reason") or "нет данных отопления"
            lines.append("• %s — %s" % (esc(short(r.get("title"), 100)), esc(reason)))

    if unknown and cfg.get("show_unknown", True):
        lines.append("")
        lines.append("❓ <i>Не понял расписание — поправь в органайзере:</i>")
        for r in unknown:
            lines.append("• %s — «%s»" %
                         (esc(short(r.get("title"), 100)), esc(short(r.get("cron"), 60))))

    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram

def send_tg(token, chat_id, text):
    """Пробует отправить; если сети нет — сообщение уйдёт из очереди позже
    (tools/tg-flush.py). Исключение — только при отказе самого Telegram."""
    r = tg.send(token, chat_id, text)
    if not r.get("ok"):
        raise RuntimeError(r.get("error") or "Telegram: not ok")
    return r


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Утренняя сводка: насущное + календарь")
    ap.add_argument("--dry-run", action="store_true", help="показать, не отправлять")
    ap.add_argument("--test", action="store_true", help="только проверить канал")
    ap.add_argument("--date", default="", help="дата для проверки разбора (ГГГГ-ММ-ДД)")
    ap.add_argument("--config", default=CONFIG_PATH)
    args = ap.parse_args()

    cfg = load_config(args.config)
    secrets = load_env(cfg.get("env_file") or "")
    token = secrets.get("TG_PROD_TOKEN") or secrets.get("TG_TOKEN") or ""
    chat_id = str(cfg.get("chat_id") or "")
    if not token:
        log("Ошибка: нет токена бота в %s (TG_PROD_TOKEN/TG_TOKEN)." % cfg.get("env_file"))
        return 2
    if not chat_id:
        log("Ошибка: не задан chat_id (config.json → chat_id).")
        return 2

    if args.test:
        try:
            send_tg(token, chat_id, "☀️ Утренняя сводка на связи — в 7:30 пришлю план на день.")
        except Exception as e:
            log("Ошибка отправки в Telegram: %s" % e)
            return 5
        log("Тестовое сообщение отправлено.")
        return 0

    try:
        day = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else date.today()
    except ValueError:
        log("Ошибка: --date ждёт ГГГГ-ММ-ДД, а не %r" % args.date)
        return 2

    try:
        nas_rows = fetch_rows(cfg["api"], SQL_NAS, cfg.get("timeout", 20))
        org_rows = fetch_rows(cfg["api"], SQL_ORG, cfg.get("timeout", 20))
    except Exception as e:
        log("Ошибка: данные не получены: %s" % e)
        return 3

    need_heating = any(not r.get("complete_this_period") and is_heating_schedule(r.get("cron"))
                       for r in org_rows)
    heating = night_heating(cfg) if need_heating else None

    text = build_message(nas_rows, org_rows, day, cfg, heating=heating)

    if args.dry_run:
        print("DRYRUN: сообщение НЕ отправлено.")
        print(text)
        return 0

    try:
        r = send_tg(token, chat_id, text)
    except Exception as e:
        log("Ошибка отправки в Telegram: %s" % e)
        return 5

    free_n = len([r for r in nas_rows if not r.get("done")])
    hide_done = cfg.get("hide_done_this_season", True)
    due_n = len([r for r in org_rows
                 if not r.get("complete_this_period")
                 and not (hide_done and oneoff_schedule(r.get("cron"), day)
                          and done_this_season(nas_rows, r.get("title"), day))
                 and schedule_due(r.get("cron"), day, heating) is True
                 and notes_season_ok(r, day)])
    log("%s: насущное %d из %d, календарь %d задач(и)."
        % ("Отложено до связи" if r.get("queued") else "Отправлено",
           min(as_int(cfg.get("top_n"), 5), free_n), free_n, due_n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
