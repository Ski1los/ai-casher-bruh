"""v58: 🧰 идеи готовых ботов — повторная проверка (warp-id), перепроверка позже, соцсети (Trojan/warp-id),
выход при продаже разработчиком (GMGN), StoplossGuard и CooldownPeriod (freqtrade)."""

from __future__ import annotations

import asyncio
import time

from bot import sniper as snm
from bot.dex import Pair
from tests.test_sniper_v54 import GOOD_SEC, MINT, offer, pair, wire

bot_env = __import__("tests.test_telegram_flow", fromlist=["bot_env"]).bot_env


def run(coro):
    return asyncio.run(coro)


def weak_ok(b):
    """Хороший, но не «сильный» токен: проходит порог, но идёт через повторную проверку."""
    b.sniper.st["min_score"] = 65
    real = snm.assess

    def capped(*a, **kw):
        r = real(*a, **kw)
        if not r["blocks"]:
            r["score"] = min(r["score"], 75)
            r["ok"] = r["score"] >= (a[4] if len(a) > 4 else kw.get("min_score", 65))
        return r
    return capped


def test_socials_parsed_and_scored():
    d = {"chainId": "solana", "pairAddress": "x", "baseToken": {"address": MINT, "symbol": "W"},
         "info": {"websites": [{"url": "https://w.io"}], "socials": [{"type": "twitter", "url": "https://x.com/w"}]}}
    assert Pair.from_json(d).socials == 2
    assert Pair.from_json({**d, "info": {"imageUrl": "i"}}).socials == 0
    assert Pair.from_json({k: v for k, v in d.items() if k != "info"}).socials is None
    base = {"liq": 80_000, "smart": 1, "bs": 1.3, "age_h": 3, **GOOD_SEC}
    s0 = snm.assess({**base, "socials": 0})["raw"]
    s2 = snm.assess({**base, "socials": 2})["raw"]
    sn = snm.assess(base)["raw"]
    assert s0 < sn < s2


def test_confirm_why_rules():
    first = {"price": 1.0, "liq": 80_000}
    assert snm.confirm_why(first, pair(price=1.02), 30) is None
    assert "ликвидность" in snm.confirm_why(first, pair(liq=50_000), 30)
    assert "цена" in snm.confirm_why(first, pair(price=0.85), 30)
    assert "опоздали" in snm.confirm_why(first, pair(price=1.6), 30)
    assert "продавцы" in snm.confirm_why(first, pair(buys=10, sells=60), 30)
    assert snm.confirm_why(first, None, 30) == "пропала цена"


def test_not_strong_waits_then_buys_on_fresh_price(bot_env, monkeypatch):
    b, _ = bot_env
    state = wire(b)
    sn = b.sniper
    monkeypatch.setattr(snm, "assess", weak_ok(b))
    offer(b)
    now = time.time()
    run(sn.step(now))
    assert MINT not in sn.st["open"] and MINT in sn.confirming
    run(sn.step(now + 5))  # рано — ещё ждём
    assert MINT in sn.confirming
    state["pair"] = pair(price=1.05)
    run(sn.step(now + 31))
    assert MINT in sn.st["open"] and sn.st["open"][MINT]["entry"] == 1.05 and sn.st["confirmed"] == [1, 0]
    assert "Повторная проверка" in sn.text(now + 31)


def test_liquidity_pulled_during_confirm_is_skipped(bot_env, monkeypatch):
    b, _ = bot_env
    state = wire(b)
    sn = b.sniper
    monkeypatch.setattr(snm, "assess", weak_ok(b))
    offer(b)
    now = time.time()
    run(sn.step(now))
    state["pair"] = pair(liq=40_000)  # ликвидность вытаскивают
    run(sn.step(now + 30))
    assert not sn.st["open"] and not sn.confirming and sn.st["confirmed"] == [0, 1]
    assert "повторная проверка" in sn.st["skips"][-1]["why"] and sn.st["why"]["confirm"] == 1


def test_strong_token_buys_immediately(bot_env):
    b, _ = bot_env
    wire(b)
    offer(b)
    run(b.sniper.step())
    assert MINT in b.sniper.st["open"] and not b.sniper.confirming


def test_young_token_rechecked_later(bot_env):
    b, _ = bot_env
    state = wire(b, p=pair(age_h=0.05))
    sn = b.sniper
    offer(b, src=("smart",), f={"smart": 0, "kol": 0})
    now = time.time()
    run(sn.step(now))
    assert not sn.st["open"] and MINT in sn.st["recheck"] and "проверю ещё раз" in sn.st["skips"][-1]["why"]
    state["pair"] = pair(age_h=0.5)
    run(sn.step(now + 60))  # рано
    assert MINT in sn.st["recheck"]
    run(sn.step(now + 16 * 60))  # время пришло — вернулся в очередь и прошёл
    assert MINT not in sn.st["recheck"]
    assert MINT in sn.st["open"] or MINT in sn.confirming


def test_recheck_gives_up_after_two_tries(bot_env):
    b, _ = bot_env
    sn = b.sniper
    c = {"mint": MINT, "symbol": "W", "src": ["smart"], "f": {}, "rechecks": snm.RECHECK_TRIES}
    r = {"key": "young", "a": {"score": 90, "blocks": ["young"]}}
    assert sn._plan_recheck(c, r, time.time()) == "" and not sn.st["recheck"]
    r2 = {"key": "mint", "a": {"score": 90, "blocks": ["mint", "young"]}}  # опасный — никогда не перепроверяем
    assert sn._plan_recheck({**c, "rechecks": 0}, r2, time.time()) == ""


def test_dev_selling_triggers_exit(bot_env):
    b, _ = bot_env
    wire(b, sec={**GOOD_SEC, "dev": 0.08})
    sn = b.sniper
    offer(b)
    now = time.time()
    run(sn.step(now))
    pos = sn.st["open"][MINT]
    assert pos["dev0"] == 0.08

    async def sold(mint, now=None):
        return {**GOOD_SEC, "dev": 0.01}
    b.pulse.token_check = sold
    run(sn.step(now + 60))  # чаще раза в 10 минут не спрашиваем
    assert MINT in sn.st["open"]
    events = run(sn.step(now + snm.DEV_EVERY + 5))
    assert MINT not in sn.st["open"] and any("разработчик продаёт" in e["text"] for e in events)


def test_loss_locks_token_for_a_day(bot_env):
    b, _ = bot_env
    state = wire(b)
    sn = b.sniper
    offer(b)
    now = time.time()
    run(sn.step(now))
    state["pair"] = pair(price=0.7)
    run(sn.step(now + 60))
    assert MINT not in sn.st["open"] and sn.st["locks"][MINT] > now + 23 * 3600
    state["pair"] = pair()
    sn.st["seen"].clear()
    offer(b)
    run(sn.step(now + 3600))
    assert MINT not in sn.st["open"] and "сутки" in sn.st["skips"][-1]["why"]


def test_stoploss_guard_pause(bot_env):
    b, _ = bot_env
    sn = b.sniper
    now = time.time()
    sn.st["closed"] = [{"symbol": "X", "mint": f"m{i}", "pct": -10.0 if i % 2 == 0 else 5.0, "usd": -0.3,
                        "why": "стоп", "src": "smart", "live": False, "score": 70, "at": now - 4000,
                        "closed": now - 3 * 3600 + i * 600} for i in range(8)]
    why = sn.pause_reason(now - 3 * 3600 + 7 * 600)
    assert why and "убытка за 6 часов" in why
    assert sn.pause_reason(now + 2 * 3600) is None or "убытка за 6" not in (sn.pause_reason(now + 2 * 3600) or "")
