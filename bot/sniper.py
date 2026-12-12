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

⚡ v57 — активнее и с ИИ-судьёй (bot/meme_ai.py): до 5 кандидатов проверяются одновременно (цены — одним запросом),
до 6 демо-позиций и 30 сделок в день. Токен, прошедший правила, оценивает быстрый бесплатный ИИ (Groq ≈0.5 с, дальше
Cerebras, Cloudflare, GigaChat…): уверенное «нет» — запрет, «скорее нет» −8, «да» +6. Правила главнее ИИ, порог он не
опускает; «да» без пользы по фактам перестаёт давать баллы. /mc адрес|ссылка|$ТИКЕР — та же проверка любого токена по
просьбе, с кнопкой купить (демо; реал — только если «вручную» сдало экзамен на демо и включён /sniper real).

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
from .holders import CLUSTER_WATCH
from .holders import blocks as hold_blocks
from .holders import minus as hold_minus
from .meme_ai import BONUS, BUY_CONF, NEAR, PENALTY, VETO_CONF, MemeJudge, new_stats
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
PER_STEP = 5                  # кандидатов за шаг, проверяются одновременно (Jupiter без ключа — 30 запросов в минуту)
NEWS_TERMS_PER_TICK = 3
TERM_SEEN_SEC = 6 * 3600
MAX_OPEN = 6                  # v57: активнее на демо (реал — по-прежнему не больше 2 позиций)
DAY_MAX = 30
DEMO_START = 20.0
DEMO_SHARE = 0.2
DEMO_MIN, DEMO_MAX = 1.0, 5.0
FEE_USD = 0.02                # сеть + приоритет за одну сторону сделки
REAL_USD = 2.0
REAL_MAX_USD = 10.0
REAL_DAY_LOSS = 3.0
REAL_MAX_OPEN = 2
# v63 🧪💵 пробные реальные сделки: пока источник не сдал экзамен (мало демо-сделок), но сигнал самый сильный —
# крошечная настоящая сделка. Так бот учится на реальных исполнениях (проскальзывание, задержки), а риск — копейки.
TRIAL_USD = 1.0               # пробная сделка — $1 (или меньше, если ты поставил /sniper size меньше)
TRIAL_SCORE = 85              # только оценка 85+ …
TRIAL_DAY = 3                 # … не больше 3 пробных в день …
TRIAL_OPEN = 1                # … и не больше одной открытой пробной; ИИ-судья должен сказать «брать»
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
# 🧰 v58: взято у готовых ботов
STRONG_SCORE = 85             # такие покупаем сразу, остальные — после повторной проверки (warp-id: CONSECUTIVE_FILTER_MATCHES)
CONFIRM_MIN_SEC = 20
CONFIRM_MAX_SEC = 240
CONFIRM_LIQ = 0.85            # ликвидность за время проверки упала больше чем на 15% — не берём
CONFIRM_DROP = -0.10          # цена −10% пока проверяли — не берём
CONFIRM_PUMP = 0.40           # цена +40% пока проверяли — опоздали
RECHECK = {"young": 15 * 60, "late": 30 * 60}  # «молодой» и «опоздали» — проверить ещё раз позже (warp-id: FILTER_CHECK_DURATION)
RECHECK_TRIES = 2
RECHECK_MAX = 30
GUARD_N, GUARD_SEC, GUARD_PAUSE = 4, 6 * 3600, 3600  # 4 убытка за 6 ч — час без покупок (freqtrade: StoplossGuard)
LOCK_SEC = 24 * 3600          # потеряли на токене — сутки его не трогаем (freqtrade: CooldownPeriod)
DEV_EVERY = 600               # как часто смотреть, не продаёт ли разработчик (GMGN: авто-продажа, когда продаёт dev)
DEV_SELL = 0.5                # у разработчика стало вдвое меньше — выходим
DEV_MIN = 0.02

SRC_TEXT = {"news": "новость", "trend": "тренд GMGN", "new": "New Pairs", "stretch": "Final Stretch",
            "migrated": "Migrated", "smart": "умные деньги", "kol": "KOL", "callout": "колл", "promo": "реклама DexScreener",
            "stream": "стример", "insider": "инсайд-чат", "tracker": "трекер кошельков", "manual": "вручную"}
SRC_ORDER = ("manual", "news", "smart", "kol", "callout", "stream", "insider", "tracker", "migrated", "stretch", "new", "trend",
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
    "cluster": "связанные кошельки (одна «семья») держат ≥ 20% — продадут разом",
    "insider_top": "инсайдеры разработчика в топ-20 держат ≥ 20%",
    "dev_hold": "у кошелька создателя ≥ 10%",
    "twins": "бандл: 4+ кошелька с одинаковым числом токенов",
    "serial": "серийный дев: уже запустил 10+ токенов",
    "top10x": "топ-10 холдеров (без пула) держат больше 50%",
    "learned": "признак из стоп-листа, выученного Пульсом (доказанно теряет)",
    "unrelated": "ИИ: новость не об этом токене",
    "ai_veto": "ИИ-судья уверенно против",
    "confirm": "не подтвердилось при повторной проверке",
    "lock": "недавно потерял на этом токене — сутки не трогаю",
    "bad_news": "плохая новость (скам, взлом, иск)",
    "price": "нет цены",
}

MINT_RE = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])")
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
            "tune": {}, "pause_until": 0.0, "pause_why": "", "sol": [], "dstreak": 0, "ai": new_stats(),
            "ai_shadow": {}, "recheck": {}, "locks": {}, "confirmed": [0, 0], "trial": ["", 0]}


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

HOLD_KEYS = ("cluster", "cluster_n", "insider_top", "twins", "twins_pct", "serial", "top10x")


def holder_view(f: dict) -> dict:
    """Признаки разбора холдеров (RugCheck, v64) из f в виде, который понимает bot/holders.py."""
    h = {k: f.get(k) for k in HOLD_KEYS}
    h["dev"] = f.get("dev_rc")
    return h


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
    hold = holder_view(f)
    for k, _ in hold_blocks(hold):  # 🕵️ v64: связанные кошельки, дев сам закупается, бандлы, серийный дев
        if k not in blocks:
            blocks.append(k)
    if (f.get("rugcheck") or 0) >= 60 or f.get("rug_danger"):
        blocks.append("rugcheck")
    if avoid:
        from .pulse import passes
        if not passes("learned", f, avoid):
            blocks.append("learned")
    verdict, conf = f.get("ai_verdict"), int(f.get("ai_conf") or 0)
    if verdict == "skip" and conf >= VETO_CONF:  # 🤖 ИИ-судья может запретить, но не разрешить сверх правил
        blocks.append("ai_veto")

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
    for pts, why in hold_minus(hold):  # только минусы: разбор холдеров не добавляет баллов
        add(pts, why)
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
    soc = f.get("socials")
    if soc == 0:
        add(-6, "нет ни сайта, ни соцсетей")
    elif soc is not None and soc >= 2:
        add(3, f"сайт и соцсети: {soc}")
    chg5 = f.get("chg5m")
    if chg5 is not None and 2 <= chg5 <= 25:
        add(5, f"импульс {chg5:+.0f}% за 5 мин")
    if (f.get("chg1h") or 0) > 80:
        add(-8, f"уже {f['chg1h']:+.0f}% за час")
    if f.get("ai_related") is True:
        add(10, "ИИ: новость именно об этом токене")
    if verdict == "skip" and conf < VETO_CONF:
        add(PENALTY, f"ИИ-судья скорее против ({conf}%)")
    elif verdict == "buy" and conf >= BUY_CONF and f.get("ai_helps", True):
        add(BONUS, f"ИИ-судья за ({conf}%)")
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


def confirm_why(first: dict, pair, sec: float) -> str | None:
    """Повторная проверка перед покупкой: за ~30 с ничего не испортилось? None — можно брать."""
    if pair is None or not pair.price_usd:
        return "пропала цена"
    if first.get("liq") and (pair.liquidity_usd or 0) < first["liq"] * CONFIRM_LIQ:
        return f"ликвидность {(pair.liquidity_usd or 0) / first['liq'] - 1:+.0%} за {sec:.0f} с — похоже, её вытаскивают"
    chg = pair.price_usd / first["price"] - 1 if first.get("price") else 0.0
    if chg < CONFIRM_DROP:
        return f"цена {chg:+.0%} за {sec:.0f} с"
    if chg > CONFIRM_PUMP:
        return f"цена уже {chg:+.0%} за {sec:.0f} с — опоздали"
    if pair.sells_h1 >= PRESSURE_SELLS and pair.sells_h1 > 2 * max(1, pair.buys_h1):
        return f"продавцы давят ({pair.sells_h1} продаж на {pair.buys_h1} покупок за час)"
    return None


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
        self.judge = MemeJudge(self)  # 🤖 быстрый бесплатный ИИ — второе мнение по каждому токену (bot/meme_ai.py)
        self._open_lock = asyncio.Lock()
        self._prefetch: dict = {}
        self.confirming: dict[str, dict] = {}  # ждут повторной проверки (в памяти: после перезапуска — заново)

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
            if st["open"] or st["after"] or self.judge.shadow_due(now):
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
            if self.confirming:
                events += await self._confirm(now)
            if st["on"] and st["recheck"]:
                self._recheck_due(now)
            if st["on"] and st["queue"]:
                # сначала самые информативные: новость, умные деньги, KOL… (у кого больше умных денег — раньше)
                st["queue"].sort(key=lambda c: (_prio(c["src"][0]) if c["src"] else 99,
                                                -max((c.get("f") or {}).get("smart") or 0,
                                                     (c.get("f") or {}).get("smart_buys") or 0)))
                batch, st["queue"] = st["queue"][:PER_STEP], st["queue"][PER_STEP:]
                # ⚡ v57: цены всех кандидатов — одним запросом, проверки — одновременно (покупки — по очереди)
                self._prefetch = {}
                if self.pause_reason(now) is None and self._limit_why(now) is None:  # в паузу — ни запроса в сеть
                    try:
                        self._prefetch = await self.b.copy._pairs([c["mint"] for c in batch])
                    except Exception:
                        self._prefetch = {}
                res = await asyncio.gather(*(self._consider(c, now) for c in batch), return_exceptions=True)
                self._prefetch = {}
                for c, e in zip(batch, res):
                    if isinstance(e, Exception):
                        log.error("Снайпер: проверка %s: %r", c.get("symbol"), e)
                        self.last_error = f"{type(e).__name__}: {e}"[:160]
                    elif e:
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
        losses = sorted(c["closed"] for c in st["closed"] if c.get("pct", 0) < 0 and now - c.get("closed", 0) < GUARD_SEC)
        if len(losses) >= GUARD_N and losses[-1] + GUARD_PAUSE > now:
            left = int((losses[-1] + GUARD_PAUSE - now) // 60) + 1
            return f"{len(losses)} убытка за 6 часов — пауза ещё {left} мин (рынок сейчас не мой)"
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

    def _market_hint(self, now: float) -> str:
        """🧠 Одна строка о рынке в целом для ИИ-судьи (пусто — данных нет)."""
        brain = getattr(self.b, "brain", None)
        try:
            return brain.short(now) if brain is not None else ""
        except Exception:
            return ""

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

    def trial_why(self, src: str, score: float | None, now: float) -> str | None:
        """Можно ли пробную реальную сделку для источника без экзамена. None — можно, иначе почему нет."""
        st = self.st
        n = st["srcs"].get(src, [0, 0.0, 0])[0]
        if self.passed(src):
            return "источник сдал экзамен — обычная сделка"
        if n >= GRAD_N:
            return "источник провалил экзамен на демо"
        if score is None or score < TRIAL_SCORE:
            return f"пробные — только при оценке {TRIAL_SCORE}+"
        t = st.setdefault("trial", ["", 0])
        if t[0] != _day(now):
            t[:] = [_day(now), 0]
        if t[1] >= TRIAL_DAY:
            return f"уже {TRIAL_DAY} пробные сделки сегодня"
        if sum(1 for p in st["open"].values() if p["live"] and p.get("trial")) >= TRIAL_OPEN:
            return "пробная сделка уже открыта"
        return None

    def _mark_trial(self, mint: str, now: float) -> None:
        pos = self.st["open"].get(mint)
        if pos and pos["live"]:
            pos["trial"] = True
            t = self.st.setdefault("trial", ["", 0])
            if t[0] != _day(now):
                t[:] = [_day(now), 0]
            t[1] += 1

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

        pair = self._prefetch.get(c["mint"])
        if pair is None:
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
        f["socials"] = getattr(pair, "socials", None)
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
            h = rug.get("holders") or {}
            for k in HOLD_KEYS:
                if h.get(k) is not None:
                    f[k] = h[k]
            if h.get("dev") is not None:
                f["dev_rc"] = h["dev"]  # отдельно от GMGN-шного dev: его пороги и баллы не трогаем
            if h.get("owners") and not hold_blocks(h):  # 🔥 холдеры чистого токена → проверка кошельков на плюс
                try:
                    self.b.copy.note_holders(h["owners"], c.get("symbol") or "", now)
                except Exception as e:  # слежка за кошельками — дополнение, снайпера не роняем
                    log.info("Снайпер: холдеры в копитрейдинг: %s", e)
        return f, pair

    async def _chain(self, mint: str) -> dict:
        try:
            info = await self.b.copy.rpc.call("getAccountInfo", [mint, {"encoding": "jsonParsed",
                                                                         "commitment": "confirmed"}])
        except Exception as e:
            log.info("Снайпер: блокчейн %s: %s", mint, e)
            return {"ok": False}
        return chain_flags(info)

    def _block_why(self, a: dict) -> str:
        k = a["blocks"][0]
        return BLOCK_TEXT.get(k, k) + (f" (+ ещё {len(a['blocks']) - 1})" if len(a["blocks"]) > 1 else "")

    def _score_why(self, a: dict) -> str:
        return (f"оценка {a['score']} < {self.st['min_score']}"
                + (f": {', '.join(a['minus'][:2])}" if a["minus"] else ""))

    async def _evaluate(self, c: dict, now: float) -> dict:
        """Все проверки без покупки: {"ok", "why", "key", "sym", "src", "f", "pair", "a", "rt", "usd", "live", "ai"}.
        Порядок — от дешёвого к дорогому: цифры → блокчейн → Jupiter → ИИ-судья (только если правила не против)."""
        st = self.st
        mint = c["mint"]
        src = c["src"][0] if c["src"] else "?"
        res = {"ok": False, "why": "", "key": "", "sym": c["symbol"], "src": src, "f": {}, "pair": None, "a": None,
               "rt": None, "usd": 0.0, "live": False, "ai": None}

        def fail(why: str, key: str, **kw) -> dict:
            res.update(why=why, key=key, **kw)
            return res

        st["checked"] += 1
        f, pair = await self._features(c, now)
        if pair is None:
            return fail(BLOCK_TEXT["price"], "price")
        sym = res["sym"] = pair.symbol[:16] or c["symbol"]
        res.update(f=f, pair=pair)
        news = c.get("news") or ""
        kind = classify(news) if news else ""
        if news:
            f["kind_pts"] = list(self.hist.kind_points(kind))
        avoid = list(self.b.pulse.st.get("avoid") or [])
        pre = assess(f, None, None, self.src_avg(), st["min_score"], avoid)
        if pre["blocks"]:
            return fail(self._block_why(pre), pre["blocks"][0], a=pre)
        chain = await self._chain(mint)
        pre = assess(f, chain, None, self.src_avg(), st["min_score"], avoid)
        if pre["blocks"]:
            return fail(self._block_why(pre), pre["blocks"][0], a=pre)
        ready = self.real_ready() is None
        live = ready and self.passed(src)
        trial = ready and not live and self.trial_why(src, pre["score"], now) is None
        usd = self._size(live or trial, pre["score"], pair.liquidity_usd)
        if trial:
            usd = round(min(usd, TRIAL_USD), 2)
        res.update(usd=usd, live=live or trial, trial=trial)
        sol = await self.b.copy.sol_usd()
        if not sol:
            return fail("нет цены SOL", "price", a=pre)
        rt = None
        try:
            rt = await self.b.meme.roundtrip(mint, int(usd / sol * 1_000_000_000))
        except Exception as e:
            text = str(e)
            if "honeypot" not in text and "нельзя продать" not in text:
                return fail(f"Jupiter: {text[:100]}", "jupiter", a=pre)
            f["honeypot"] = True
        res["rt"] = rt
        a0 = assess(f, chain, rt, self.src_avg(), st["min_score"], avoid)
        if a0["blocks"]:
            return fail(self._block_why(a0), a0["blocks"][0], a=a0)
        v = None
        if news or a0["score"] >= st["min_score"] - NEAR:  # заведомо слабый токен ИИ не показываем — бережём лимит
            hint = "\n".join(x for x in ((self.hist.ai_hint(kind) if news else ""), self._market_hint(now)) if x)
            v = await self.judge.judge(mint, sym, f, a0, rt, st["min_score"], news, hint, now)
        res["ai"] = v
        if news:
            f["ai_related"] = v.get("related") if v else None
            if f["ai_related"] is False:
                return fail(BLOCK_TEXT["unrelated"] + (f": {v['why']}" if v.get("why") else ""), "unrelated", a=a0)
            if f["ai_related"] is None and c.get("kind") == "name":
                return fail("в новости только название, а ИИ не ответил — не угадываю", "unrelated", a=a0)
        if v:
            f["ai_verdict"], f["ai_conf"], f["ai_helps"] = v["verdict"], v["conf"], self.judge.helps()
        a = assess(f, chain, rt, self.src_avg(), st["min_score"], avoid)
        res["a"] = a
        if "ai_veto" in a["blocks"] and len(a["blocks"]) == 1:
            self.judge.shadow(mint, sym, pair.price_usd, now)
            return fail(f"🤖 ИИ-судья ({v.get('by') or 'ИИ'}) против на {v['conf']}%: "
                        f"{v.get('why') or v.get('risk') or 'без объяснения'}", "ai_veto")
        if a["blocks"]:
            return fail(self._block_why(a), a["blocks"][0])
        if a["score"] < st["min_score"]:
            return fail(self._score_why(a), "score")
        if res.get("trial") and (a["score"] < TRIAL_SCORE or not v or v.get("verdict") != "buy"):
            # пробная — только если и итоговая оценка 85+, и ИИ-судья сказал «брать»; иначе — на демо
            res.update(live=False, trial=False, usd=self._size(False, a["score"], pair.liquidity_usd))
        res["ok"] = True
        return res

    def _limit_why(self, now: float) -> str | None:
        st = self.st
        d = self._roll_day(now)
        if len(st["open"]) >= MAX_OPEN or d[1] >= DAY_MAX:
            return f"лимит: {MAX_OPEN} позиций одновременно или {DAY_MAX} сделок в день"
        return None

    async def _consider(self, c: dict, now: float) -> dict | None:
        st = self.st
        mint, sym = c["mint"], c["symbol"]
        src = c["src"][0] if c["src"] else "?"
        st["seen"][mint] = now
        st["seen"] = {m: t for m, t in st["seen"].items() if now - t < SEEN_SEC}
        if mint in st["open"] or mint in self.confirming:
            return None
        if st["locks"].get(mint, 0) > now:
            self._skip(sym, BLOCK_TEXT["lock"], now, src, "lock")
            return None
        why = self._limit_why(now)
        if why:
            self._skip(sym, why, now, src, "limit")
            return None
        why_pause = self.pause_reason(now)
        if why_pause:
            self._skip(sym, why_pause, now, src, "pause")
            return None
        r = await self._evaluate(c, now)
        if not r["ok"]:
            self._skip(r["sym"], r["why"] + self._plan_recheck(c, r, now), now, src, r["key"])
            return None
        strong = r["a"]["score"] >= max(STRONG_SCORE, st["min_score"] + 10)
        if not strong and src != "news":  # не самый сильный сигнал — ещё раз посмотрим через ~30 с (новость ждать не будет)
            self.confirming[mint] = {"c": c, "r": r, "at": now, "price": r["pair"].price_usd,
                                     "liq": r["pair"].liquidity_usd or 0}
            return None
        return await self._commit(c, r, now)

    def _plan_recheck(self, c: dict, r: dict, now: float) -> str:
        """«Слишком молодой» или «опоздали» при хорошей оценке — проверить ещё раз позже (до 2 раз)."""
        st = self.st
        a = r.get("a")
        n = int(c.get("rechecks") or 0)
        if not a or not a["blocks"] or not set(a["blocks"]) <= set(RECHECK) or n >= RECHECK_TRIES \
                or a["score"] < st["min_score"] - NEAR:
            return ""
        if len(st["recheck"]) >= RECHECK_MAX:
            st["recheck"].pop(min(st["recheck"], key=lambda m: st["recheck"][m]["due"]))
        delay = max(RECHECK[k] for k in a["blocks"])
        st["recheck"][c["mint"]] = {"due": now + delay, "c": {**c, "rechecks": n + 1}}
        return f" — проверю ещё раз через {delay // 60} мин"

    def _recheck_due(self, now: float) -> None:
        st = self.st
        for mint, x in list(st["recheck"].items()):
            if x["due"] > now:
                continue
            st["recheck"].pop(mint)
            if mint in st["open"] or any(q["mint"] == mint for q in st["queue"]):
                continue
            st["seen"].pop(mint, None)
            st["queue"].insert(0, {**x["c"], "at": now})
        del st["queue"][QUEUE_MAX:]

    async def _confirm(self, now: float) -> list[dict]:
        """Повторная проверка: цена и ликвидность через ~30 с после первой — одним запросом на всех."""
        st = self.st
        due = {m: x for m, x in self.confirming.items() if now - x["at"] >= CONFIRM_MIN_SEC}
        if not due:
            return []
        try:
            pairs = await self.b.copy._pairs(list(due))
        except Exception as e:
            self.last_error = f"повторная проверка: {e}"[:160]
            # DexScreener не ответил (часто «слишком много запросов») — это не «пропала цена»: кандидат ждёт
            # следующего шага, пока не вышло время перепроверки (раньше такие токены выкидывались зря)
            due = {m: x for m, x in due.items() if now - x["at"] > CONFIRM_MAX_SEC}
            if not due:
                return []
            pairs = {}
        events = []
        for mint, x in due.items():
            self.confirming.pop(mint, None)
            r, c = x["r"], x["c"]
            sec = now - x["at"]
            why = ("не успел перепроверить" if sec > CONFIRM_MAX_SEC else
                   confirm_why(x, pairs.get(mint), sec) or self.pause_reason(now))
            if why:
                st["confirmed"][1] += 1
                self._skip(r["sym"], f"повторная проверка: {why}", now, r["src"], "confirm")
                continue
            st["confirmed"][0] += 1
            r["pair"] = pairs[mint]  # покупаем по свежей цене
            e = await self._commit(c, r, now)
            if e:
                events.append(e)
        return events

    async def _commit(self, c: dict, r: dict, now: float) -> dict | None:
        st = self.st
        mint = c["mint"]
        src = r["src"]
        async with self._open_lock:  # проверки шли одновременно — покупки строго по очереди, с перепроверкой лимитов
            why = self._limit_why(now) or ("уже куплен" if mint in st["open"] else None)
            if why:
                self._skip(r["sym"], why, now, src, "limit")
                return None
            live, usd = r["live"], r["usd"]
            if live and (self.real_ready() is not None
                         or (r.get("trial") and self.trial_why(src, r["a"]["score"], now) is not None)):
                live, usd = False, self._size(False, r["a"]["score"], r["pair"].liquidity_usd)
            e = await self._open(c, r["f"], r["pair"], r["a"], r["rt"] or 0.0, usd, live, now, src, r["ai"])
            if live and r.get("trial"):
                self._mark_trial(mint, now)
            return e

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
                    src: str, ai: dict | None = None) -> dict | None:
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
                            "realized": 0.0, "news": c.get("news", "")[:140], "sig": sig, "path": [],
                            "ai": (ai or {}).get("verdict"), "dev0": f.get("dev") if f.get("dev") is not None else f.get("dev_rc"),
                            "cl0": f.get("cluster"), "dev_at": now}
        self._changed()
        mode = "💵 <b>Купил по-настоящему</b>" if live else "🧪 <b>Демо-покупка</b>"
        why = ", ".join(a["plus"][:4]) or "проверки пройдены"
        head = f"🎯 {mode} {html.escape(sym)} на ${usd:.2f} · оценка <b>{a['score']}</b>/100"
        src_line = (f"📰 {html.escape(c['news'][:140])}" if c.get("news") else
                    f"Откуда: {html.escape(', '.join(SRC_TEXT.get(s, s) for s in c['src']))}"
                    + (f" ({html.escape(c['who'])})" if c.get("who") else ""))
        ai_line = (f"\n🤖 {html.escape(ai.get('by') or 'ИИ')}: {'брать' if ai['verdict'] == 'buy' else 'скорее нет'} "
                   f"{ai['conf']}% — {html.escape(ai.get('why') or '')}"
                   + (f" ⚠️ {html.escape(ai['risk'])}" if ai.get("risk") else "") if ai else "")
        text = (f"{head}\n{src_line}\n✅ {html.escape(why)}{ai_line}\nЛиквидность {_usd(pair.liquidity_usd)}, капитализация "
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
            extra = [m for m in list(st["after"]) + self.judge.shadow_due(now) if m not in st["open"]]
            pairs = await self.b.copy._pairs(list(st["open"]) + list(dict.fromkeys(extra)))
        except Exception as e:
            self.last_error = f"цены: {e}"[:160]
            return []
        self._follow_after(pairs, now)
        self.judge.shadow_check(pairs, now)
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
                if not why:
                    why = await self._dev_check(pos, now)
            if pos["live"] and mint not in self.b.meme.st["positions"]:
                why, half = why or "позицию закрыл кошелёк бота (стоп /meme или вручную)", False
            if why:
                e = await self._close(pos, price, why, half, now)
                if e:
                    events.append(e)
        return events

    async def _dev_check(self, pos: dict, now: float) -> str | None:
        """Разработчик продаёт свои токены — выходим, не дожидаясь падения (как авто-продажа у GMGN)."""
        dev0, cl0 = pos.get("dev0"), pos.get("cl0")
        watch_dev = dev0 is not None and dev0 >= DEV_MIN
        watch_cl = cl0 is not None and cl0 >= CLUSTER_WATCH  # 🕵️ v64: «семья» кошельков начала сбрасывать
        if not (watch_dev or watch_cl) or now - float(pos.get("dev_at") or 0) < DEV_EVERY:
            return None
        pos["dev_at"] = now
        dev = None
        if watch_dev:
            try:
                chk = await self.b.pulse.token_check(pos["mint"], now)
            except Exception:
                chk = None
            dev = (chk or {}).get("dev")
        h = {}
        if watch_cl or (watch_dev and dev is None):  # без GMGN — доля кошелька создателя из RugCheck
            rug = await self.b.dex.rug_safe(pos["mint"])
            h = (rug or {}).get("holders") or {}
            if dev is None:
                dev = h.get("dev")
        if watch_dev and dev is not None and dev <= dev0 * DEV_SELL:
            return f"разработчик продаёт: у него было {dev0:.0%}, стало {dev:.0%}"
        cl = h.get("cluster")
        if watch_cl and cl is not None and cl <= cl0 * DEV_SELL:
            return f"связанные кошельки сбрасывают: держали {cl0:.0%}, стало {cl:.0%}"
        return None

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
        if total < 0:
            st["locks"] = {m: t for m, t in st["locks"].items() if t > now}
            st["locks"][mint] = now + LOCK_SEC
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
        # 🎓 v63: учимся на КАЖДОЙ сделке — и демо, и настоящей (раньше настоящие в учёт не шли, а они честнее:
        # там реальное проскальзывание и задержки). Экзамен источника, точность ИИ-судьи, полосы оценок.
        s[0] += 1
        s[1] = round(s[1] + pct, 3)
        s[2] += pct > 0
        self.judge.book(pos.get("ai"), pct)
        bnd = st["bands"].setdefault(band(pos["score"]), [0, 0.0, 0])
        bnd[0] += 1
        bnd[1] = round(bnd[1] + pct, 3)
        bnd[2] += pct > 0
        if pos["live"]:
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

    # --- 🔍 проверка любого токена по просьбе (v57) -----------------------------------------------------------------

    async def resolve(self, query: str) -> tuple[str | None, str]:
        """Адрес, ссылка (DexScreener, GMGN, pump.fun, Axiom…) или тикер → адрес токена Solana. (адрес, почему нет)."""
        q = (query or "").strip()
        m = MINT_RE.search(q)
        if m:
            addr = m.group(0)
            try:
                if addr in await self.b.copy._pairs([addr]):
                    return addr, ""
                # в ссылках DexScreener — адрес пула, а не токена: ищем, чей это пул
                found = [p for p in await self.b.dex.search(addr) if getattr(p, "chain", "") == "solana"
                         and addr in (p.pair_address, p.address)]
            except Exception as e:
                return None, f"DexScreener не ответил: {str(e)[:80]}"
            if found:
                return found[0].address, ""
            return None, "на DexScreener нет такого токена Solana (или у него ещё нет пула)"
        q = q.lstrip("$").strip()
        if not re.fullmatch(r"[A-Za-z0-9]{2,15}", q):
            return None, "пришли адрес токена Solana, ссылку на него или тикер, например: /mc $WIF"
        try:
            pairs = await self.b.dex.search(q)
        except Exception as e:
            return None, f"DexScreener не ответил: {str(e)[:80]}"
        pair, why = pick_token(pairs, q)
        return (pair.address if pair is not None else None), why

    def _manual(self, mint: str, now: float) -> dict:
        return {"mint": mint, "symbol": _short(mint), "src": ["manual"], "f": {}, "at": now, "news": "", "who": ""}

    async def check(self, query: str, now: float | None = None) -> tuple[str, str | None, dict | None]:
        """Полная проверка без покупки → (текст карточки, адрес, разбор)."""
        now = time.time() if now is None else now
        mint, why = await self.resolve(query)
        if mint is None:
            return f"🔍 Не нашёл токен: {html.escape(why)}", None, None
        r = await self._evaluate(self._manual(mint, now), now)
        self._changed()
        return self.check_text(mint, r, now), mint, r

    def check_text(self, mint: str, r: dict, now: float) -> str:
        st = self.st
        a, pair, f = r["a"], r["pair"], r["f"]
        lines = [f"🔍 <b>Проверка {html.escape(r['sym'])}</b> <code>{mint}</code>"]
        if pair is None:
            lines.append(f"⛔ {html.escape(r['why'])}")
            return "\n".join(lines)
        if r["ok"]:
            verdict = f"✅ <b>Можно брать</b> — оценка <b>{a['score']}</b>/100 (порог {st['min_score']})"
        elif r["key"] == "score":
            verdict = (f"⚠️ <b>Запретов нет, но слабо</b> — оценка <b>{a['score']}</b>/100 при пороге "
                       f"{st['min_score']}: сам бы не купил")
        else:
            verdict = f"⛔ <b>Не брать</b>: {html.escape(r['why'])}"
        lines.append(verdict)
        age = f.get("age_h")
        lines.append(f"Цена ${pair.price_usd:.8g} · ликвидность {_usd(pair.liquidity_usd)} · капитализация "
                     f"{_usd(pair.market_cap or pair.fdv)}" + (f" · возраст {age:.1f} ч" if age is not None else "")
                     + (f" · вход+выход {-r['rt']:.1%}" if r["rt"] is not None else ""))
        ch = [f"{k} {v:+.0f}%" for k, v in (("5 мин", f.get("chg5m")), ("1 ч", f.get("chg1h"))) if v is not None]
        if ch or pair.buys_h1 or pair.sells_h1:
            lines.append(", ".join(ch) + (" · " if ch else "") + f"за час покупок {pair.buys_h1}, продаж {pair.sells_h1}")
        if a:
            if a["blocks"]:
                lines.append("⛔ " + html.escape("; ".join(BLOCK_TEXT.get(k, k) for k in a["blocks"][:4])))
            if a["plus"]:
                lines.append("✅ " + html.escape(", ".join(a["plus"][:5])))
            if a["minus"]:
                lines.append("➖ " + html.escape(", ".join(a["minus"][:4])))
        v = r["ai"]
        if v:
            lines.append(f"🤖 {html.escape(v.get('by') or 'ИИ')} за {v.get('sec', 0):.1f} с: "
                         f"<b>{'брать' if v['verdict'] == 'buy' else 'пропустить'} {v['conf']}%</b> — "
                         f"{html.escape(v.get('why') or '')}" + (f" ⚠️ {html.escape(v['risk'])}" if v.get("risk") else ""))
        elif a and not a["blocks"] and self.judge.ready:
            lines.append("🤖 ИИ-судья не ответил — решают правила")
        elif not self.judge.ready:
            lines.append("🤖 ИИ-судья не подключён (нужен любой ключ ИИ, лучше Groq) — решают правила")
        if r["ok"] or r["key"] == "score":
            mode = (f"💵 по-настоящему ${r['usd']:.2f}" if r["ok"] and r["live"] else
                    f"🧪 на демо ~${self._size(False, a['score'], pair.liquidity_usd):.2f}")
            lines.append(f"Кнопка ниже купит {mode} и дальше поведёт по правилам выхода снайпера.")
        lines.append("<i>Правила главнее ИИ: ИИ может только запретить или сдвинуть оценку. Не гарантия — большинство "
                     "мемкоинов падает.</i>")
        text = "\n".join(lines)
        return text if len(text) < 4000 else text[:3990] + "…"

    async def manual_buy(self, mint: str, now: float | None = None) -> str | dict:
        """Кнопка «Купить» после проверки: свежая проверка → покупка по тем же правилам. Жёсткий запрет — отказ.
        Оценка ниже порога — только демо. По-настоящему — если включён реал и «вручную» сдал экзамен на демо."""
        now = time.time() if now is None else now
        st = self.st
        if mint in st["open"]:
            return "Этот токен уже в позициях снайпера."
        why = self._limit_why(now)
        if why:
            return f"Не куплю: {why}."
        c = self._manual(mint, now)
        r = await self._evaluate(c, now)
        if not r["ok"] and r["key"] != "score":
            return f"⛔ Не куплю: {r['why']}"
        st["seen"][mint] = now
        async with self._open_lock:
            if mint in st["open"] or self._limit_why(now):
                return "Не куплю: лимит позиций или токен уже куплен."
            live = r["ok"] and r["live"] and self.real_ready() is None and not (
                r.get("trial") and self.trial_why(r["src"], r["a"]["score"], now) is not None)
            usd = r["usd"] if live else self._size(False, r["a"]["score"], r["pair"].liquidity_usd)
            e = await self._open(c, r["f"], r["pair"], r["a"], r["rt"] or 0.0, usd, live, now, "manual", r["ai"])
            if live and r.get("trial"):
                self._mark_trial(mint, now)
        if mint not in st["open"]:
            return "Не купил: " + (st["skips"][-1]["why"] if st["skips"] else "неизвестная ошибка")
        pos = st["open"][mint]
        return e or {"text": f"🎯 🧪 Демо-покупка {html.escape(pos['symbol'])} на ${pos['usd']:.2f}", "buttons": []}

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
        st["ai"], st["ai_shadow"] = new_stats(), {}
        st["recheck"], st["locks"], st["confirmed"] = {}, {}, [0, 0]
        self.confirming.clear()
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
        mode = ("💵 реальные сделки: сдавшие экзамен — по ${:g}, без экзамена — пробные до ${:g} при оценке {}+"
                .format(float(st["real_usd"]), min(TRIAL_USD, float(st["real_usd"])), TRIAL_SCORE)
                if st["real"] else "🧪 только демо")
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
        lines.append(html.escape(self.judge.line()))
        ok_n, bad_n = st["confirmed"]
        lines.append(f"🧰 Повторная проверка перед покупкой: подтвердилось {ok_n}, отсеяно {bad_n}; "
                     f"ждут перепроверки {len(st['recheck'])}; на паузе после убытка {sum(t > now for t in st['locks'].values())} токенов")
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
                     "копии тикера, поздний вход, выученный стоп-лист, ИИ-судья (может только запретить или сдвинуть "
                     "оценку на −8…+6). Проверить любой токен: /mc адрес или $ТИКЕР. Пауза: 3 минуса подряд, −15% за день, SOL −4% "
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
    rows.append([InlineKeyboardButton(text="🔍 Проверить токен", callback_data="sn:ask"),
                 InlineKeyboardButton(text="📚 Уроки истории", callback_data="sn:hist")])
    if st["open"]:
        rows.append([InlineKeyboardButton(text="💸 Продать всё", callback_data="sn:sellall")])
    rows.append([InlineKeyboardButton(text=("🔕 Без уведомлений о демо" if st["notify"] else "🔔 Уведомлять о демо"),
                                      callback_data="sn:notify")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


CHECK_HOW = ("🔍 <b>Проверка мемкоина</b>\nПришли <code>/mc адрес</code>, <code>/mc ссылка</code> (DexScreener, GMGN, "
             "pump.fun, Axiom) или <code>/mc $ТИКЕР</code>.\nБот за секунды прогонит те же проверки, что и снайпер: права "
             "mint/freeze, Token-2022, honeypot и цена выхода по Jupiter, холдеры, разработчик, бандлы, снайперы, RugCheck, "
             "ликвидность, «не опоздали ли», и спросит быстрый ИИ-судью. Под ответом — кнопка купить (на демо или, если "
             "включён реал и ручные сделки сдали экзамен, по-настоящему).")


def check_keyboard(b: ArbitrageBot, mint: str | None, r: dict | None) -> InlineKeyboardMarkup:
    rows = []
    if mint and r and (r["ok"] or r["key"] == "score") and r["pair"] is not None:
        sn = b.sniper
        label = (f"💵 Купить по-настоящему ${r['usd']:.2f}" if r["ok"] and r["live"] else
                 f"🧪 Купить на демо ${sn._size(False, r['a']['score'], r['pair'].liquidity_usd):.2f}")
        rows.append([InlineKeyboardButton(text=label, callback_data=f"sn:buy:{mint}")])
    if mint:
        rows.append([InlineKeyboardButton(text="📈 График", url=f"https://dexscreener.com/solana/{mint}")])
    rows.append([InlineKeyboardButton(text="🎯 Снайпер", callback_data="sn:show")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


REAL_CONFIRM = ("💵 <b>Реальные сделки снайпера</b>\nБот будет сам покупать мемкоины с кошелька бота (/meme) — "
                "из источников, сдавших экзамен на демо (≥ 8 сделок, в среднем ≥ +5%, в плюс ≥ 40%) — сделка ${usd:g}. "
                "Пока экзамен не сдан — только <b>пробные</b> сделки по $1 и только для самых сильных сигналов "
                "(оценка 85+ и ИИ-судья «брать»), не больше 3 в день и одной одновременно. Всего не больше 2 позиций, "
                "дневной лимит убытка $3. Две сделки подряд в минус или /stop — назад в демо.\n⚠️ Мемкоины могут упасть до нуля за минуты. Ставь только то, что готов потерять.")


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
        busy = st["open"] or st["queue"] or b.sniper.confirming
        # 📶 открытые позиции — раз в 30 с (не реже раза в минуту при экономии), без дела — раз в 2 мин;
        # новость или свежий кандидат будит сразу
        factor = b.traffic.factor()
        delay = (STEP_SEC if busy else 4 * STEP_SEC) * (min(factor, 2) if st["open"] or b.sniper.confirming else factor)
        try:
            await asyncio.wait_for(b.sniper.wake.wait(), delay)
        except asyncio.TimeoutError:
            pass
        b.sniper.wake.clear()


def register(b: ArbitrageBot) -> None:
    from .users_ui import is_main_owner

    dp = b.dp

    async def show_check(message: Message, query: str) -> None:
        if not query.strip():
            await b._answer(message, CHECK_HOW)
            return
        await message.answer("🔍 Проверяю: цифры, блокчейн, Jupiter, ИИ-судья… (до 20 с)")
        try:
            text, mint, r = await b.sniper.check(query)
        except Exception as e:
            log.exception("Снайпер: проверка по просьбе")
            await message.answer(f"⚠️ Проверка не удалась: {html.escape(str(e))[:200]}")
            return
        b.save_copy()
        await b._answer(message, text, check_keyboard(b, mint, r))

    @dp.message(Command("mc", "memecheck", "оценить", "мемчек"))
    async def cmd_meme_check(message: Message) -> None:
        if not b._allowed(message):
            return
        await show_check(message, " ".join((message.text or "").split()[1:]))

    @dp.message(Command("sniper", "снайпер", "snipe"))
    async def cmd_sniper(message: Message) -> None:
        if not b._allowed(message) or message.from_user is None:
            return
        uid = message.from_user.id
        sn = b.sniper
        args = (message.text or "").split()[1:]
        head = args[0].lower() if args else ""
        if head in ("check", "проверь", "проверить", "mc"):
            await show_check(message, " ".join(args[1:]))
            return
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
        if action == "ask":
            await cb.answer()
            await b._send(chat, CHECK_HOW)
            return
        if action == "buy" and len(parts) > 2:
            await cb.answer("Проверяю ещё раз и покупаю…")
            res = await sn.manual_buy(parts[2])
            b.save_copy()
            if isinstance(res, dict):
                from .copy_ui import send_events
                await send_events(b, [res])
            else:
                await b._send(chat, html.escape(res))
            return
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
