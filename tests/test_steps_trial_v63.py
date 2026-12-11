"""v63: 🪜 ступени щита (размер сделки растёт только после доказанного плюса), лимит $35 по умолчанию,
🧪💵 пробные реальные сделки снайпера по $1 до экзамена (только сильные сигналы и «брать» от ИИ-судьи)."""

from __future__ import annotations

import asyncio
import time

import pytest

from bot import capital as capm
from bot import sniper as snm
from bot.config import Settings
from tests.test_sniper_v54 import COPY, MINT, FakeMeme, offer, pair, wire

bot_env = __import__("tests.test_telegram_flow", fromlist=["bot_env"]).bot_env

T0 = 1_700_000_000.0


def run(coro):
    return asyncio.run(coro)


def scalp_sells(b, pcts: list[float], cost: float = 10.0) -> None:
    for i, pct in enumerate(pcts):
        pnl = cost * pct / 100
        b.trader.state.log.append({"at": T0 + i, "source": "scalp", "kind": "sell", "live": True,
                                   "got": cost + pnl, "pnl_usd": pnl})


def test_default_trade_limit_is_35():
    assert Settings(exchanges=[]).max_trade_usd == 35.0


def test_steps_grow_only_with_proven_real_profit_and_drop_on_losses(bot_env):
    b, _ = bot_env
    b.trader.state.live = True
    cap = b.capital
    b.settings.max_trade_usd = 35
    cap.update(100.0, T0)
    assert cap.step() == 0 and b.trader.trade_cap() == 20.0       # старт: 1/5 капитала
    scalp_sells(b, [0.8] * 6 + [-1.0, 0.9])                      # 8 сделок, 7 в плюс
    msgs = cap.update(101.0, T0 + 60)
    assert cap.step() == 1 and b.trader.trade_cap() == pytest.approx(33.67)
    assert any("Новая ступень" in m[0] for m in msgs) and cap.st["step"] == 1
    assert "Ступень 2" in cap.text() and "Следующая" in cap.text()
    scalp_sells(b, [0.7] * 12)                                    # 20 сделок, средняя ≥ +0.3%, капитал +4%
    cap.update(104.0, T0 + 120)
    assert cap.step() == 2 and b.trader.trade_cap() == 35.0        # 1/2 = $52, но не больше /set max_trade
    scalp_sells(b, [-1.0, -1.2, -0.8])                            # 3 убытка подряд — ступенью ниже
    msgs = cap.update(103.0, T0 + 180)
    assert cap.step() <= 1 and any("Ступенью ниже" in m[0] for m in msgs)
    cap.st["eq"] = 91.0                                           # больше половины запаса потрачено → старт
    assert cap.level() == "careful" and cap.step() == 0


def test_steps_ignore_demo_trades(bot_env):
    b, _ = bot_env
    b.trader.state.live = True
    b.capital.update(100.0, T0)
    for i in range(30):
        b.trader.state.log.append({"at": T0 + i, "source": "scalp", "kind": "sell", "live": False,
                                   "got": 10.1, "pnl_usd": 0.1})
    assert b.capital.step() == 0  # тест без денег ступень не поднимает


def test_sniper_trial_real_trade_is_tiny_and_needs_ai_buy(bot_env, monkeypatch):
    b, _ = bot_env
    state = wire(b)
    sn = b.sniper
    fake = FakeMeme(b.meme)
    monkeypatch.setattr(type(b.meme), "configured", property(lambda self: True))
    monkeypatch.setattr(b.meme, "buy", fake.buy)
    monkeypatch.setattr(b.meme, "sell", fake.sell)
    monkeypatch.setattr(snm, "TRIAL_SCORE", 0)  # проверяем логику пробных, а не формулу оценки
    verdict = {"v": "buy"}

    async def judge(mint, sym, f, a, rt, min_score, news="", hint="", now=None):
        return {"verdict": verdict["v"], "conf": 70, "why": "тест", "risk": "", "by": "Groq", "sec": 0.1,
                "related": None}

    monkeypatch.setattr(sn.judge, "judge", judge)
    sn.st["real"] = True
    sn.st["real_usd"] = 3.0
    offer(b)
    run(sn.step())
    run(sn.step())  # повторная проверка (не самый сильный сигнал)
    now = time.time()
    for _ in range(3):
        if MINT in sn.st["open"]:
            break
        sn.confirming = {m: {**x, "at": x["at"] - 30} for m, x in sn.confirming.items()}
        run(sn.step())
    assert fake.bought and fake.bought[0][0] == MINT and fake.bought[0][1] <= snm.TRIAL_USD
    pos = sn.st["open"][MINT]
    assert pos["live"] and pos.get("trial") and sn.st["trial"][1] == 1
    assert sn.trial_why("smart", 99, now) == "пробная сделка уже открыта"
    # второй сильный токен, пока пробная открыта — только демо
    state["pair"] = pair(mint=COPY)
    offer(b, mint=COPY)
    for _ in range(4):
        if COPY in sn.st["open"]:
            break
        sn.confirming = {m: {**x, "at": x["at"] - 30} for m, x in sn.confirming.items()}
        run(sn.step())
    assert COPY in sn.st["open"] and not sn.st["open"][COPY]["live"] and len(fake.bought) == 1
    # источник провалил экзамен — пробных больше нет; лимит в день
    sn.st["srcs"]["smart"] = [10, -50.0, 1]
    assert "провалил" in sn.trial_why("smart", 99, now)
    sn.st["srcs"]["smart"] = [2, 1.0, 1]
    sn.st["open"].clear()
    sn.st["trial"] = [snm._day(now), snm.TRIAL_DAY]
    assert "сегодня" in sn.trial_why("smart", 99, now)
    assert "пробные" in sn.text() and "$1" in snm.REAL_CONFIRM


def test_sniper_trial_off_when_ai_says_skip(bot_env, monkeypatch):
    b, _ = bot_env
    wire(b)
    sn = b.sniper
    fake = FakeMeme(b.meme)
    monkeypatch.setattr(type(b.meme), "configured", property(lambda self: True))
    monkeypatch.setattr(b.meme, "buy", fake.buy)
    monkeypatch.setattr(snm, "TRIAL_SCORE", 0)

    async def judge(mint, sym, f, a, rt, min_score, news="", hint="", now=None):
        return {"verdict": "skip", "conf": 55, "why": "сомнительно", "risk": "", "by": "Groq", "sec": 0.1,
                "related": None}

    monkeypatch.setattr(sn.judge, "judge", judge)
    sn.st["real"] = True
    offer(b)
    for _ in range(4):
        if MINT in sn.st["open"]:
            break
        sn.confirming = {m: {**x, "at": x["at"] - 30} for m, x in sn.confirming.items()}
        run(sn.step())
    assert not fake.bought  # ИИ не сказал «брать» — пробной нет (максимум демо)
    assert MINT not in sn.st["open"] or not sn.st["open"][MINT]["live"]


def test_capital_constants_sane():
    shares = [s[1] for s in capm.STEPS]
    assert shares == sorted(shares) and shares[0] == capm.TRADE_SHARE and shares[-1] <= 0.5
