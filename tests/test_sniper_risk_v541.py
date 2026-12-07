"""v54.1: снайпер — минимум риска, максимум профита: размер по уверенности, паузы, безубыток, давление продавцов,
путь цены после продажи и подбор правил выхода по фактам (с защитой от подгонки)."""

from __future__ import annotations

import asyncio
import time

from bot import sniper_exits as sx
from tests.test_sniper_v54 import MINT, offer, pair, wire

bot_env = __import__("tests.test_telegram_flow", fromlist=["bot_env"]).bot_env


def run(coro):
    return asyncio.run(coro)


X = dict(sx.DEFAULT_EXIT)


# --- правила выхода ------------------------------------------------------------------------------------------------

def test_exit_rule_order_and_breakeven():
    assert sx.exit_rule(-0.26, 0.0, False, 60, X)[0] == "stop"
    assert sx.exit_rule(0.02, 0.3, False, 600, X)[0] == "be"  # был +30%, вернулся к входу — безубыток
    assert sx.exit_rule(0.1, 0.2, False, 600, X)[0] is None  # +20% ещё не включает безубыток
    assert sx.exit_rule(1.05, 1.05, False, 600, X) == ("half", True)
    assert sx.exit_rule(0.55, 1.0, True, 600, X)[0] == "trail"
    assert sx.exit_rule(-0.05, 0.05, False, 3700, X)[0] == "flat"
    assert "безубыток" in sx.rules_text(X) and "−25%" in sx.rules_text(X)


def test_path_points_and_simulation():
    path = []
    for sec, pct in ((10, 5), (200, -3), (320, 40), (900, 120), (1300, 60)):
        sx.add_point(path, sec, pct)
    assert path[0] == [5, -3, -3] and path[1] == [40, 40, 40] and len(path) == 5  # пропуск заполнен
    # стоп: падение сразу — −25% и проскальзывание, плюс вход/выход
    assert sx.simulate([[0, -40, -40]], -0.02, X) == -25 - 3 - 2
    # рост до +120%: половина на +100%, остаток по трейлингу (откат 20% от максимума)
    r = sx.simulate([[50, 0, 50], [120, 60, 70], [70, 40, 45]], 0.0, X)
    assert abs(r - (0.5 * 100 + 0.5 * ((2.2 * 0.8 - 1) * 100))) < 1e-9
    # безубыток: был +30%, вернулся
    assert sx.simulate([[30, 0, 30], [30, -5, -5]], 0.0, X) == 3.0


def _paths(kind, n):
    out = []
    for i in range(n):
        if kind == "spike":  # +60% за 10 минут, затем всё назад в −20%: выгоднее фиксировать раньше
            p = [[60, 0, 55], [55, 30, 35]] + [[10, -20, -20]] * 10
        else:
            p = [[3 + i % 3, -3, 1]] * 12
        out.append({"p": p, "rt": -0.01})
    return out


def test_tune_finds_better_rules_and_ignores_noise():
    res = sx.tune(_paths("spike", 16), X)
    assert res is not None
    new, old_avg, new_avg = res
    assert new_avg >= old_avg + sx.TUNE_GAIN and new["stop"] <= 0.3
    assert sx.tune(_paths("spike", 10), X) is None  # мало сделок — не трогаем
    assert sx.tune(_paths("flat", 20), X) is None  # шум — текущие правила не хуже


# --- размер и паузы ------------------------------------------------------------------------------------------------

def test_size_by_score_and_liquidity(bot_env):
    b, _ = bot_env
    sn = b.sniper
    assert sn._size(False, 90) > sn._size(False, 78) > sn._size(False, 66)
    sn.st["real_usd"] = 2.0
    assert sn._size(True, 90) == 2.8 and sn._size(True, 70) == 1.2
    assert sn._size(True, 90, liq=200) == 1.0  # 0.5% от $200 ликвидности → не больше $1
    sn.st["bands"]["85"] = [8, -40.0, 2]  # полоса 85+ на демо в минусе — размер вдвое меньше
    assert sn._size(True, 90) == 1.4


def test_pauses_block_before_network(bot_env):
    b, _ = bot_env
    sn = b.sniper
    now = time.time()
    assert sn.pause_reason(now) is None
    sn.st["sol"] = [[now - 3600, 100.0], [now, 95.0]]
    assert "SOL" in sn.pause_reason(now)
    sn.st["sol"] = []
    b.news.st["on"] = True
    b.news.st["storm_until"] = now + 600
    assert "шторм" in sn.pause_reason(now)
    b.news.st["storm_until"] = 0
    d = sn._roll_day(now)
    d[3], d[4] = -4.0, 20.0
    assert "до завтра" in sn.pause_reason(now)
    d[3] = 0.0
    calls = []

    async def no_net(mints):
        calls.append(mints)
        return {}

    b.copy._pairs = no_net
    sn.st["pause_until"], sn.st["pause_why"] = now + 3600, "3 сделки подряд в минус"
    offer(b)
    run(sn.step())
    assert not calls and "пауза" in sn.st["skips"][-1]["why"]  # в паузу — ни одного запроса в сеть


def test_three_demo_losses_pause(bot_env):
    b, _ = bot_env
    sn = b.sniper
    state = wire(b)
    now = time.time()
    mints = [MINT, "Mint2" + "2" * 38, "Mint3" + "3" * 38]
    sn._roll_day(now)[4] = 1000.0  # дневная просадка здесь не мешает: проверяем именно серию минусов
    for m in mints:
        state["pair"] = pair(mint=m)
        offer(b, mint=m)
        run(sn.step(now))
        state["pair"] = pair(mint=m, price=0.7)
        events = run(sn.step(now))
    assert sn.st["pause_until"] > now and any("2 часа" in e["text"] for e in events)
    assert len(sn.st["after"]) == 3  # за проданными продолжаем следить (для подбора правил)


def test_pressure_and_liquidity_exit(bot_env):
    b, _ = bot_env
    sn = b.sniper
    now = time.time()
    pos = {"entry": 1.0, "max": 1.0, "liq0": 100_000, "half": False, "at": now - 900}
    p = pair(price=0.9, buys=10, sells=60)
    assert "продавцы давят" in sn.exit_why(pos, 0.9, 100_000, now, p)[0]
    assert sn.exit_why(pos, 1.05, 100_000, now, p)[0] is None  # в плюсе — не паникуем
    assert "30%" in sn.exit_why(pos, 0.95, 65_000, now)[0]


def test_after_paths_and_tune_in_step(bot_env):
    b, _ = bot_env
    sn = b.sniper
    state = wire(b)
    now = time.time()
    sn.st["after"][MINT] = {"at": now - 7 * 3600, "entry": 1.0, "rt": -0.01, "p": [[5, 0, 2], [8, 1, 3], [9, 2, 4]]}
    state["pair"] = pair(price=1.1)
    run(sn.step(now))
    assert MINT not in sn.st["after"] and len(sn.st["paths"]) == 1 and sn.st["tune"]["new"] == 1
    sn.st["paths"] = _paths("spike", 16)
    sn.st["tune"] = {"new": 1, "at": 0}
    events = run(sn.step(now))
    assert sn.st["exit"] != X and "подобрал правила" in "".join(e["text"] for e in events)
    assert "новые правила" in sn.st["tune"]["note"]
    events = run(sn.step(now + 60))  # чаще раза в 6 ч не пересчитывает
    assert not any("подобрал" in e["text"] for e in events)
    assert "Правила выхода" in sn.text()
