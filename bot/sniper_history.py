"""📚 Снайпер учится на истории: какие новости раньше давали «выстрел» мемкоина, а какие — обвал (v54).

Три источника знаний:
  1. Учебник прошлых случаев (CASES ниже): известные истории 2024–2025 — запуск TRUMP, LIBRA, HAWK, YZY, листинги WIF и
     PNUT на Binance, ужин TRUMP… Цифры — из открытых источников (Wikipedia, CoinDesk, Cointelegraph, The Guardian),
     округлены. Из них — уроки по типам новостей и стартовые ожидания (осторожные, факты их перевешивают).
  2. Прошлые новости из лент: заголовки старше часа (их приносят RSS, а при первом запуске — весь архив модуля
     новостей) → токен на Solana → часовые свечи GeckoTerminal (бесплатно, до ~6 месяцев назад) → что стало с ценой
     через 1, 6 и 24 часа и какой был максимум.
  3. Свежие новости: каждый найденный по новости токен (купленный или нет) бот ведёт 24 часа и записывает результат.
     И наоборот: если токен уже «выстрелил» (+50% за час), бот ищет в архиве заголовков новость о нём за сутки до этого —
     так видно, какая доля «выстрелов» начинается с новости и с каким опозданием.

Выученное по каждому типу новостей (запуск монеты знаменитостью, листинг на крупной бирже, упоминание, событие для
держателей, вирусная история, скам) идёт в оценку снайпера: тип, который по фактам за 6 часов в минусе, тянет оценку
вниз (до −12), в плюсе — вверх (до +10). Пока данных мало (меньше 5 случаев) — осторожное стартовое ожидание.

Память: только счётчики по типам, ≤ 40 токенов в наблюдении, ≤ 150 коротких заголовков и ≤ 12 примеров.
"""

from __future__ import annotations

import html
import logging
import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sniper import Sniper

log = logging.getLogger(__name__)

HOURS = ((1, "1h"), (6, "6h"), (24, "24h"))
TRACK_MAX = 40
TITLES_KEEP = 150
TITLE_LEN = 110
EXAMPLES_KEEP = 12
PAST_Q_MAX = 30
PAST_MAX_AGE = 150 * 86400      # GeckoTerminal бесплатно отдаёт свечи примерно за 6 месяцев
PAST_MIN_AGE = 3600
MEASURE_SEC = 300
PAST_EVERY_SEC = 60             # не чаще одной прошлой новости в минуту: лимит GeckoTerminal ~10–30 запросов в минуту
PUMP_1H = 50.0
PUMP_LOOKBACK = 24 * 3600
LEARN_N = 5
PUMPED = 50.0
DUMPED = -50.0

# тип новости → (значок, название, стартовое ожидание в баллах оценки, урок из истории, regex по заголовку)
KINDS: dict[str, tuple[str, str, int, str, str]] = {
    "scam": ("☠️", "скам, взлом, инсайдеры", -30,
             "после новости о скаме или взломе токен почти никогда не восстанавливается",
             r"\b(rug ?pull\w*|rugg\w*|scam\w*|exploit\w*|hack\w*|drain\w*|insider\w*|lawsuit|sued|charges?|"
             r"скам\w*|взлом\w*|мошенн\w*)\b"),
    "launch": ("🚀", "запуск монеты знаменитостью/политиком", -4,
               "TRUMP вырос примерно в 10 раз за 2 дня, а потом потерял 97–99%. LIBRA, HAWK и YZY падали на 65–94% "
               "уже в первые часы, потому что у инсайдеров были 70–94% монет. Выигрывали первые минуты и те, кто "
               "быстро продал",
               r"\b(launch\w*|unveil\w*|introduc\w*|releas\w*|drops?|dropped|debut\w*|запуст\w*|выпуст\w*|представ\w*)\b"
               r".{0,60}\b(meme ?coins?|tokens?|coins?|мемкоин\w*|токен\w*|монет\w*)\b"),
    "listing": ("🏦", "листинг на крупной бирже", 4,
                "WIF вырос на ~25–28% за час после новости о листинге на Binance (03.2024), а PNUT за 3 дня "
                "после листинга Binance подорожал в разы (11.2024). Обычно рост идёт сразу, а потом часть "
                "продают на новости",
                r"\b(binance|coinbase|robinhood|upbit|bithumb|bybit|okx|kraken)\b.{0,50}"
                r"\b(lists?|listing|listed|adds?|added|roadmap|листинг\w*|добав\w*)\b|"
                r"\b(lists?|listing|adds?|листинг\w*|добав\w*)\b.{0,50}\b(binance|coinbase|robinhood|upbit|bithumb)\b"),
    "event": ("🎟", "событие для держателей", 2,
              "ужин с Трампом для топ-220 держателей TRUMP (04.2025): +50–70% за день, на следующий день цена "
              "откатилась примерно на треть от пика",
              r"\b(dinner|holders?|airdrop\w*|burn\w*|buyback\w*|partner\w*|integrat\w*|treasury|etf|"
              r"держател\w*|сжига\w*|партн[её]р\w*|аирдроп\w*)\b"),
    "mention": ("📣", "упоминание знаменитостью", 0,
                "одна публикация знаменитости поднимает цену на минуты–часы, потом обычно откат; "
                "оценивать нужно уже идущий импульс, а не заголовок",
                r"\b(musk|elon|trump|milei|kanye|ye|cz|changpeng|saylor|vitalik|tweet\w*|posts?|mention\w*|endors\w*|"
                r"маск\w*|трамп\w*|твит\w*|упомян\w*)\b"),
    "viral": ("🔥", "вирусная история / мем", 0,
              "мемы с вирусными историями (бегемот MOODENG, белка PNUT, CHILLGUY) росли днями, но большинство "
              "копий с тем же названием — в ноль",
              r"\b(viral|trend\w*|meme\b|hippo|squirrel|cat|dog|frog|вирус\w*|мем\b)\b"),
    "other": ("📰", "другое", 0, "", r"$^"),
}
KIND_RE = {k: re.compile(v[4], re.I) for k, v in KINDS.items()}

# учебник: прошлые случаи (дата, токен, тип, что было) — по ним снайпер объясняет уроки и подсказывает ИИ
CASES: tuple[tuple[str, str, str, str], ...] = (
    ("2025-01-17", "TRUMP", "launch", "Трамп объявил монету: >$10 млрд капитализации за час, пик $73–75 через 2 дня, "
                                      "через месяц −77%, к 11.2026 — ниже $1 (−99%)"),
    ("2025-01-19", "MELANIA", "launch", "монета Мелании: в день запуска TRUMP просел, к 11.2025 MELANIA −99%"),
    ("2025-02-14", "LIBRA", "launch", "пост президента Милея: $4.6 млрд за 40 минут, у создателей 70% — продали, "
                                      "−85…94% за несколько часов"),
    ("2024-12-04", "HAWK", "launch", "монета «Hawk Tuah»: $490 млн за 15 минут, снайперы держали 80–90% — "
                                     "−90% за несколько часов"),
    ("2025-08-21", "YZY", "launch", "монета Канье Уэста: $3 млрд за 40 минут, у инсайдеров 94% — к вечеру ~$1 млрд"),
    ("2025-04-23", "TRUMP", "event", "ужин для топ-220 держателей: +50–70% за день, назавтра откат примерно на треть"),
    ("2024-03-05", "WIF", "listing", "Binance объявила листинг: +25–28% за час"),
    ("2024-11-11", "PNUT", "listing", "листинг на Binance: за 3 дня цена выросла в разы (пик ~$2.5)"),
    ("2024-11-13", "WIF", "listing", "Coinbase добавила в план листинга: +37% за сутки"),
)


def classify(title: str) -> str:
    """Тип новости по заголовку (порядок важен: скам проверяется первым)."""
    for k in KINDS:
        if k != "other" and KIND_RE[k].search(title or ""):
            return k
    return "other"


def candle_result(candles: list[list[float]], t: float) -> dict | None:
    """Часовые свечи [[время, o, h, l, c, v]] → результат новости в момент t: % через 1/6/24 ч, максимум, минимум.
    Если токена в момент новости ещё не было — считаем от первой свечи (новость была раньше запуска)."""
    after = [c for c in candles if c[0] + 3600 > t]
    if not after:
        return None
    p0 = after[0][1]
    if p0 <= 0:
        return None
    out: dict = {"p0": p0, "late_min": max(0, int((after[0][0] - t) // 60))}
    for h, key in HOURS:
        done = [c for c in after if c[0] + 3600 <= t + h * 3600]
        if done and done[-1][0] + 3600 > t + (h - 1) * 3600:
            out[key] = round((done[-1][4] / p0 - 1) * 100, 1)
    day = [c for c in after if c[0] < t + 86400]
    out["max"] = round((max(c[2] for c in day) / p0 - 1) * 100, 1)
    out["min"] = round((min(c[3] for c in day) / p0 - 1) * 100, 1)
    return out


def new_state() -> dict:
    return {"kinds": {}, "track": {}, "titles": [], "examples": [], "past_q": [], "pumps": [0, 0, 0.0],
            "pump_examples": [], "backfilled": False, "last_measure": 0.0, "last_past": 0.0, "past_done": 0}


class History:
    def __init__(self, sniper: Sniper) -> None:
        self.sn = sniper

    @property
    def st(self) -> dict:
        root = self.sn.st
        st = root.get("hist")
        if not isinstance(st, dict):
            st = root["hist"] = {}
        for k, v in new_state().items():
            if k not in st:
                st[k] = type(v)(v) if isinstance(v, (list, dict)) else v
        return st

    # --- архив заголовков ----------------------------------------------------------------------------------------

    def note_title(self, title: str, t: float) -> None:
        """Короткий архив заголовков с тикерами/названиями: по нему ищем, была ли новость до «выстрела»."""
        st = self.st
        title = (title or "")[:TITLE_LEN]
        if not title or any(x[1] == title for x in st["titles"][-40:]):
            return
        st["titles"].append([round(t), title])
        if len(st["titles"]) > TITLES_KEEP:
            st["titles"].sort()
            del st["titles"][:-TITLES_KEEP]

    def queue_past(self, term: str, kind_word: str, title: str, t: float, now: float) -> bool:
        st = self.st
        age = now - t
        if age < PAST_MIN_AGE or age > PAST_MAX_AGE or len(st["past_q"]) >= PAST_Q_MAX:
            return False
        if any(q["term"].upper() == term.upper() and abs(q["t"] - t) < 6 * 3600 for q in st["past_q"]):
            return False
        st["past_q"].append({"term": term, "kind_word": kind_word, "title": title[:TITLE_LEN], "t": t})
        return True

    def backfill_archive(self, now: float) -> int:
        """Один раз: весь архив модуля новостей (до ~150 событий и 40 заголовков) — в разбор прошлых новостей."""
        from .sniper import extract_terms

        st = self.st
        if st["backfilled"]:
            return 0
        st["backfilled"] = True
        news = self.sn.b.news
        try:
            known = set(news.known())
        except Exception:
            known = set()
        items = [(e.get("title") or "", float(e.get("t") or e.get("seen") or now)) for e in news.st.get("events") or []]
        items += [(h.get("title") or "", float(h.get("t") or now)) for h in getattr(news, "headlines", []) or []]
        n = 0
        for title, t in sorted(items, key=lambda x: -x[1]):
            for term, kind_word in extract_terms(title, known)[:2]:
                self.note_title(title, t)
                n += self.queue_past(term, kind_word, title, t, now)
        return n

    # --- наблюдение за токенами после новости -------------------------------------------------------------------

    def track(self, pair, kind: str, t: float, title: str, now: float, src: str = "news") -> None:
        st = self.st
        mint = pair.address
        if mint in st["track"] or not pair.price_usd:
            return
        if len(st["track"]) >= TRACK_MAX:
            oldest = min(st["track"], key=lambda m: st["track"][m]["t"])
            st["track"].pop(oldest)
        st["track"][mint] = {"sym": (pair.symbol or "?")[:12], "kind": kind, "t": round(t), "p0": pair.price_usd,
                             "max": 0.0, "min": 0.0, "res": {}, "title": title[:80], "src": src}

    async def measure(self, now: float) -> int:
        """Раз в 5 минут: цены всех токенов под наблюдением одним запросом DexScreener; через 24 ч — в статистику."""
        st = self.st
        if not st["track"] or now - st["last_measure"] < MEASURE_SEC:
            return 0
        st["last_measure"] = now
        try:
            pairs = await self.sn.b.copy._pairs(list(st["track"]))
        except Exception as e:
            log.info("История: цены: %s", e)
            return 0
        done = 0
        for mint, tr in list(st["track"].items()):
            pair = pairs.get(mint)
            age = now - tr["t"]
            if pair is not None and pair.price_usd and tr["p0"]:
                r = (pair.price_usd / tr["p0"] - 1) * 100
                tr["max"] = round(max(tr["max"], r), 1)
                tr["min"] = round(min(tr["min"], r), 1)
                for h, key in HOURS:
                    if key not in tr["res"] and age >= h * 3600:
                        tr["res"][key] = round(r, 1)
            if age >= 24 * 3600 + MEASURE_SEC or (pair is None and age >= 6 * 3600):
                if pair is None and "24h" not in tr["res"]:
                    tr["res"]["24h"] = -100.0 if age >= 24 * 3600 else tr["res"].get("6h", tr["min"])  # пул исчез
                self._book(tr["kind"], {**tr["res"], "max": tr["max"], "min": tr["min"]}, tr["sym"], tr["title"],
                           tr["t"], tr["src"])
                st["track"].pop(mint, None)
                done += 1
        return done

    def _book(self, kind: str, res: dict, sym: str, title: str, t: float, src: str) -> None:
        st = self.st
        k = st["kinds"].setdefault(kind, [0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0])  # n, Σ1h, Σ6h, Σ24h, Σmax, выстрел, обвал, n6
        k[0] += 1
        k[1] = round(k[1] + float(res.get("1h") or 0.0), 2)
        if res.get("6h") is not None:
            k[2] = round(k[2] + float(res["6h"]), 2)
            k[7] += 1
        k[3] = round(k[3] + float(res.get("24h") if res.get("24h") is not None else res.get("6h") or 0.0), 2)
        k[4] = round(k[4] + float(res.get("max") or 0.0), 2)
        k[5] += float(res.get("max") or 0) >= PUMPED
        k[6] += float(res.get("24h") if res.get("24h") is not None else 0) <= DUMPED
        st["examples"] = (st["examples"] + [{"sym": sym, "kind": kind, "t": round(t), "title": title[:80], "src": src,
                                             **{x: res.get(x) for x in ("1h", "6h", "24h", "max")}}])[-EXAMPLES_KEEP:]
        self.sn._changed()

    # --- прошлые новости: свечи GeckoTerminal -------------------------------------------------------------------

    async def past_step(self, now: float) -> dict | None:
        """Одна прошлая новость из очереди: токен → пул → свечи → что было после новости."""
        from .sniper import pick_token

        st = self.st
        if not st["past_q"] or now - st["last_past"] < PAST_EVERY_SEC:
            return None
        st["last_past"] = now
        q = st["past_q"].pop(0)
        try:
            pairs = await self.sn.b.dex.search(q["term"])
        except Exception as e:
            log.info("История: поиск %s: %s", q["term"], e)
            return None
        pair, _why = pick_token(pairs, q["term"], min_liq=5_000)
        if pair is None or not pair.pair_address:
            return None
        kind = classify(q["title"])
        try:
            candles = await self.sn.b.dex.ohlcv(pair.pair_address, min(now, q["t"] + 25 * 3600))
        except Exception as e:
            log.info("История: свечи %s: %s", pair.symbol, e)
            return None
        res = candle_result(candles, q["t"])
        if res is None:
            return None
        st["past_done"] += 1
        if now - q["t"] < 24 * 3600:  # сутки ещё не прошли — досматриваем вживую от цены в момент новости
            mint = pair.address
            if mint not in st["track"]:
                self.track(pair, kind, q["t"], q["title"], now, src="past")
                tr = st["track"].get(mint)
                if tr is not None:
                    tr.update(p0=res["p0"], max=res["max"], min=res["min"],
                              res={k: res[k] for _h, k in HOURS if k in res})
            return res
        self._book(kind, res, pair.symbol[:12], q["title"], q["t"], "past")
        return res

    # --- «выстрел» → была ли новость --------------------------------------------------------------------------

    def pump_seen(self, symbol: str, chg1h: float, now: float, name: str = "") -> dict | None:
        """Токен вырос на 50%+ за час: искать в архиве заголовков упоминание за сутки до этого."""
        st = self.st
        if chg1h < PUMP_1H or not symbol or len(symbol) < 2:
            return None
        key = symbol.upper()
        if any(p["sym"] == key and now - p["t"] < 12 * 3600 for p in st["pump_examples"]):
            return None
        words = [re.escape(key)] + ([re.escape(name)] if name and len(name) >= 4 else [])
        rx = re.compile(r"(?<![A-Za-z0-9])\$?(" + "|".join(words) + r")(?![A-Za-z0-9])", re.I)
        hit = None
        for t, title in reversed(st["titles"]):
            if now - t > PUMP_LOOKBACK:
                break
            if rx.search(title):
                hit = (t, title)
        p = st["pumps"]
        p[0] += 1
        rec = {"sym": key, "t": round(now), "chg": round(chg1h), "news": None, "lag_min": None}
        if hit is not None:
            p[1] += 1
            lag = max(0.0, (now - 3600 - hit[0]) / 60)  # от новости до начала роста (рост — за последний час)
            p[2] = round(p[2] + lag, 1)
            rec.update(news=hit[1][:80], lag_min=round(lag), kind=classify(hit[1]))
        st["pump_examples"] = (st["pump_examples"] + [rec])[-EXAMPLES_KEEP:]
        self.sn._changed()
        return rec

    # --- выводы для оценки и ИИ -----------------------------------------------------------------------------------

    def kind_stats(self, kind: str) -> dict | None:
        k = self.st["kinds"].get(kind)
        if not k or not k[0]:
            return None
        n = k[0]
        return {"n": n, "1h": k[1] / n, "6h": (k[2] / k[7]) if k[7] else None, "24h": k[3] / n, "max": k[4] / n,
                "pumped": k[5] / n, "dumped": k[6] / n}

    def kind_points(self, kind: str) -> tuple[int, str]:
        """Баллы оценки за тип новости: по фактам (≥ 5 случаев), иначе осторожное стартовое ожидание из учебника."""
        icon, title, prior, _lesson, _rx = KINDS.get(kind, KINDS["other"])
        s = self.kind_stats(kind)
        if s and s["n"] >= LEARN_N:
            base = s["6h"] if s["6h"] is not None else s["1h"]
            pts = int(max(-12, min(10, base / 3)))
            return pts, f"{icon} новости «{title}»: {s['n']} случаев, через 6 ч в среднем {base:+.0f}%"
        if prior:
            return prior, f"{icon} новости «{title}» — урок истории"
        return 0, ""

    def ai_hint(self, kind: str) -> str:
        icon, title, _prior, lesson, _rx = KINDS.get(kind, KINDS["other"])
        lines = []
        if lesson:
            lines.append(f"Тип новости: {title}. Урок истории: {lesson}.")
        s = self.kind_stats(kind)
        if s:
            lines.append(f"Факты бота по таким новостям: {s['n']} случаев, через 1 ч {s['1h']:+.0f}%, через 24 ч "
                         f"{s['24h']:+.0f}%, «выстрел» +50% был в {s['pumped']:.0%}, обвал −50% — в {s['dumped']:.0%}.")
        return " ".join(lines)

    def pump_line(self) -> str:
        n, with_news, lag = self.st["pumps"]
        if not n:
            return ""
        avg = f", новость была в среднем за {lag / with_news:.0f} мин до роста" if with_news else ""
        return f"«Выстрелов» замечено {n}, перед {with_news} из них была новость{avg}"

    def text(self) -> str:
        st = self.st
        lines = ["📚 <b>Снайпер учится на истории</b>",
                 f"Прошлых новостей разобрано по свечам: {st['past_done']}, в очереди {len(st['past_q'])} · "
                 f"сейчас наблюдаю {len(st['track'])} токенов после новостей"]
        lines.append("\n<b>По типам новостей</b> (факты бота → оценка):")
        any_kind = False
        for k, (icon, title, _prior, _lesson, _rx) in KINDS.items():
            s = self.kind_stats(k)
            if not s:
                continue
            any_kind = True
            six = f"{s['6h']:+.0f}%" if s["6h"] is not None else "—"
            pts, _ = self.kind_points(k)
            lines.append(f"{icon} {title}: {s['n']} случаев · 1 ч {s['1h']:+.0f}%, 6 ч {six}, 24 ч {s['24h']:+.0f}% · "
                         f"макс. в среднем {s['max']:+.0f}% · выстрел {s['pumped']:.0%}, обвал {s['dumped']:.0%} · "
                         f"оценка {pts:+d}")
        if not any_kind:
            lines.append("пока нет — первые результаты будут через час-сутки после первых новостей с токенами")
        pl = self.pump_line()
        if pl:
            lines.append(f"\n🎯 {pl}.")
            for p in st["pump_examples"][-3:]:
                lines.append(f"• {html.escape(p['sym'])} +{p['chg']}% за час — " + (
                    f"новость за {p['lag_min']} мин: «{html.escape(p['news'])}»" if p["news"] else "без новости в архиве"))
        if st["examples"]:
            lines.append("\n<b>Последние разборы:</b>")
            for e in st["examples"][-4:]:
                when = time.strftime("%d.%m %H:%M", time.gmtime(e["t"]))
                res = ", ".join(f"{k} {e[k]:+.0f}%" for k in ("1h", "6h", "24h") if e.get(k) is not None)
                lines.append(f"• {KINDS.get(e['kind'], KINDS['other'])[0]} {html.escape(e['sym'])} ({when}): {res}, "
                             f"макс. {e.get('max') or 0:+.0f}% — «{html.escape(e['title'])}»")
        lines.append("\n<b>Учебник: прошлые случаи</b>")
        for date, sym, kind, what in CASES:
            lines.append(f"• {KINDS[kind][0]} {date} {sym}: {html.escape(what)}")
        lines.append("\n<i>Уроки: у запусков монет знаменитостями выигрывают первые минуты, а потом почти всегда идёт "
                     "обвал. После листинга на крупной бирже рост бывает сразу, а покупка через час часто оказывается "
                     "на вершине. Поэтому снайпер не покупает тех, кто уже «выстрелил», и проверяет долю "
                     "инсайдеров.</i>")
        text = "\n".join(lines)
        return text if len(text) < 4000 else text[:3990] + "…"
