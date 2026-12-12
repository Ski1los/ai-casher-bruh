"""v64: 🎰 автопилот держит до 3 сделок разными монетами на бирже (раньше — одна, остальные деньги лежали)."""

import asyncio

from bot.config import Settings
from bot.scalper import SLOTS_MAX, Scalper
from bot.trading import Trader
from tests.fake_exchange import FakeTradingExchange, mk_market
from tests.test_scalper import dip_candles
from tests.test_trading import KEYS, FakeScanner


def run(coro):
    return asyncio.run(coro)


def make(balance=30.0, coins=("SOL", "ETH")):
    markets = {f"{c}/USDT": mk_market(c, "USDT", min_cost=5.0) for c in coins}
    tickers = {f"{c}/USDT": {"bid": 98.40, "ask": 98.42, "quoteVolume": 1e8} for c in coins}
    ex = FakeTradingExchange("ExA", markets, tickers, {"USDT": balance})
    ex.ohlcv = {f"{c}/USDT": dip_candles() for c in coins}
    trader = Trader(FakeScanner({"a": ex}), Settings(exchanges=[], max_trade_usd=10), env=KEYS)
    trader.state.live = True
    sc = Scalper(trader)
    sc.turn_on()
    return sc, trader, ex


def test_second_coin_gets_its_own_slot_and_closes_cleanly():
    sc, trader, ex = make()
    ev1 = run(sc.step())
    assert ev1 and "купил" in ev1[0] and list(sc.positions) == ["a"]
    first = sc.positions["a"]["symbol"]
    ev2 = run(sc.step())
    assert ev2 and "купил" in ev2[0] and set(sc.positions) == {"a", "a#2"}
    second = sc.positions["a#2"]
    assert second["symbol"] != first and second["slot"] == "a#2" and second["exchange"] == "a"
    assert abs(sc.positions["a"]["cost"] - 10) < 0.01 and abs(second["cost"] - 10) < 0.01  # по лимиту, не всё сразу
    run(sc.step())
    assert len(sc.positions) == 2  # монет только две — третьей сделки нет (одна монета — один слот)
    assert sc.status_text().count("позиция:") == 2 and "ещё сделка" in sc.reasons["a"]
    # продажа второй исполнилась — закрывается именно второй слот
    o = ex.orders[second["order_id"]]
    o.update(status="closed", filled=o["amount"], cost=o["amount"] * o["price"],
             fee={"currency": "USDT", "cost": o["amount"] * o["price"] * 0.001})
    events = run(sc.step())
    assert any("продал" in e for e in events) and "a#2" not in sc.positions and "a" in sc.positions


def test_no_extra_slot_when_market_is_against_us_or_after_loss():
    sc, trader, ex = make()
    run(sc.step())
    assert sc.more_slots_why("a") is None
    sc.positions["a"]["chg"] = -3.5
    assert "рынок против нас" in sc.more_slots_why("a")
    sc.positions["a"]["chg"] = 0.2
    sc.st["streak"]["a"] = 1
    assert "после убыточной" in sc.more_slots_why("a")
    sc.st["streak"]["a"] = 0
    sc.positions["a"]["reconcile_required"] = True
    assert "сверки" in sc.more_slots_why("a")
    sc.positions["a"].pop("reconcile_required")
    for i in range(2, SLOTS_MAX + 1):
        sc.positions[f"a#{i}"] = {**sc.positions["a"], "slot": f"a#{i}"}
    assert "все" in sc.more_slots_why("a")


def test_not_enough_money_for_extra_slot_is_quiet():
    sc, trader, ex = make(balance=12.0)
    run(sc.step())
    assert len(sc.positions) == 1
    run(sc.step())
    assert len(sc.positions) == 1 and "не хватает" in sc.reasons["a"]


def test_sell_now_sells_every_slot():
    sc, trader, ex = make()
    run(sc.step())
    run(sc.step())
    assert len(sc.positions) == 2
    text = run(sc.sell_now())
    assert text.count("продал") == 2 and not sc.positions
