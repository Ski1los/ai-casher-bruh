"""🧠 Мозг рынка: общая картина рынка для всех стратегий и всех ИИ.

Раньше каждая стратегия смотрела только на свою монету (снайпер — на токен, скальпер — на свою пару). Но большая
часть убытков случается, когда падает весь рынок: при обвале биткоина мемкоины и альты летят вниз в 2–5 раз сильнее,
и никакой хороший токен не спасает. Здесь раз в 15 минут собирается картина (бесплатно, без ключей):

* BTC, ETH, SOL — часовые свечи: тренд (EMA20/EMA50), RSI, размах (ATR), изменение за 1 ч / 4 ч / 24 ч;
* деривативы Bybit: ставка финансирования (перекос в лонги), открытый интерес (ликвидации), доля лонгов у толпы;
* CoinGecko: доля биткоина и изменение всего рынка за сутки; индекс страха и жадности (из модуля новостей).

Итог — режим рынка (−100…+100) с причинами. Он уходит в данные для ИИ-помощника, консилиума и ИИ-судьи мемкоинов.
При обвале (BTC −2.5% за час, SOL −4% за час, каскад ликвидаций…) новые покупки встают на паузу на час — через
ту же паузу, что и при шторме в новостях: её уже слушают снайпер, мемкоины, скальпер, спред и торговля по новостям.
Мозг рынка может только ЗАПРЕТИТЬ покупку, разрешить сверх правил — нет. Открытые позиции ведутся как обычно.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from . import ta

if TYPE_CHECKING:  # pragma: no cover
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

COINS = ("BTC", "ETH", "SOL")
WEIGHT = {"BTC": 0.5, "ETH": 0.2, "SOL": 0.3}  # SOL весомее ETH: мемкоины бота — на Solana
TICK_SEC = 15 * 60
FIRST_SEC = 60
GLOBAL_EVERY = 3600
STALE_SEC = 75 * 60
PAUSE_SEC = 3600
NOTIFY_GAP = 3 * 3600
BARS = 80
BYBIT = "https://api.bybit.com/v5/market"
BINGX = "https://open-api.bingx.com/openApi/swap"
COINGECKO = "https://api.coingecko.com/api/v3/global"
TIMEOUT = aiohttp.ClientTimeout(total=15)
# обвал: (монета, поле, порог) — любое срабатывание ставит паузу новых покупок
CRASH = (("BTC", "chg_1h", -2.5), ("BTC", "chg_4h", -5.0), ("SOL", "chg_1h", -4.0), ("SOL", "chg_4h", -8.0),
         ("ETH", "chg_1h", -3.5))
LIQ_OI_4H, LIQ_PRICE_4H = -8.0, -3.0  # открытый интерес BTC −8% за 4 ч при цене −3%: выносят лонги


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _f(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def analyze(c: dict) -> dict:
    """Свечи и деривативы одной монеты → цифры для решения."""
    closes, highs, lows = c.get("closes") or [], c.get("highs") or [], c.get("lows") or []
    r = ta.rsi(closes)
    a = ta.atr_pct(highs, lows, closes)
    out = {"price": closes[-1] if closes else None, "trend": ta.trend(closes),
           "chg_1h": ta.change_pct(closes, 1), "chg_4h": ta.change_pct(closes, 4), "chg_24h": ta.change_pct(closes, 24),
           "rsi_1h": round(r, 1) if r is not None else None, "atr_1h_pct": round(a, 2) if a is not None else None,
           "funding_pct": c.get("funding_pct"), "oi_4h_pct": c.get("oi_4h_pct"), "long_ratio": c.get("long_ratio")}
    for k in ("chg_1h", "chg_4h", "chg_24h", "funding_pct", "oi_4h_pct"):
        if out[k] is not None:
            out[k] = round(out[k], 3 if k == "funding_pct" else 2)
    return out


def coin_score(m: dict) -> tuple[float, list[str]]:
    """Оценка одной монеты −100…+100 и причины (только заметные)."""
    s, why = 0.0, []
    t = m.get("trend")
    if t == "up":
        s += 20
    elif t == "down":
        s -= 20
        why.append("тренд вниз")
    c4, c24 = m.get("chg_4h"), m.get("chg_24h")
    if c4 is not None:
        s += clamp(c4 * 5, -25, 25)
        if c4 <= -2:
            why.append(f"{c4:+.1f}% за 4 ч")
    if c24 is not None:
        s += clamp(c24 * 2, -15, 15)
    r = m.get("rsi_1h")
    if r is not None and r >= 75:
        s -= 10
        why.append(f"перегрет (RSI {r:.0f})")
    elif r is not None and r <= 30:
        s -= 5
        why.append(f"падает без остановки (RSI {r:.0f})")
    fr = m.get("funding_pct")
    if fr is not None and fr >= 0.05:
        s -= 10
        why.append(f"толпа в лонгах (финансирование {fr:+.3f}%)")
    elif fr is not None and fr <= -0.03:
        s += 5
    oi, ch = m.get("oi_4h_pct"), c4
    if oi is not None and ch is not None:
        if oi >= 5 and ch <= -1:
            s -= 10
            why.append(f"шорты набирают (ОИ {oi:+.1f}%)")
        elif oi <= -5 and ch <= -1:
            s -= 10
            why.append(f"ликвидации лонгов (ОИ {oi:+.1f}%)")
    lr = m.get("long_ratio")
    if lr is not None and lr >= 0.65:
        s -= 5
        why.append(f"{lr:.0%} толпы в лонгах")
    return clamp(s, -100, 100), why


def regime(coins: dict[str, dict], glob: dict) -> dict:
    """Режим всего рынка по монетам и общим данным."""
    total, wsum, reasons = 0.0, 0.0, []
    for sym, m in coins.items():
        s, why = coin_score(m)
        w = WEIGHT.get(sym, 0.1)
        total += s * w
        wsum += w
        reasons += [f"{sym}: {x}" for x in why]
    score = total / wsum if wsum else 0.0
    fg = glob.get("fear_greed")
    if fg is not None and fg <= 20:
        score -= 10
        reasons.append(f"крайний страх ({fg})")
    elif fg is not None and fg >= 80:
        score -= 10
        reasons.append(f"эйфория ({fg}) — чаще всего перед откатом")
    mc = glob.get("mcap_24h_pct")
    if mc is not None:
        score += clamp(mc * 3, -15, 15)
        if mc <= -3:
            reasons.append(f"весь рынок {mc:+.1f}% за сутки")
    score = round(clamp(score, -100, 100))
    if score >= 30:
        label = "🟢 рынок растёт"
    elif score <= -30:
        label = "🟠 рынок слабый — осторожно"
    else:
        label = "⚪ спокойно"
    return {"score": score, "label": label, "reasons": reasons[:6]}


def crash_reason(coins: dict[str, dict]) -> str | None:
    for sym, key, limit in CRASH:
        v = (coins.get(sym) or {}).get(key)
        if v is not None and v <= limit:
            return f"{sym} {v:+.1f}% за {'час' if key == 'chg_1h' else '4 часа'}"
    btc = coins.get("BTC") or {}
    oi, ch = btc.get("oi_4h_pct"), btc.get("chg_4h")
    if oi is not None and ch is not None and oi <= LIQ_OI_4H and ch <= LIQ_PRICE_4H:
        return f"каскад ликвидаций: открытый интерес BTC {oi:+.1f}% за 4 ч, цена {ch:+.1f}%"
    return None


class Brain:
    def __init__(self, b: ArbitrageBot | None = None):
        self.b = b
        self.coins: dict[str, dict] = {}
        self.glob: dict = {}
        self.reg: dict | None = None
        self.at = 0.0
        self._glob_at = 0.0
        self.src: dict[str, str] = {}
        self.err = ""
        self.pause_until = 0.0
        self.pause_why = ""
        self._notified = 0.0
        self._session: aiohttp.ClientSession | None = None

    async def _get(self, url: str, params: dict | None = None) -> Any:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=TIMEOUT, headers={"User-Agent": "ai-casher-bot"})
        async with self._session.get(url, params=params) as r:
            if r.status != 200:
                raise RuntimeError(f"{url.split('/')[2]}: ошибка {r.status}")
            return await r.json(content_type=None)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    # --- данные --------------------------------------------------------------------------------------

    async def _bybit(self, sym: str) -> dict:
        pair = sym + "USDT"
        kl = await self._get(f"{BYBIT}/kline", {"category": "linear", "symbol": pair, "interval": "60", "limit": BARS})
        rows = sorted((kl.get("result") or {}).get("list") or [], key=lambda x: int(x[0]))
        if len(rows) < 30:
            raise RuntimeError("Bybit: мало свечей")
        c = {"closes": [float(x[4]) for x in rows], "highs": [float(x[2]) for x in rows],
             "lows": [float(x[3]) for x in rows]}
        extra = await asyncio.gather(
            self._get(f"{BYBIT}/tickers", {"category": "linear", "symbol": pair}),
            self._get(f"{BYBIT}/open-interest", {"category": "linear", "symbol": pair, "intervalTime": "1h", "limit": 5}),
            self._get(f"{BYBIT}/account-ratio", {"category": "linear", "symbol": pair, "period": "1h", "limit": 1}),
            return_exceptions=True)
        tk, oi, ar = extra
        if isinstance(tk, dict):
            row = ((tk.get("result") or {}).get("list") or [{}])[0]
            fr = _f(row.get("fundingRate"))
            c["funding_pct"] = fr * 100 if fr is not None else None
        if isinstance(oi, dict):
            lst = (oi.get("result") or {}).get("list") or []
            if len(lst) >= 5:
                new, old = _f(lst[0].get("openInterest")), _f(lst[4].get("openInterest"))
                if new and old:
                    c["oi_4h_pct"] = (new / old - 1) * 100
        if isinstance(ar, dict):
            row = ((ar.get("result") or {}).get("list") or [{}])[0]
            c["long_ratio"] = _f(row.get("buyRatio"))
        return c

    async def _bingx(self, sym: str) -> dict:
        pair = sym + "-USDT"
        kl = await self._get(f"{BINGX}/v3/quote/klines", {"symbol": pair, "interval": "1h", "limit": BARS})
        rows = sorted(kl.get("data") or [], key=lambda x: int(x.get("time") or 0))
        if len(rows) < 30:
            raise RuntimeError("BingX: мало свечей")
        c = {"closes": [float(x["close"]) for x in rows], "highs": [float(x["high"]) for x in rows],
             "lows": [float(x["low"]) for x in rows]}
        try:
            pi = await self._get(f"{BINGX}/v2/quote/premiumIndex", {"symbol": pair})
            fr = _f((pi.get("data") or {}).get("lastFundingRate"))
            c["funding_pct"] = fr * 100 if fr is not None else None
        except Exception:
            pass
        return c

    async def fetch_coin(self, sym: str) -> dict:
        try:
            c = await self._bybit(sym)
            self.src[sym] = "Bybit"
        except Exception as e:  # Bybit не пускает с некоторых IP (403) — берём BingX
            log.info("Мозг рынка: Bybit %s: %s → BingX", sym, e)
            c = await self._bingx(sym)
            self.src[sym] = "BingX"
        return analyze(c)

    async def fetch_global(self) -> dict:
        g: dict = {}
        try:
            d = (await self._get(COINGECKO)).get("data") or {}
            g["btc_dominance"] = round(float((d.get("market_cap_percentage") or {}).get("btc")), 1)
            g["mcap_24h_pct"] = round(float(d.get("market_cap_change_percentage_24h_usd")), 2)
        except Exception as e:
            log.info("Мозг рынка: CoinGecko: %s", e)
            g = {k: self.glob.get(k) for k in ("btc_dominance", "mcap_24h_pct") if self.glob.get(k) is not None}
        return g

    def _fear_greed(self, now: float) -> int | None:
        fng = getattr(getattr(self.b, "news", None), "fng", None) or {}
        if fng.get("value") is not None and now - float(fng.get("at") or 0) < 26 * 3600:
            return int(fng["value"])
        return None

    async def tick(self, now: float | None = None) -> list[str]:
        """Обновить картину. → сообщения владельцу (только при начале обвала)."""
        now = time.time() if now is None else now
        res = await asyncio.gather(*(self.fetch_coin(s) for s in COINS), return_exceptions=True)
        got = {s: r for s, r in zip(COINS, res) if isinstance(r, dict)}
        errs = [f"{s}: {r}" for s, r in zip(COINS, res) if not isinstance(r, dict)]
        self.err = "; ".join(errs)[:200]
        if not got:
            return []
        self.coins = got
        if now - self._glob_at >= GLOBAL_EVERY or not self.glob:
            self._glob_at = now
            self.glob = await self.fetch_global()
        self.glob["fear_greed"] = self._fear_greed(now)
        self.at = now
        self.reg = regime(self.coins, self.glob)
        why = crash_reason(self.coins)
        out: list[str] = []
        if why:
            fresh = self.pause_until <= now
            self.pause_until = now + PAUSE_SEC
            self.pause_why = f"🔴 обвал рынка: {why}"
            if fresh and now - self._notified >= NOTIFY_GAP:
                self._notified = now
                out.append(f"🔴 <b>Обвал рынка</b>: {html.escape(why)}.\n\n⏸ Новые покупки (снайпер, мемкоины, скальпер, "
                           "спред, новости) на паузе минимум 1 час — в такие часы мемкоины и альты падают в 2–5 раз "
                           "сильнее биткоина. Открытые позиции ведутся как обычно, стопы на месте. Подробно: /market")
        return out

    # --- для стратегий и ИИ --------------------------------------------------------------------------

    def fresh(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return bool(self.at) and now - self.at < STALE_SEC

    def pause(self, now: float | None = None) -> tuple[float, str] | None:
        """⏸ Новых покупок не открывать (обвал рынка)."""
        now = time.time() if now is None else now
        return (self.pause_until, self.pause_why) if self.pause_until > now else None

    def short(self, now: float | None = None) -> str:
        """Одна строка для ИИ-судьи мемкоинов."""
        now = time.time() if now is None else now
        if not self.fresh(now) or not self.reg:
            return ""
        parts = [f"Рынок: {self.reg['label']} ({self.reg['score']:+d})"]
        for s in ("BTC", "SOL"):
            m = self.coins.get(s) or {}
            if m.get("chg_4h") is not None:
                parts.append(f"{s} {m['chg_4h']:+.1f}%/4ч")
        if self.reg["reasons"]:
            parts.append("; ".join(self.reg["reasons"][:3]))
        p = self.pause(now)
        if p:
            parts.append(p[1])
        return ". ".join(parts)

    def context(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        if not self.at:
            return {"how": "/market: режим рынка по BTC/ETH/SOL, деривативам и страху/жадности", "ready": False}
        p = self.pause(now)
        return {"how": "/market: режим рынка −100…+100; при обвале новые покупки на паузе",
                "updated_min_ago": round((now - self.at) / 60), "regime": self.reg, "buy_pause": p[1] if p else None,
                "coins_1h": self.coins, "global": self.glob}

    def status_dict(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        p = self.pause(now)
        return {"at": self.at, "fresh": self.fresh(now), "regime": self.reg, "coins": self.coins, "glob": self.glob,
                "pause": {"until": p[0], "why": p[1]} if p else None, "src": dict(self.src), "err": self.err}

    def text(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not self.at:
            return ("🧠 <b>Мозг рынка</b>\nЕщё собираю данные (первый раз — через минуту после запуска)."
                    + (f"\nОшибка: {html.escape(self.err)}" if self.err else ""))
        reg = self.reg or {"label": "?", "score": 0, "reasons": []}
        lines = [f"🧠 <b>Мозг рынка</b> · обновлено {round((now - self.at) / 60)} мин назад",
                 f"Режим: <b>{reg['label']}</b> ({reg['score']:+d} из ±100)"]
        p = self.pause(now)
        if p:
            lines.append(f"⏸ {html.escape(p[1])} — новые покупки на паузе ещё {int((p[0] - now) // 60) + 1} мин")
        names = {"up": "↗️ вверх", "down": "↘️ вниз", "flat": "➡️ боковик", None: "?"}
        for s in COINS:
            m = self.coins.get(s)
            if not m:
                continue

            def pc(k, m=m):
                return f"{m[k]:+.1f}%" if m.get(k) is not None else "—"

            row = (f"\n<b>{s}</b> ${m['price']:,.2f} · {names.get(m.get('trend'))} · 1ч {pc('chg_1h')} · 4ч {pc('chg_4h')} · "
                   f"24ч {pc('chg_24h')}")
            det = []
            if m.get("rsi_1h") is not None:
                det.append(f"RSI {m['rsi_1h']:.0f}")
            if m.get("atr_1h_pct") is not None:
                det.append(f"размах {m['atr_1h_pct']:.1f}%/ч")
            if m.get("funding_pct") is not None:
                det.append(f"финанс. {m['funding_pct']:+.3f}%")
            if m.get("oi_4h_pct") is not None:
                det.append(f"ОИ 4ч {m['oi_4h_pct']:+.1f}%")
            if m.get("long_ratio") is not None:
                det.append(f"лонгов {m['long_ratio']:.0%}")
            lines.append(row + ("\n   " + " · ".join(det) if det else "") + f" <i>({self.src.get(s, '?')})</i>")
        g = self.glob
        gl = []
        if g.get("fear_greed") is not None:
            gl.append(f"страх/жадность {g['fear_greed']}")
        if g.get("btc_dominance") is not None:
            gl.append(f"доля BTC {g['btc_dominance']}%")
        if g.get("mcap_24h_pct") is not None:
            gl.append(f"весь рынок {g['mcap_24h_pct']:+.1f}% за сутки")
        if gl:
            lines.append("\n🌍 " + " · ".join(gl))
        if reg["reasons"]:
            lines.append("\nПочему так: " + html.escape("; ".join(reg["reasons"])))
        lines.append("\nЭти данные получают ИИ-помощник, консилиум и ИИ-судья мемкоинов. При обвале (BTC −2.5%/ч, "
                     "SOL −4%/ч, каскад ликвидаций) бот сам ставит новые покупки на паузу. Разрешить лишнее мозг рынка "
                     "не может — только запретить.")
        if self.err:
            lines.append(f"⚠️ Не всё получено: {html.escape(self.err)}")
        return "\n".join(lines)


async def brain_loop(b: ArbitrageBot) -> None:
    await asyncio.sleep(FIRST_SEC)
    while True:
        b._beats["brain"] = time.time()
        try:
            for text in await b.brain.tick():
                await b.notify(text)
        except Exception:
            log.exception("Ошибка мозга рынка")
        await b.traffic.sleep(TICK_SEC, cap=4)  # экономия трафика: не реже раза в час — это защита от обвала
