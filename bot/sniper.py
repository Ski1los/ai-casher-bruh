"""🎯 Снайпер мемкоинов (v54): новость или сигнал → токен → 12 проверок риска → сделка за секунды → строгий выход.

Откуда кандидаты:
  • 📰 Новости (bot/news.py, ~30 источников): из свежего заголовка берутся $ТИКЕРЫ, тикеры и названия. Токен ищется
    в DexScreener на Solana. Копий с тем же тикером обычно десятки — бот берёт токен, только если он явно главный
    (ликвидность в 3+ раза больше любой копии), а ИИ (если подключён) подтверждает, что новость именно о нём.
  • ⚡ Пульс (bot/pulse.py): тренды и «окопы» GMGN (New Pairs / Final Stretch / Migrated, как в Axiom Pulse), покупки
    умных денег и KOL, коллы, продвигаемые токены DexScreener, токены со стримов.

Проверки (любая жёсткая не прошла — не покупает и пишет почему):
  1. 🔒 В блокчейне: право выпускать новые токены и замораживать кошельки отозвано; нет опасных расширений
     Token-2022 (вечный делегат может забрать токены, хук перевода может запретить продажу, комиссия перевода > 5%).
  2. 🍯 Продажа возможна: Jupiter котирует покупку и сразу продажу на ту же сумму; вход+выход дороже 8% — не берём.
  3. 🧪 GMGN / RugCheck: honeypot, риск rug, топ-10 холдеров, доля разработчика, бандлы, инсайдеры, снайперы,
     опасные риски RugCheck, заблокирована ли ликвидность.
  4. 💧 Рынок: ликвидность от $15k, продажи есть (не только покупки), возраст от 10 минут (первые минуты — почти
     всегда rug), «не опоздали» (не +150% за час и не +60% за 5 минут).
  5. 🎓 Выученное: признаки из стоп-листа Пульса (доказанно теряют) и источники, которые на демо в минусе.
  Остальное складывается в оценку 0–100 (умные деньги, KOL, покупки > продаж, холдеры, ликвидность, разработчик
  продал…). Покупка — от 65 баллов. Если окажется, что 65–74 в минусе, бот сам поднимет порог (ниже — никогда).

Выход (стартовые правила, дальше бот подбирает их по фактам — bot/sniper_exits.py): стоп −25%; был +25% и вернулся
к цене входа — безубыток; ликвидность упала вдвое (или на 30% при минусе) — продаю сразу; продавцы давят при минусе —
выхожу до стопа; +100% — продаю половину; после +40% стоп тянется за ценой (откат 20%); час без движения или 6 часов —
выхожу.

Защита и размер: сделка 0.6–1.4 доли по уверенности (оценке) и не больше 0.5% ликвидности пула. Новых покупок нет:
после 3 минусов подряд (2 часа), при −15% демо-счёта за день (до завтра), когда SOL −4% за час, в шторм новостей и
в окно макро-данных США.

Демо → реал: сначала всё на демо ($20 виртуальных, настоящие цены и котировки Jupiter, комиссии учтены). Вживую —
только источники, сдавшие экзамен (≥ 8 демо-сделок, в среднем ≥ +5% после комиссий, в плюс ≥ 40%), когда ты
включил /sniper real (с подтверждением) и подключён кошелёк бота (/meme). Сделка — $2 (меняется: /sniper size 3),
дневной лимит убытка $3, не больше 2 позиций. Две реальные в минус подряд, лимит или /stop — назад в демо.

📚 Учёба на истории (bot/sniper_history.py): учебник прошлых случаев (TRUMP, LIBRA, HAWK, YZY, листинги WIF/PNUT…),
разбор прошлых новостей по свечам GeckoTerminal, наблюдение 24 ч за каждым токеном из новости и поиск новости перед
каждым «выстрелом». Выученное по типам новостей двигает оценку (−12…+10) и подсказывает ИИ.

Честно: большинство мемкоинов падает до нуля. Снайпер не обещает прибыль — он отсеивает то, что видно по цифрам
(ловушки, rug, копии, поздний вход), режет убытки и показывает, работает ли это, на виртуальных деньгах.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from typing import TYPE_CHECKING

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import sniper_exits as sx
from .sniper_history import History, classify

if TYPE_CHECKING:
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

STEP_SEC = 30                 # шаг: очередь кандидатов + открытые позиции
MIN_SCORE = 65                # порог оценки; бот может только поднять его по фактам
SCORE_STEP = 10
MAX_SCORE_LIMIT = 85
MIN_LIQ = 15_000
MIN_AGE_MIN = 10
LATE_1H = 150.0               # % за час — опоздали
LATE_5M = 60.0                # % за 5 минут — опоздали
MAX_ROUNDTRIP = 0.08
MAX_TRANSFER_FEE_BPS = 500
DOMINANCE = 3.0               # главный токен с тикером должен быть в 3+ раза ликвиднее любой копии
RUG_LIQ_DROP = 0.5
HOLD_SEC = 6 * 3600
SEEN_SEC = 6 * 3600
QUEUE_MAX = 30
PER_STEP = 3                  # сколько кандидатов проверяем за шаг (Jupiter без ключа — 30 запросов в минуту)
NEWS_TERMS_PER_TICK = 3
TERM_SEEN_SEC = 6 * 3600
MAX_OPEN = 4
DAY_MAX = 20
DEMO_START = 20.0
DEMO_SHARE = 0.2
DEMO_MIN, DEMO_MAX = 1.0, 5.0
FEE_USD = 0.02                # сеть + приоритет за одну сторону сделки
REAL_USD = 2.0
REAL_MAX_USD = 10.0
REAL_DAY_LOSS = 3.0
REAL_MAX_OPEN = 2
LOSS_STREAK = 2
GRAD_N, GRAD_AVG, GRAD_WIN = 8, 5.0, 0.4
BAND_N = 15
CLOSED_KEEP = 60
SKIPS_KEEP = 15
# защита и размер (v54+): чем увереннее сигнал — тем больше сделка; плохая полоса или рынок — пауза
SIZE_MULT = {"lo": 0.6, "65": 0.6, "75": 1.0, "85": 1.4}
LIQ_SHARE = 0.005             # сделка не больше 0.5% ликвидности пула: меньше проскальзывание на входе и выходе
PAUSE_STREAK = 3              # 3 сделки подряд в минус — 2 часа без новых покупок
PAUSE_SEC = 2 * 3600
DAY_DD = 0.15                 # демо-счёт за день −15% — до конца дня без новых покупок
SOL_DROP = -4.0               # SOL −4% за час — мемкоины падают сильнее, новых покупок нет
SOL_EVERY = 300
PRESSURE_SELLS = 20           # продаж за час ≥ 20 и вдвое больше покупок, а мы в минусе — выходим, не дожидаясь стопа
AFTER_MAX = 20
PATHS_KEEP = 40
TUNE_EVERY = 6 * 3600

SRC_TEXT = {"news": "новость", "trend": "тренд GMGN", "new": "New Pairs", "stretch": "Final Stretch",
            "migrated": "Migrated", "smart": "умные деньги", "kol": "KOL", "callout": "колл", "promo": "реклама DexScreener",
            "stream": "стример", "insider": "инсайд-чат", "tracker": "трекер кошельков"}
SRC_ORDER = ("news", "smart", "kol", "callout", "stream", "insider", "tracker", "migrated", "stretch", "new", "trend",
             "promo")  # главный источник сделки (по нему экзамен) — самый информативный из найденных


def _prio(src: str) -> int:
    return SRC_ORDER.index(src) if src in SRC_ORDER else len(SRC_ORDER)


BLOCK_TEXT = {
    "mint": "разработчик может выпустить ещё токенов (mint не отозван)",
    "freeze": "разработчик может заморозить кошельки (freeze не отозван)",
    "delegate": "вечный делегат может забрать токены (Token-2022)",
    "hook": "хук перевода может запретить продажу (Token-2022)",
    "fee": "комиссия перевода больше 5% (Token-2022)",
    "pausable": "переводы токена можно поставить на паузу (Token-2022)",
    "honeypot": "продать нельзя (honeypot)",
    "roundtrip": "вход и сразу выход дороже 8% — слишком тонкий рынок",
    "liq": "ликвидность меньше $15k",
    "no_sells": "есть покупки, но нет ни одной продажи — похоже на ловушку",
    "young": "токену меньше 10 минут — в первые минуты почти всегда rug",
    "late": "опоздали: уже выросла слишком сильно",
    "top10": "топ-10 холдеров держат больше 50%",
    "dev": "у разработчика больше 15%",
    "bundler": "бандлы больше 30%",
    "insider": "инсайдеры больше 30%",
    "snipers": "снайперы больше 30%",
    "rug": "высокий риск rug",
    "rugcheck": "опасные риски RugCheck",
    "learned": "признак из стоп-листа, выученного Пульсом (доказанно теряет)",
    "unrelated": "ИИ: новость не об этом токене",
    "bad_news": "плохая новость (скам, взлом, иск)",
    "price": "нет цены",
}

CASHTAG_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,11})\b")
TICKER_RE = re.compile(r"\b([A-Z][A-Z0-9]{2,9})\b")
TICKER_STOP = {
    "THE", "AND", "FOR", "NEW", "CEO", "CTO", "SEC", "ETF", "ETFS", "USD", "USA", "NFT", "NFTS", "DEX", "CEX", "API", "AI",
    "DAO", "TVL", "ATH", "IPO", "FED", "CPI", "GDP", "FOMC", "OTC", "KYC", "AML", "UTC", "GMT", "EST", "PST", "BTC", "ETH",
    "SOL", "XRP", "BNB", "USDT", "USDC", "DOGE", "ADA", "TON", "TRX", "LTC", "DOT", "AVAX", "LINK", "WBTC", "WETH", "JUST",
    "LIVE", "NOW", "TOP", "HOT", "BIG", "WIN", "BUY", "SELL", "PUMP", "MEME", "COIN", "TOKEN", "CRYPTO", "NEWS", "WEB",
    "WEB3", "DEFI", "CFTC", "DOJ", "FBI", "IRS", "OKX", "HTX", "MEXC", "UPBIT", "BYBIT", "BINGX", "GATE", "KRAKEN", "LBANK",
    "BREAKING", "UPDATE", "ALERT", "WILL", "LIST", "LISTS", "SPOT", "PERP", "PERPS", "LONG", "SHORT", "BULL", "BEAR",
}
NEGATIVE_CATS = {"delist", "bankrupt", "depeg", "hack", "outage", "lawsuit", "ban", "hawkish", "etf_neg"}


def new_state() -> dict:
    return {"on": True, "real": False, "notify": True, "cash": DEMO_START, "open": {}, "closed": [], "skips": [],
            "queue": [], "seen": {}, "terms": {}, "srcs": {}, "bands": {}, "why": {}, "min_score": MIN_SCORE,
            "day": ["", 0, 0.0, 0.0, DEMO_START], "streak": 0, "real_usd": REAL_USD, "reverted": "", "checked": 0,
            "found": 0, "last_step": 0.0, "notes": [], "exit": dict(sx.DEFAULT_EXIT), "paths": [], "after": {},
            "tune": {}, "pause_until": 0.0, "pause_why": "", "sol": [], "dstreak": 0}


def _short(mint: str) -> str:
    return f"{mint[:4]}…{mint[-4:]}" if len(mint) > 10 else mint


def _usd(v: float | None) -> str:
    if v is None:
        return "?"
    return f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}k" if v >= 1e3 else f"${v:.0f}"


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


# --- разбор новостей ------------------------------------------------------------------------------------------

def extract_terms(title: str, known: set[str] | frozenset = frozenset()) -> list[tuple[str, str]]:
    """Что искать на DEX по заголовку: [(слово, вид)], вид — cashtag ($ТИКЕР, надёжнее всего), ticker или name
    (название проекта: без подтверждения ИИ не покупаем). Монеты наших бирж (known) пропускаем — их торгует /newstrade."""
    from .news_trade import name_candidates

    out: list[tuple[str, str]] = []
    for m in CASHTAG_RE.findall(title or ""):
        out.append((m.upper(), "cashtag"))
    for m in TICKER_RE.findall(title or ""):
        if m not in TICKER_STOP and not m.isdigit():
            out.append((m, "ticker"))
    for name in name_candidates(title or ""):
        out.append((name, "name"))
    seen, res = set(), []
    for t, kind in out:
        k = t.upper()
        if k in seen or k in known or k in TICKER_STOP:
            continue
        seen.add(k)
        res.append((t, kind))
    return res[:4]


def pick_token(pairs: list, term: str, min_liq: float = MIN_LIQ) -> tuple[object | None, str]:
    """Из результатов поиска DexScreener — главный токен Solana с этим тикером или названием. (пара, почему нет)."""
    t = term.strip().lower()
    best: dict[str, object] = {}
    for p in pairs:
        if getattr(p, "chain", "") != "solana" or not getattr(p, "address", ""):
            continue
        if (p.symbol or "").lower() != t and (p.name or "").lower() != t:
            continue
        cur = best.get(p.address)
        if cur is None or (p.liquidity_usd or 0) > (cur.liquidity_usd or 0):
            best[p.address] = p
    if not best:
        return None, "на Solana нет токена с таким тикером"
    ranked = sorted(best.values(), key=lambda p: -(p.liquidity_usd or 0))
    top = ranked[0]
    if (top.liquidity_usd or 0) < min_liq:
        return None, f"у главного токена {top.symbol} ликвидность {_usd(top.liquidity_usd)} — мало"
    if len(ranked) > 1 and (ranked[1].liquidity_usd or 0) * DOMINANCE > (top.liquidity_usd or 0):
        return None, f"{len(ranked)} токена с тикером {top.symbol} и сопоставимой ликвидностью — копии, не угадываю"
    return top, ""


# --- проверка в блокчейне ---------------------------------------------------------------------------------------

def chain_flags(info: dict | None) -> dict:
    """getAccountInfo (jsonParsed) монеты → отозваны ли права и нет ли опасных расширений Token-2022."""
    value = (info or {}).get("value") if isinstance(info, dict) else None
    parsed = (((value or {}).get("data") or {}).get("parsed") or {}) if isinstance(value, dict) else {}
    data = parsed.get("info") or {}
    if parsed.get("type") != "mint" or not data:
        return {"ok": False}
    out = {"ok": True, "mint_ok": not data.get("mintAuthority"), "freeze_ok": not data.get("freezeAuthority"),
           "danger": [], "fee_bps": 0}
    for ext in data.get("extensions") or []:
        name = str(ext.get("extension") or "")
        state = ext.get("state") or {}
        if name == "permanentDelegate" and state.get("delegate"):
            out["danger"].append("delegate")
        elif name == "transferHook" and state.get("programId"):
            out["danger"].append("hook")
        elif name in ("pausableConfig", "pausable"):
            out["danger"].append("pausable")
        elif name == "transferFeeConfig":
            fees = [state.get("newerTransferFee") or {}, state.get("olderTransferFee") or {}]
            out["fee_bps"] = max(int(f.get("transferFeeBasisPoints") or 0) for f in fees)
            if out["fee_bps"] > MAX_TRANSFER_FEE_BPS:
                out["danger"].append("fee")
    return out


# --- оценка риска -----------------------------------------------------------------------------------------------

def assess(f: dict, chain: dict | None = None, rt: float | None = None, src_avg: dict | None = None,
           min_score: int = MIN_SCORE, avoid: list | None = None) -> dict:
    """Жёсткие запреты + оценка 0–100. f — признаки (как в Пульсе), chain — chain_flags, rt — доля потерь на входе
    и выходе по Jupiter (отрицательная), src_avg — {источник: средний % на демо при ≥ 8 сделках}."""
    blocks: list[str] = []
    plus: list[str] = []
    minus: list[str] = []
    chain = chain or {}
    if chain.get("ok"):
        if not chain["mint_ok"]:
            blocks.append("mint")
        if not chain["freeze_ok"]:
            blocks.append("freeze")
        blocks += chain.get("danger", [])
    if f.get("mint_ok") is False and "mint" not in blocks:
        blocks.append("mint")
    if f.get("freeze_ok") is False and "freeze" not in blocks:
        blocks.append("freeze")
    if f.get("honeypot"):
        blocks.append("honeypot")
    if rt is not None and rt < -MAX_ROUNDTRIP:
        blocks.append("roundtrip")
    liq = f.get("liq") or 0
    if liq < MIN_LIQ:
        blocks.append("liq")
    if (f.get("buys_h1") or 0) >= 30 and f.get("sells_h1") == 0:
        blocks.append("no_sells")
    smart = max(f.get("smart") or 0, f.get("smart_buys") or 0)
    age_h = f.get("age_h")
    if age_h is not None and age_h * 60 < MIN_AGE_MIN and smart < 2:
        blocks.append("young")
    if (f.get("chg1h") or 0) > LATE_1H or (f.get("chg5m") or 0) > LATE_5M:
        blocks.append("late")
    for k, lim in (("top10", 0.5), ("bundler", 0.3), ("insider", 0.3), ("snipers", 0.3), ("rug", 0.3)):
        if (f.get(k) or 0) > lim:
            blocks.append(k)
    if (f.get("dev") or 0) > 0.15 and f.get("dev_sold") is not True:
        blocks.append("dev")
    if (f.get("rugcheck") or 0) >= 60 or f.get("rug_danger"):
        blocks.append("rugcheck")
    if avoid:
        from .pulse import passes
        if not passes("learned", f, avoid):
            blocks.append("learned")

    score = 50.0

    def add(pts: float, why: str) -> None:
        nonlocal score
        score += pts
        (plus if pts > 0 else minus).append(why)

    if smart:
        add(min(24, 8 * smart), f"умные деньги: {smart}")
    kol = max(f.get("kol_buys") or 0, f.get("calls") or 0, f.get("kol") or 0)
    if kol:
        add(min(15, 5 * kol), f"KOL/коллы: {kol}")
    bs = f.get("bs")
    if bs is not None:
        if bs > 1.3:
            add(8, f"покупок в {bs:.1f} раза больше продаж")
        elif bs < 0.9:
            add(-10, "продаж больше, чем покупок")
    if liq >= 100_000:
        add(12, f"ликвидность {_usd(liq)}")
    elif liq >= 50_000:
        add(8, f"ликвидность {_usd(liq)}")
    elif liq < 20_000:
        add(-8, f"ликвидность всего {_usd(liq)}")
    holders = f.get("holders")
    if holders is not None:
        if holders >= 500:
            add(6, f"холдеров {holders}")
        elif holders < 100:
            add(-8, f"холдеров всего {holders}")
    if f.get("dev_sold") is True or (f.get("dev") is not None and f["dev"] <= 0.05):
        add(6, "разработчик продал или держит ≤ 5%")
    if f.get("top10") is not None:
        if f["top10"] < 0.2:
            add(6, "топ-10 держат < 20%")
        elif f["top10"] > 0.3:
            add(-6, f"топ-10 держат {f['top10']:.0%}")
    for k, label in (("bundler", "бандлы"), ("insider", "инсайдеры"), ("snipers", "снайперы")):
        if 0.1 <= (f.get(k) or 0) <= 0.3:
            add(-6, f"{label} {f[k]:.0%}")
    if f.get("rug") is not None:
        if f["rug"] < 0.1:
            add(6, "риск rug низкий")
        elif f["rug"] >= 0.1:
            add(-6, f"риск rug {f['rug']:.2f}")
    if (f.get("lp_locked") or 0) >= 90:
        add(5, "ликвидность заблокирована")
    if age_h is not None:
        if 1 <= age_h <= 24:
            add(4, "возраст 1–24 ч")
        elif age_h < 0.5:
            add(-6, "совсем новый")
    chg5 = f.get("chg5m")
    if chg5 is not None and 2 <= chg5 <= 25:
        add(5, f"импульс {chg5:+.0f}% за 5 мин")
    if (f.get("chg1h") or 0) > 80:
        add(-8, f"уже {f['chg1h']:+.0f}% за час")
    if f.get("ai_related") is True:
        add(10, "ИИ: новость именно об этом токене")
    kp = f.get("kind_pts")
    if kp and kp[0]:
        add(float(kp[0]), str(kp[1]))
    if rt is not None:
        if rt >= -0.02:
            add(5, f"вход+выход всего {-rt:.1%}")
        elif rt < -0.04:
            add(-6, f"вход+выход {-rt:.1%}")
    for s in f.get("src") or []:
        avg = (src_avg or {}).get(s)
        if avg is None:
            continue
        if avg > 0:
            add(5, f"источник «{SRC_TEXT.get(s, s)}» в плюсе на демо")
        else:
            add(-10, f"источник «{SRC_TEXT.get(s, s)}» в минусе на демо")
    raw, score = score, max(0.0, min(100.0, score))
    return {"score": round(score), "raw": round(raw), "blocks": blocks, "plus": plus, "minus": minus,
            "ok": not blocks and score >= min_score}


def band(score: float) -> str:
    return "85" if score >= 85 else "75" if score >= 75 else "65" if score >= 65 else "lo"


# --- снайпер ----------------------------------------------------------------------------------------------------

class Sniper:
    def __init__(self, b: ArbitrageBot) -> None:
        self.b = b
        self._lock = asyncio.Lock()
        self.wake = asyncio.Event()  # новость или свежий кандидат — проверить сразу, не дожидаясь шага
        self.last_error: str | None = None
        self.hist = History(self)  # 📚 учёба на прошлых и свежих новостях (bot/sniper_history.py)

    @property
    def st(self) -> dict:
        cs = self.b.copy.st
        st = cs.get("sniper")
        if not isinstance(st, dict):
            st = cs["sniper"] = {}
        for k, v in new_state().items():
            if k not in st:
                st[k] = type(v)(v) if isinstance(v, (list, dict)) else v
        return st

    def _changed(self) -> None:
        self.b.copy.changes += 1

    # --- кандидаты ----------------------------------------------------------------------------------------------

    def offer(self, picks: list[dict]) -> int:
        """⚡ Пульс нашёл новых кандидатов → в очередь (проверим на ближайшем шаге). Возвращает, сколько добавлено."""
        st = self.st
        if not st["on"]:
            return 0
        now = time.time()
        n = 0
        for p in picks or []:
            mint = p.get("mint")
            chg1h = (p.get("f") or {}).get("chg1h")
            if chg1h is not None and chg1h >= 50:  # 📚 уже «выстрелил» — была ли перед этим новость?
                self.hist.pump_seen(p.get("symbol") or "", float(chg1h), now)
            if not mint or mint in st["open"] or now - st["seen"].get(mint, 0) < SEEN_SEC:
                continue
            if any(c["mint"] == mint for c in st["queue"]):
                continue
            f = dict(p.get("f") or {})
            st["queue"].append({"mint": mint, "symbol": p.get("symbol") or _short(mint),
                                "src": sorted(f.get("src") or [], key=_prio),
                                "f": f, "at": now, "news": "", "who": p.get("who") or ""})
            n += 1
        if n:
            del st["queue"][:-QUEUE_MAX]
            self._changed()
            self.wake.set()
        return n

    async def process_news(self, events: list[dict], now: float | None = None) -> int:
        """📰 Свежие новости → тикеры/названия → главный токен на Solana → в очередь (первыми). → сколько добавил."""
        now = time.time() if now is None else now
        st = self.st
        if not st["on"] or not events:
            return 0
        hist = self.hist
        if not hist.st["backfilled"]:
            n = hist.backfill_archive(now)  # один раз: весь архив новостей — в разбор прошлых новостей
            if n:
                log.info("Снайпер: %s прошлых новостей с токенами — в разбор", n)
        try:
            known = set(self.b.news.known())
        except Exception:
            known = set()
        terms: list[tuple[str, str, dict]] = []
        for e in events:
            title = e.get("title") or ""
            t_news = float(e.get("t") or now)
            found = extract_terms(title, known)
            if found:
                hist.note_title(title, t_news)
            old = e.get("old") or now - t_news > 3 * 3600
            for t, kind in found:
                if old:  # прошлая новость: не торговать, а разобрать по свечам, что было после неё
                    hist.queue_past(t, kind, title, t_news, now)
                elif now - st["terms"].get(t.upper(), 0) >= TERM_SEEN_SEC:
                    terms.append((t, kind, e))
        terms.sort(key=lambda x: {"cashtag": 0, "ticker": 1}.get(x[1], 2))
        added = 0
        for term, kind, e in terms[:NEWS_TERMS_PER_TICK]:
            st["terms"][term.upper()] = now
            try:
                pairs = await self.b.dex.search(term)
            except Exception as ex:
                log.info("Снайпер: поиск %s: %s", term, ex)
                continue
            pair, why = pick_token(pairs, term)
            if pair is None:
                self._skip(term.upper(), why, now, src="news")
                continue
            nkind = classify(e.get("title") or "")
            hist.track(pair, nkind, float(e.get("t") or now), e.get("title") or "", now)  # 📚 смотрим 24 ч в любом случае
            if e.get("cat") in NEGATIVE_CATS or nkind == "scam":
                self._skip(pair.symbol[:16], "плохая новость (скам, взлом, иск) — не покупаю, только наблюдаю", now,
                           "news", "bad_news")
                continue
            if pair.address in st["open"] or now - st["seen"].get(pair.address, 0) < SEEN_SEC:
                continue
            st["queue"].insert(0, {"mint": pair.address, "symbol": pair.symbol[:16], "src": ["news"], "f": {},
                                   "at": now, "news": (e.get("title") or "")[:200], "who": "", "kind": kind})
            st["found"] += 1
            added += 1
        st["terms"] = {k: v for k, v in st["terms"].items() if now - v < TERM_SEEN_SEC}
        del st["queue"][QUEUE_MAX:]
        self._changed()
        if st["queue"]:
            self.wake.set()
        return added

    # --- шаг ----------------------------------------------------------------------------------------------------

    async def step(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        st = self.st
        if self._lock.locked():
            return []
        async with self._lock:
            st["last_step"] = now
            events: list[dict] = []
            if st["open"] or st["after"]:
                events += await self._manage(now)
            if st["on"]:
                await self._sol_sample(now)
                try:
                    await self.hist.measure(now)
                    await self.hist.past_step(now)
                except Exception as ex:
                    log.info("Снайпер: история: %s", ex)
                e = await self._tune(now)
                if e:
                    events.append(e)
            if st["on"] and st["queue"]:
                # сначала самые информативные: новость, умные деньги, KOL… (у кого больше умных денег — раньше)
                st["queue"].sort(key=lambda c: (_prio(c["src"][0]) if c["src"] else 99,
                                                -max((c.get("f") or {}).get("smart") or 0,
                                                     (c.get("f") or {}).get("smart_buys") or 0)))
                batch, st["queue"] = st["queue"][:PER_STEP], st["queue"][PER_STEP:]
                for c in batch:
                    try:
                        e = await self._consider(c, now)
                    except Exception as ex:
                        log.exception("Снайпер: проверка %s", c.get("symbol"))
                        self.last_error = f"{type(ex).__name__}: {ex}"[:160]
                        e = None
                    if e:
                        events.append(e)
                self._changed()
            return events

    def _roll_day(self, now: float) -> list:
        d = self.st["day"]
        if d[0] != _day(now):
            d[:] = [_day(now), 0, 0.0, 0.0, round(self.equity(), 2)]
        while len(d) < 5:  # состояние до v54.1
            d.append(0.0 if len(d) == 3 else round(self.equity(), 2))
        return d

    # --- защита: когда не открывать новых сделок ---------------------------------------------------------------

    async def _sol_sample(self, now: float) -> None:
        st = self.st
        if st["sol"] and now - st["sol"][-1][0] < SOL_EVERY:
            return
        try:
            price = await self.b.copy.sol_usd()
        except Exception:
            return
        if price:
            st["sol"] = [x for x in st["sol"] if now - x[0] < 4500] + [[round(now), round(price, 3)]]

    def sol_change(self, now: float) -> float | None:
        """Как изменилась цена SOL примерно за час (%)."""
        pts = [x for x in self.st["sol"] if 2700 <= now - x[0] <= 4500]
        if not pts or not self.st["sol"]:
            return None
        return (self.st["sol"][-1][1] / pts[0][1] - 1) * 100

    def pause_reason(self, now: float) -> str | None:
        """Почему сейчас не открывать новых сделок (None — можно). Проверяется до запросов в сеть."""
        st = self.st
        if st["pause_until"] > now:
            left = int((st["pause_until"] - now) // 60)
            return f"{st['pause_why']} — пауза ещё {left} мин"
        d = self._roll_day(now)
        if d[4] and d[3] <= -DAY_DD * d[4]:
            return f"демо-счёт сегодня {d[3]:+.2f}$ (−{DAY_DD:.0%} и больше) — до завтра без новых сделок"
        sc = self.sol_change(now)
        if sc is not None and sc <= SOL_DROP:
            return f"SOL {sc:+.1f}% за час — мемкоины в такие часы падают сильнее, жду"
        try:
            p = self.b.news.pause(now)
        except Exception:
            p = None
        if p:
            return f"{p[1]} — новые покупки на паузе"
        return None

    def _skip(self, symbol: str, why: str, now: float, src: str = "", key: str = "") -> None:
        st = self.st
        st["skips"] = (st["skips"] + [{"at": now, "symbol": symbol[:16], "why": why[:160], "src": src}])[-SKIPS_KEEP:]
        if key:
            st["why"][key] = st["why"].get(key, 0) + 1

    def src_avg(self) -> dict:
        out = {}
        for s, (n, total, _w) in self.st["srcs"].items():
            if n >= GRAD_N:
                out[s] = total / n
        return out

    def passed(self, src: str) -> bool:
        n, total, wins = self.st["srcs"].get(src, [0, 0.0, 0])
        return n >= GRAD_N and total / n >= GRAD_AVG and wins / n >= GRAD_WIN

    def real_ready(self) -> str | None:
        """Можно ли сейчас реальную сделку. None — можно, иначе почему нет."""
        st = self.st
        if not st["real"]:
            return "реальный режим выключен"
        if not self.b.meme.configured:
            return "кошелёк бота не подключён (/meme)"
        d = self._roll_day(time.time())
        if d[2] <= -REAL_DAY_LOSS:
            return f"дневной лимит убытка ${REAL_DAY_LOSS:g}"
        if sum(1 for p in st["open"].values() if p["live"]) >= REAL_MAX_OPEN:
            return f"уже {REAL_MAX_OPEN} реальные позиции"
        return None

    async def _features(self, c: dict, now: float) -> tuple[dict, object | None]:
        """Свежие цифры: DexScreener (цена, ликвидность, покупки/продажи) + GMGN/RugCheck."""
        from .pulse import Pulse

        pairs = await self.b.copy._pairs([c["mint"]])
        pair = pairs.get(c["mint"])
        if pair is None or not pair.price_usd:
            return {}, None
        old = c.get("f") or {}
        g = {k: v for k, v in old.items() if k not in ("liq", "mcap", "vol", "chg5m", "chg1h", "bs", "age_h", "src")}
        f = Pulse._features(pair, g, set(c["src"]), now)
        for k in ("honeypot", "mint_ok", "freeze_ok"):
            if old.get(k) is not None:
                f[k] = old[k]
        f["buys_h1"], f["sells_h1"] = pair.buys_h1, pair.sells_h1
        if f.get("top10") is None or f.get("rug") is None:
            chk = await self.b.pulse.token_check(c["mint"], now)
            for k, v in (chk or {}).items():
                if k in ("top10", "dev", "insider", "bundler", "rug", "holders", "dev_sold", "honeypot", "mint_ok",
                         "freeze_ok") and v is not None and f.get(k) is None:
                    f[k] = v
        rug = await self.b.dex.rug_safe(c["mint"])
        if rug:
            f["rugcheck"] = rug.get("score")
            f["lp_locked"] = rug.get("lp_locked")
            f["rug_danger"] = [r["name"] for r in rug.get("risks", []) if r.get("level") == "danger"][:3]
        return f, pair

    async def _chain(self, mint: str) -> dict:
        try:
            info = await self.b.copy.rpc.call("getAccountInfo", [mint, {"encoding": "jsonParsed",
                                                                         "commitment": "confirmed"}])
        except Exception as e:
            log.info("Снайпер: блокчейн %s: %s", mint, e)
            return {"ok": False}
        return chain_flags(info)

    async def _ai_related(self, c: dict, pair) -> bool | None:
        ai = getattr(self.b, "ai", None)
        if ai is None or not ai.configured or not c.get("news"):
            return None
        from .mentors import parse_json
        age = pair.age_hours() if pair is not None else None
        msg = [{"role": "system", "content": "Ты проверяешь мемкоины. Отвечай только JSON."},
               {"role": "user", "content": (
                   f"Новость: {c['news']}\nТокен на Solana: {pair.symbol} ({pair.name}), возраст "
                   f"{age if age is None else round(age, 1)} ч, капитализация {_usd(pair.market_cap or pair.fdv)}.\n"
                   + (f"{self.hist.ai_hint(classify(c['news']))}\n" if self.hist.ai_hint(classify(c["news"])) else "")
                   + "Эта новость именно об этом токене (а не о другом проекте или копии с тем же тикером)? "
                   'Ответ: {"related": true|false, "why": "до 80 символов по-русски"}')}]
        try:
            raw = await asyncio.wait_for(ai.client.chat(msg, max_tokens=120, background=True), 25)
            data = parse_json(raw)
        except Exception as e:
            log.info("Снайпер: ИИ: %s", e)
            return None
        v = data.get("related") if isinstance(data, dict) else None
        return v if isinstance(v, bool) else None

    async def _consider(self, c: dict, now: float) -> dict | None:
        st = self.st
        mint, sym = c["mint"], c["symbol"]
        src = c["src"][0] if c["src"] else "?"
        st["seen"][mint] = now
        st["seen"] = {m: t for m, t in st["seen"].items() if now - t < SEEN_SEC}
        if mint in st["open"]:
            return None
        d = self._roll_day(now)
        if len(st["open"]) >= MAX_OPEN or d[1] >= DAY_MAX:
            self._skip(sym, f"лимит: {MAX_OPEN} позиции одновременно или {DAY_MAX} сделок в день", now, src, "limit")
            return None
        why_pause = self.pause_reason(now)
        if why_pause:
            self._skip(sym, why_pause, now, src, "pause")
            return None
        st["checked"] += 1
        f, pair = await self._features(c, now)
        if pair is None:
            self._skip(sym, BLOCK_TEXT["price"], now, src, "price")
            return None
        sym = pair.symbol[:16] or sym
        if c.get("news"):
            f["kind_pts"] = list(self.hist.kind_points(classify(c["news"])))
        avoid = list(self.b.pulse.st.get("avoid") or [])
        pre = assess(f, None, None, self.src_avg(), st["min_score"], avoid)
        if pre["blocks"]:
            return self._reject(sym, pre, now, src)
        chain = await self._chain(mint)
        pre = assess(f, chain, None, self.src_avg(), st["min_score"], avoid)
        if pre["blocks"]:
            return self._reject(sym, pre, now, src)
        live = src_ok = False
        why_demo = self.real_ready()
        if why_demo is None:
            src_ok = self.passed(src)
            live = src_ok
        usd = self._size(live, pre["score"], pair.liquidity_usd)
        sol = await self.b.copy.sol_usd()
        if not sol:
            self._skip(sym, "нет цены SOL", now, src, "price")
            return None
        try:
            rt = await self.b.meme.roundtrip(mint, int(usd / sol * 1_000_000_000))
        except Exception as e:
            text = str(e)
            if "honeypot" in text or "нельзя продать" in text:
                f["honeypot"] = True
                rt = None
            else:
                self._skip(sym, f"Jupiter: {text[:100]}", now, src, "jupiter")
                return None
        if c.get("news"):
            f["ai_related"] = await self._ai_related(c, pair)
            if f["ai_related"] is False:
                self._skip(sym, BLOCK_TEXT["unrelated"], now, src, "unrelated")
                return None
            if f["ai_related"] is None and c.get("kind") == "name":
                self._skip(sym, "в новости только название, а ИИ не ответил — не угадываю", now, src, "unrelated")
                return None
        a = assess(f, chain, rt, self.src_avg(), st["min_score"], avoid)
        if not a["ok"]:
            return self._reject(sym, a, now, src)
        return await self._open(c, f, pair, a, rt or 0.0, usd, live, now, src)

    def _reject(self, sym: str, a: dict, now: float, src: str) -> None:
        if a["blocks"]:
            k = a["blocks"][0]
            self._skip(sym, BLOCK_TEXT.get(k, k) + (f" (+ ещё {len(a['blocks']) - 1})" if len(a["blocks"]) > 1 else ""),
                       now, src, k)
        else:
            self._skip(sym, f"оценка {a['score']} < {self.st['min_score']}"
                       + (f": {', '.join(a['minus'][:2])}" if a["minus"] else ""), now, src, "score")
        return None

    def equity(self) -> float:
        st = self.st
        return st["cash"] + sum(p["usd"] * (p["last"] / p["entry"]) for p in st["open"].values() if not p["live"])

    def size_mult(self, score: float | None) -> float:
        """Уверенность → размер: оценка 65–74 — 0.6 доли, 75–84 — полная, 85+ — 1.4. Если полоса оценок по фактам
        демо в минусе (8+ сделок) — половина."""
        if score is None:
            return 1.0
        bnd = band(score)
        m = SIZE_MULT.get(bnd, 0.6)
        b = self.st["bands"].get(bnd)
        if b and b[0] >= 8 and b[1] / b[0] < 0:
            m *= 0.5
        return m

    def _size(self, live: bool, score: float | None = None, liq: float | None = None) -> float:
        m = self.size_mult(score)
        if live:
            usd = min(float(self.st["real_usd"]) * m, REAL_MAX_USD)
        else:
            usd = min(DEMO_MAX, self.equity() * DEMO_SHARE * m)
        if liq:
            usd = min(usd, liq * LIQ_SHARE)
        return max(0.5 if live else DEMO_MIN, round(usd, 2))

    async def _open(self, c: dict, f: dict, pair, a: dict, rt: float, usd: float, live: bool, now: float,
                    src: str) -> dict | None:
        st = self.st
        mint, sym = c["mint"], pair.symbol[:16]
        sig = ""
        if live:
            try:
                await self.b.meme.buy(mint, usd, source="sniper", symbol=sym, now=now)
            except Exception as e:
                self._skip(sym, f"реальная покупка не прошла: {str(e)[:120]}", now, src, "real_fail")
                live = False
            else:
                sig = "real"
                usd = float(self.b.meme.st["positions"].get(mint, {}).get("usd_in") or usd)
        if not live:
            if st["cash"] < DEMO_MIN:
                self._skip(sym, "на демо-счёте кончились деньги — /sniper reset", now, src, "cash")
                return None
            usd = min(usd, st["cash"])
            st["cash"] = round(st["cash"] - usd, 4)
        d = self._roll_day(now)
        d[1] += 1
        st["open"][mint] = {"mint": mint, "symbol": sym, "src": src, "srcs": c["src"], "live": live, "usd": usd, "usd0": usd,
                            "entry": pair.price_usd, "last": pair.price_usd, "max": pair.price_usd,
                            "liq0": pair.liquidity_usd or 0, "rt": rt, "score": a["score"], "at": now, "half": False,
                            "realized": 0.0, "news": c.get("news", "")[:140], "sig": sig, "path": []}
        self._changed()
        mode = "💵 <b>Купил по-настоящему</b>" if live else "🧪 <b>Демо-покупка</b>"
        why = ", ".join(a["plus"][:4]) or "проверки пройдены"
        head = f"🎯 {mode} {html.escape(sym)} на ${usd:.2f} · оценка <b>{a['score']}</b>/100"
        src_line = (f"📰 {html.escape(c['news'][:140])}" if c.get("news") else
                    f"Откуда: {html.escape(', '.join(SRC_TEXT.get(s, s) for s in c['src']))}"
                    + (f" ({html.escape(c['who'])})" if c.get("who") else ""))
        text = (f"{head}\n{src_line}\n✅ {html.escape(why)}\nЛиквидность {_usd(pair.liquidity_usd)}, капитализация "
                f"{_usd(pair.market_cap or pair.fdv)}, вход+выход {-rt:.1%}.\n"
                f"Выход: {sx.rules_text(st['exit'])}, максимум {HOLD_SEC // 3600} ч.")
        if not st["notify"] and not live:
            return None
        return {"text": text, "buttons": [("📈 График", f"https://dexscreener.com/solana/{mint}"),
                                          ("💸 Продать сейчас", f"cb:sn:sell:{mint}")], "mint": mint, "signal": False}

    # --- ведение позиций -------------------------------------------------------------------------------------------

    def exit_why(self, pos: dict, price: float, liq: float | None, now: float, pair=None) -> tuple[str | None, bool]:
        """(почему выходим, только половину?) Правила — из st["exit"] (подбираются по фактам, bot/sniper_exits.py)."""
        x = self.st["exit"]
        r = price / pos["entry"] - 1
        mx = pos["max"] / pos["entry"] - 1
        age = now - pos["at"]
        if liq is not None and pos["liq0"]:
            if liq < pos["liq0"] * (1 - RUG_LIQ_DROP):
                return "ликвидность упала вдвое — похоже на rug", False
            if r < 0 and liq < pos["liq0"] * 0.7:
                return "ликвидность −30% и цена ниже входа — выхожу заранее", False
        key, half = sx.exit_rule(r, mx, pos["half"], age, x)
        if key:
            text = sx.why_text(key, x)
            if key == "trail":
                text = f"откат {x['trail_gap']:.0%} от максимума {mx:+.0%} — фиксирую"
            return text, half
        if (pair is not None and r < 0 and age >= 600 and pair.sells_h1 >= PRESSURE_SELLS
                and pair.sells_h1 > 2 * max(1, pair.buys_h1)):
            return f"продавцы давят ({pair.sells_h1} продаж на {pair.buys_h1} покупок за час) — выхожу до стопа", False
        if age >= HOLD_SEC:
            return f"{HOLD_SEC // 3600} часов", False
        return None, False

    async def _manage(self, now: float) -> list[dict]:
        st = self.st
        try:
            pairs = await self.b.copy._pairs(list(st["open"]) + [m for m in st["after"] if m not in st["open"]])
        except Exception as e:
            self.last_error = f"цены: {e}"[:160]
            return []
        self._follow_after(pairs, now)
        events = []
        for mint, pos in list(st["open"].items()):
            if pos.get("sell_why"):
                why, half = pos["sell_why"], False
                pair = pairs.get(mint)
                price = pair.price_usd if pair is not None and pair.price_usd else pos["last"]
            else:
                pair = pairs.get(mint)
                if pair is None or not pair.price_usd:
                    continue
                price = pair.price_usd
                pos["last"] = price
                pos["max"] = max(pos["max"], price)
                sx.add_point(pos.setdefault("path", []), now - pos["at"], (price / pos["entry"] - 1) * 100)
                why, half = self.exit_why(pos, price, pair.liquidity_usd, now, pair)
            if pos["live"] and mint not in self.b.meme.st["positions"]:
                why, half = why or "позицию закрыл кошелёк бота (стоп /meme или вручную)", False
            if why:
                e = await self._close(pos, price, why, half, now)
                if e:
                    events.append(e)
        return events

    async def _close(self, pos: dict, price: float, why: str, half: bool, now: float) -> dict | None:
        st = self.st
        mint = pos["mint"]
        part = 0.5 if half else 1.0
        if pos["live"]:
            if half:  # реальные — целиком: частичная продажа через Jupiter — лишняя комиссия на маленькой сумме
                part, half = 1.0, False
                why = f"+{self.st['exit']['half_at']:.0%}: фиксирую (на маленькой сумме продаю целиком)"
            if mint in self.b.meme.st["positions"]:
                res = await self.b.meme.sell(mint, f"снайпер: {why}", now)
                if mint in self.b.meme.st["positions"]:
                    pos["sell_why"] = why
                    return res
        gross = price / pos["entry"]
        usd = pos["usd"] * part
        proceeds = usd * gross * (1 + pos["rt"]) - 2 * FEE_USD * part
        pnl = proceeds - usd
        if pos["live"]:  # точный итог — из записи кошелька бота (настоящая сумма продажи)
            rec = next((c for c in reversed(self.b.meme.st["closed"]) if c.get("mint") == mint
                        and c.get("closed", 0) >= pos["at"] and c.get("pnl_usd") is not None), None)
            if rec is not None:
                pnl = float(rec["pnl_usd"])
        if not pos["live"]:
            st["cash"] = round(st["cash"] + max(0.0, proceeds), 4)
        if half and part < 1:
            pos["usd"] -= usd
            pos["realized"] += pnl
            pos["half"] = True
            self._changed()
            return {"text": f"🎯 💰 {html.escape(pos['symbol'])}: {html.escape(why)} — <b>{pnl:+.2f}$</b>. "
                            "Остаток веду со стопом за ценой.", "buttons": [], "signal": False}
        total = pnl + pos["realized"]
        base = pos.get("usd0") or usd
        pct = total / base * 100 if base else 0.0
        st["open"].pop(mint, None)
        # 📈 следим за ценой до 6 ч от покупки и после продажи: по этим путям бот подбирает правила выхода
        if len(st["after"]) >= AFTER_MAX:
            st["after"].pop(min(st["after"], key=lambda m: st["after"][m]["at"]))
        st["after"][mint] = {"at": pos["at"], "entry": pos["entry"], "rt": pos["rt"], "p": pos.get("path") or []}
        s = st["srcs"].setdefault(pos["src"], [0, 0.0, 0])
        pause_note = ""
        if not pos["live"]:
            d = self._roll_day(now)
            d[3] = round(d[3] + total, 2)
            st["dstreak"] = 0 if total > 0 else st["dstreak"] + 1
            if st["dstreak"] >= PAUSE_STREAK:
                st["pause_until"] = now + PAUSE_SEC
                st["pause_why"] = f"{PAUSE_STREAK} сделки подряд в минус"
                st["dstreak"] = 0
                pause_note = f"\n⏸ {PAUSE_STREAK} сделки подряд в минус — 2 часа без новых покупок (рынок не мой)"
            s[0] += 1
            s[1] = round(s[1] + pct, 3)
            s[2] += pct > 0
            bnd = st["bands"].setdefault(band(pos["score"]), [0, 0.0, 0])
            bnd[0] += 1
            bnd[1] = round(bnd[1] + pct, 3)
            bnd[2] += pct > 0
        else:
            d = self._roll_day(now)
            d[2] = round(d[2] + total, 2)
            st["streak"] = 0 if total > 0 else st["streak"] + 1
            if st["streak"] >= LOSS_STREAK or d[2] <= -REAL_DAY_LOSS:
                st["real"] = False
                st["reverted"] = ("две реальные сделки подряд в минус" if st["streak"] >= LOSS_STREAK
                                  else f"дневной лимит убытка ${REAL_DAY_LOSS:g}")
                st["streak"] = 0
        st["closed"] = (st["closed"] + [{"symbol": pos["symbol"], "mint": mint, "pct": round(pct, 1),
                                          "usd": round(total, 2), "why": why, "src": pos["src"], "live": pos["live"],
                                          "score": pos["score"], "at": pos["at"], "closed": now}])[-CLOSED_KEEP:]
        note = self._learn(now)
        self._changed()
        if not st["notify"] and not pos["live"]:
            return None
        mode = "💵" if pos["live"] else "🧪"
        text = (f"🎯 {mode} {'✅' if total > 0 else '🔻'} <b>{html.escape(pos['symbol'])}</b> закрыт ({html.escape(why)}): "
                f"<b>{pct:+.1f}%</b>, {total:+.2f}$" + (f"\nДемо-счёт: ${self.equity():.2f}" if not pos["live"] else "")
                + (f"\n⚠️ Реальный режим выключен: {st['reverted']}" if pos["live"] and not st["real"] else "")
                + (f"\n🎓 {note}" if note else "") + pause_note)
        return {"text": text, "buttons": [], "signal": False}

    def _follow_after(self, pairs: dict, now: float) -> None:
        """Цены уже проданных токенов до 6 ч от покупки → путь цены; готовый путь — в базу для подбора правил."""
        st = self.st
        for mint, a in list(st["after"].items()):
            if mint in st["open"]:
                continue
            pair = pairs.get(mint)
            if pair is not None and pair.price_usd and a["entry"]:
                sx.add_point(a["p"], now - a["at"], (pair.price_usd / a["entry"] - 1) * 100)
            if now - a["at"] >= HOLD_SEC:
                st["after"].pop(mint)
                if len(a["p"]) >= 3:
                    st["paths"] = (st["paths"] + [{"p": a["p"], "rt": a["rt"]}])[-PATHS_KEEP:]
                    st["tune"]["new"] = int(st["tune"].get("new") or 0) + 1

    async def _tune(self, now: float) -> dict | None:
        """Раз в 6 ч (если появились новые пути): подобрать правила выхода по фактам (в отдельном потоке)."""
        st = self.st
        t = st["tune"]
        if len(st["paths"]) < sx.TUNE_MIN or not t.get("new") or now - float(t.get("at") or 0) < TUNE_EVERY:
            return None
        t["at"], t["new"] = now, 0
        paths, cur = list(st["paths"]), dict(st["exit"])
        try:
            res = await asyncio.to_thread(sx.tune, paths, cur)
        except Exception as e:
            log.info("Снайпер: подбор правил: %s", e)
            return None
        t["n"] = len(paths)
        t["cur_avg"] = round(sx.avg(paths, cur), 2)
        self._changed()
        if res is None:
            t["note"] = f"проверил {len(paths)} сделок: текущие правила не хуже других"
            return None
        new, old_avg, new_avg = res
        st["exit"] = new
        t["note"] = (f"по {len(paths)} сделкам новые правила дают в среднем {new_avg:+.1f}% за сделку вместо "
                     f"{old_avg:+.1f}%")
        st["notes"] = (st["notes"] + [{"at": now, "text": "правила выхода: " + sx.rules_text(new)}])[-10:]
        return {"text": f"🎯 🎓 <b>Снайпер подобрал правила выхода по фактам</b>\n{html.escape(t['note'])} "
                        f"(и на каждой половине сделок отдельно).\nТеперь: {html.escape(sx.rules_text(new))}.",
                "buttons": [], "signal": False}

    def _learn(self, now: float) -> str | None:
        """Если сделки с оценкой 65–74 (или 75–84) доказанно в минусе — поднять порог. Ниже 65 — никогда."""
        st = self.st
        cur = int(st["min_score"])
        b = st["bands"].get(band(cur))
        if cur >= MAX_SCORE_LIMIT or not b or b[0] < BAND_N or b[1] / b[0] >= 0:
            return None
        st["min_score"] = cur + SCORE_STEP
        st["notes"] = (st["notes"] + [{"at": now, "text": f"порог {cur} → {cur + SCORE_STEP}"}])[-10:]
        return (f"Сделки с оценкой {cur}–{cur + SCORE_STEP - 1}: {b[0]} шт., в среднем {b[1] / b[0]:+.1f}% — "
                f"поднимаю порог покупки до {cur + SCORE_STEP}")

    # --- управление ------------------------------------------------------------------------------------------------

    def on_panic(self) -> None:
        if self.st["real"]:
            self.st["real"] = False
            self.st["reverted"] = "ты нажал /stop"
            self._changed()

    def reset_demo(self) -> None:
        st = self.st
        st["open"] = {m: p for m, p in st["open"].items() if p["live"]}
        st["cash"] = DEMO_START
        st["closed"] = [c for c in st["closed"] if c["live"]]
        st["srcs"], st["bands"], st["why"], st["skips"] = {}, {}, {}, []
        st["min_score"] = MIN_SCORE
        self._changed()

    def sell_all(self) -> int:
        n = 0
        for pos in self.st["open"].values():
            pos["sell_why"] = "продать всё (по команде)"
            n += 1
        self._changed()
        return n

    # --- тексты ----------------------------------------------------------------------------------------------------

    def demo_rets(self) -> list[float]:
        return [float(c["pct"]) for c in self.st["closed"] if not c["live"]]

    def status_dict(self) -> dict:
        st = self.st
        rets = self.demo_rets()
        return {"on": st["on"], "real": st["real"], "equity": round(self.equity(), 2), "open": len(st["open"]),
                "trades": len(rets), "avg": round(sum(rets) / len(rets), 2) if rets else None,
                "wins": sum(1 for r in rets if r > 0), "min_score": st["min_score"],
                "passed": [s for s in st["srcs"] if self.passed(s)], "checked": st["checked"],
                "history": {k: self.hist.kind_stats(k) for k in self.hist.st["kinds"]},
                "pumps_with_news": self.hist.pump_line()}

    def short_line(self) -> str:
        d = self.status_dict()
        if not d["on"]:
            return ""
        res = f", в среднем {d['avg']:+.1f}%" if d["avg"] is not None else ""
        return (f"🎯 Снайпер: демо ${d['equity']:.2f}, сделок {d['trades']}{res}, открыто {d['open']}"
                + (" · 💵 реал вкл" if d["real"] else "") + " — /sniper")

    def text(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        st = self.st
        d = self.status_dict()
        mode = ("💵 реальные сделки для источников, сдавших экзамен" if st["real"] else "🧪 только демо")
        lines = [f"🎯 <b>Снайпер мемкоинов</b> — {'🟢 работает' if st['on'] else '⚪️ выключен'}, {mode}",
                 f"Демо-счёт: <b>${d['equity']:.2f}</b> (старт ${DEMO_START:g}) · проверено токенов {st['checked']} · "
                 f"порог оценки {st['min_score']}/100"]
        if st["reverted"] and not st["real"]:
            lines.append(f"↩️ Реальный режим выключен: {html.escape(st['reverted'])}")
        pz = self.pause_reason(now) if st["on"] else None
        if pz:
            lines.append(f"⏸ Новые покупки на паузе: {html.escape(pz)}")
        lines.append(f"🛡 Выход: {html.escape(sx.rules_text(st['exit']))}; ликвидность −30% в минусе, давление "
                     f"продавцов, час без движения, {HOLD_SEC // 3600} ч — выход. Размер: 0.6–1.4 доли по оценке, "
                     f"≤ 0.5% ликвидности")
        if st["tune"].get("note"):
            lines.append(f"🎓 Правила выхода: {html.escape(st['tune']['note'])}")
        elif len(st["paths"]) < sx.TUNE_MIN:
            lines.append(f"🎓 Подбор правил выхода по фактам — после {sx.TUNE_MIN} сделок (сейчас {len(st['paths'])})")
        if not self.b.pulse.st.get("on"):
            lines.append("⚠️ Пульс выключен — кандидаты будут только из новостей. Включить: /pulse")
        if not self.b.news.st.get("on"):
            lines.append("⚠️ Новости выключены — кандидаты только из Пульса. Включить: /news on")
        if st["open"]:
            lines.append("\n<b>Открыто:</b>")
            for p in st["open"].values():
                r = (p["last"] / p["entry"] - 1) * 100
                lines.append(f"• {'💵' if p['live'] else '🧪'} {html.escape(p['symbol'])} ${p['usd']:.2f}: "
                             f"<b>{r:+.0f}%</b> (макс. {(p['max'] / p['entry'] - 1) * 100:+.0f}%), оценка {p['score']}, "
                             f"{int((now - p['at']) // 60)} мин")
        rets = self.demo_rets()
        if rets:
            lines.append(f"\n<b>Демо-итог:</b> {len(rets)} сделок, в плюс {d['wins']}, в среднем {d['avg']:+.1f}%")
        if st["srcs"]:
            lines.append("<b>По источникам</b> (экзамен для реала: ≥ 8 сделок, ≥ +5% в среднем, ≥ 40% в плюс):")
            for s, (n, total, wins) in sorted(st["srcs"].items(), key=lambda x: -x[1][0])[:6]:
                mark = "🎓 сдал" if self.passed(s) else f"{n}/{GRAD_N}" if n < GRAD_N else "не сдал"
                lines.append(f"• {html.escape(SRC_TEXT.get(s, s))}: {n} сделок, {total / n:+.1f}%, в плюс "
                             f"{wins}/{n} — {mark}")
        h = self.hist.st
        if h["past_done"] or h["kinds"] or h["track"]:
            lines.append(f"📚 История: прошлых новостей разобрано {h['past_done']}, токенов после новостей под "
                         f"наблюдением {len(h['track'])}" + (f". {self.hist.pump_line()}" if self.hist.pump_line() else "")
                         + " — /sniper history")
        if st["closed"]:
            lines.append("\n<b>Последние сделки:</b>")
            for c in st["closed"][-4:]:
                lines.append(f"• {'💵' if c['live'] else '🧪'} {html.escape(c['symbol'])} {c['pct']:+.1f}% — "
                             f"{html.escape(c['why'])}")
        if st["skips"]:
            lines.append("\n<b>Почему не купил</b> (последние):")
            for s in st["skips"][-5:]:
                lines.append(f"• {html.escape(s['symbol'])}: {html.escape(s['why'])}")
        if st["why"]:
            top = sorted(st["why"].items(), key=lambda x: -x[1])[:4]
            lines.append("Чаще всего отсеивает: " + ", ".join(f"{html.escape(BLOCK_TEXT.get(k, k))[:40]} ({n})"
                                                             for k, n in top))
        lines.append("\n<i>Проверки: права mint/freeze, Token-2022, honeypot (Jupiter), GMGN/RugCheck, ликвидность, "
                     "копии тикера, поздний вход, выученный стоп-лист. Пауза: 3 минуса подряд, −15% за день, SOL −4% "
                     "за час, шторм/макро в новостях. Большинство мемкоинов падает — смотри на итог демо, а не на "
                     "отдельные иксы.</i>")
        text = "\n".join(lines)
        return text if len(text) < 4000 else text[:3990] + "…"


# --- Telegram ---------------------------------------------------------------------------------------------------------

def keyboard(b: ArbitrageBot) -> InlineKeyboardMarkup:
    st = b.sniper.st
    rows = [[InlineKeyboardButton(text="⏸ Выключить" if st["on"] else "▶️ Включить",
                                  callback_data="sn:off" if st["on"] else "sn:on"),
             InlineKeyboardButton(text="🔄 Обновить", callback_data="sn:show")]]
    rows.append([InlineKeyboardButton(text="🧪 Только демо" if st["real"] else "💵 Реальные сделки…",
                                      callback_data="sn:demo" if st["real"] else "sn:real")])
    rows.append([InlineKeyboardButton(text="📚 Уроки истории", callback_data="sn:hist")])
    if st["open"]:
        rows.append([InlineKeyboardButton(text="💸 Продать всё", callback_data="sn:sellall")])
    rows.append([InlineKeyboardButton(text=("🔕 Без уведомлений о демо" if st["notify"] else "🔔 Уведомлять о демо"),
                                      callback_data="sn:notify")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


REAL_CONFIRM = ("💵 <b>Реальные сделки снайпера</b>\nБот будет сам покупать мемкоины с кошелька бота (/meme) — "
                "<b>только</b> из источников, сдавших экзамен на демо (≥ 8 сделок, в среднем ≥ +5%, в плюс ≥ 40%). "
                "Сделка ${usd:g}, не больше 2 позиций, дневной лимит убытка $3. Две сделки подряд в минус или /stop — "
                "назад в демо.\n⚠️ Мемкоины могут упасть до нуля за минуты. Ставь только то, что готов потерять.")


async def sniper_tick(b: ArbitrageBot) -> None:
    if b.owner_id is None:
        return
    before = b.copy.changes
    events = await b.sniper.step()
    if events:
        from .copy_ui import send_events
        await send_events(b, events)
    if b.copy.changes != before:
        b.save_copy()


async def sniper_loop(b: ArbitrageBot) -> None:
    await asyncio.sleep(90)
    while True:
        b._beats["sniper"] = time.time()
        try:
            await sniper_tick(b)
        except Exception:
            log.exception("Снайпер: цикл")
        st = b.sniper.st
        busy = st["open"] or st["queue"]
        # 📶 открытые позиции — раз в 30 с (не реже раза в минуту при экономии), без дела — раз в 2 мин;
        # новость или свежий кандидат будит сразу
        factor = b.traffic.factor()
        delay = (STEP_SEC if busy else 4 * STEP_SEC) * (min(factor, 2) if st["open"] else factor)
        try:
            await asyncio.wait_for(b.sniper.wake.wait(), delay)
        except asyncio.TimeoutError:
            pass
        b.sniper.wake.clear()


def register(b: ArbitrageBot) -> None:
    from .users_ui import is_main_owner

    dp = b.dp

    @dp.message(Command("sniper", "снайпер", "snipe"))
    async def cmd_sniper(message: Message) -> None:
        if not b._allowed(message) or message.from_user is None:
            return
        uid = message.from_user.id
        sn = b.sniper
        args = (message.text or "").split()[1:]
        head = args[0].lower() if args else ""
        if head in ("history", "история", "hist"):
            await b._answer(message, sn.hist.text(), InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🎯 Снайпер", callback_data="sn:show")]]))
            return
        if head and not b.is_owner(uid):
            await message.answer("⛔ Менять настройки снайпера может только владелец.")
            return
        if head in ("on", "вкл"):
            sn.st["on"] = True
            sn._changed()
        elif head in ("off", "выкл"):
            sn.st["on"] = False
            sn._changed()
        elif head in ("demo", "демо"):
            sn.st["real"] = False
            sn._changed()
        elif head in ("real", "реал"):
            if not is_main_owner(b, uid):
                await message.answer("Реальные сделки включает только главный владелец.")
                return
            await b._answer(message, REAL_CONFIRM.format(usd=sn.st["real_usd"]), InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Да, включить", callback_data="sn:realyes"),
                InlineKeyboardButton(text="Отмена", callback_data="sn:show")]]))
            return
        elif head in ("size", "сумма") and len(args) > 1:
            try:
                usd = max(0.5, min(float(args[1].replace(",", ".").replace("$", "")), REAL_MAX_USD))
            except ValueError:
                await message.answer("Пример: /sniper size 3 — реальная сделка $3 (от $0.5 до $10)")
                return
            sn.st["real_usd"] = usd
            sn._changed()
        elif head in ("sell", "продать"):
            n = sn.sell_all()
            await message.answer(f"Продаю все позиции снайпера ({n}) на ближайшем шаге (до 30 с).")
        elif head in ("reset", "сброс"):
            sn.reset_demo()
        b.save_copy()
        await b._answer(message, sn.text(), keyboard(b))

    @dp.callback_query(F.data.startswith("sn:"))
    async def cb_sniper(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not b.is_owner(uid):
            await cb.answer("Только владелец", show_alert=True)
            return
        sn = b.sniper
        parts = (cb.data or "").split(":")
        action = parts[1] if len(parts) > 1 else "show"
        chat = cb.message.chat.id if cb.message else uid
        if action == "hist":
            await cb.answer()
            await b._send(chat, sn.hist.text(), InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🎯 Снайпер", callback_data="sn:show")]]))
            return
        if action == "realyes":
            if not is_main_owner(b, uid):
                await cb.answer("Это включает только главный владелец", show_alert=True)
                return
            sn.st["real"] = True
            sn.st["reverted"] = ""
            sn.st["streak"] = 0
            sn._changed()
            await cb.answer("Реальные сделки включены")
            if not b.meme.configured:
                await b._send(chat, "⚠️ Кошелёк бота не подключён — пока он не подключён, сделки идут на демо. "
                                    "Как подключить: /meme")
        elif action == "real":
            await cb.answer()
            await b._send(chat, REAL_CONFIRM.format(usd=sn.st["real_usd"]), InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Да, включить", callback_data="sn:realyes"),
                InlineKeyboardButton(text="Отмена", callback_data="sn:show")]]))
            return
        elif action in ("on", "off", "demo", "notify", "sellall"):
            if action == "on":
                sn.st["on"] = True
            elif action == "off":
                sn.st["on"] = False
            elif action == "demo":
                sn.st["real"] = False
            elif action == "notify":
                sn.st["notify"] = not sn.st["notify"]
            else:
                sn.sell_all()
            sn._changed()
            await cb.answer("Готово")
        elif action == "sell" and len(parts) > 2:
            pos = sn.st["open"].get(parts[2])
            if pos is None:
                await cb.answer("Эта позиция уже закрыта", show_alert=True)
                return
            pos["sell_why"] = "продать по кнопке"
            sn._changed()
            await cb.answer("Продам на ближайшем шаге (до 30 с)")
        else:
            await cb.answer()
        b.save_copy()
        await b._send(chat, sn.text(), keyboard(b))


__all__ = ["Sniper", "assess", "chain_flags", "extract_terms", "pick_token", "register", "sniper_loop", "keyboard"]
