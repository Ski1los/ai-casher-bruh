"""📐 Технические индикаторы на чистом Python — без numpy/pandas (экономим память на Render и диск на Wispbyte).

Все функции принимают списки чисел от старых к новым и возвращают None, если данных мало.
"""

from __future__ import annotations


def ema(values: list[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    k = 2 / (period + 1)
    e = sum(values[:period]) / period
    for v in values[period:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes: list[float], period: int = 14) -> float | None:
    """RSI Уайлдера: >70 — перегрет, <30 — перепродан."""
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for a, b in zip(closes[:period], closes[1:period + 1]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / period, losses / period
    for a, b in zip(closes[period:], closes[period + 1:]):
        d = b - a
        ag = (ag * (period - 1) + max(d, 0)) / period
        al = (al * (period - 1) + max(-d, 0)) / period
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return 100 - 100 / (1 + ag / al)


def atr_pct(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float | None:
    """Средний размах свечи в % от цены — «насколько сейчас качает»."""
    n = min(len(highs), len(lows), len(closes))
    if n < period + 1 or not closes[-1]:
        return None
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])) for i in range(1, n)]
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a / closes[-1] * 100


def change_pct(closes: list[float], bars: int) -> float | None:
    if len(closes) <= bars or not closes[-1 - bars]:
        return None
    return (closes[-1] / closes[-1 - bars] - 1) * 100


def trend(closes: list[float]) -> str | None:
    """up / down / flat по EMA20 и EMA50 и положению цены."""
    e20, e50 = ema(closes, 20), ema(closes, 50)
    if e20 is None or e50 is None:
        return None
    p = closes[-1]
    if p > e20 > e50 * 1.002:
        return "up"
    if p < e20 < e50 * 0.998:
        return "down"
    return "flat"
