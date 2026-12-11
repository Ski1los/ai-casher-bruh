"""v51: 💰 копилка Bybit Earn (свободные USDT под проценты, забираются перед покупкой) + Профит-центр видит спред и
сделки по новостям, Страж ставит их на паузу при доказанном минусе."""

from __future__ import annotations

import asyncio
import time

import ccxt.async_support as ccxt

from bot import savings as svm
from bot.profit import GUARD_PAUSE_SEC, ROUTES
from tests.fake_exchange import FakeTradingExchange, mk_market
from tests.test_ai_flow import buttons, press
from tests.test_telegram_flow import send

bot_env = __import__("tests.test_telegram_flow", fromlist=["bot_env"]).bot_env


def run(coro):
    return asyncio.run(coro)


class EarnExchange(FakeTradingExchange):
    """Фейковый Bybit с «Гибкими сбережениями»: Stake снимает USDT со счёта, Redeem возвращает."""

    def __init__(self, *a, apr="5.5%", min_stake="1", **kw):
        super().__init__(*a, **kw)
        self.earn = 0.0
        self.earn_orders: list[dict] = []
        self.apr, self.min_stake = apr, min_stake
        self.perm_error = False
        self.redeem_lag = 0  # сколько проверок баланса деньги «едут» после Redeem
        self._pending = 0.0

    async def publicGetV5EarnProduct(self, params=None):
        return {"retCode": 0, "result": {"list": [
            {"category": "FlexibleSaving", "coin": "USDT", "productId": "428", "status": "Available",
             "estimateApr": self.apr, "minStakeAmount": self.min_stake, "maxStakeAmount": "100000", "precision": "2"},
            {"category": "FlexibleSaving", "coin": "USDT", "productId": "999", "status": "SoldOut",
             "estimateApr": "50%", "minStakeAmount": "1", "maxStakeAmount": "100", "precision": "2"},
        ]}}

    async def privateGetV5EarnPosition(self, params=None):
        self._auth()
        if self.perm_error:
            raise ccxt.PermissionDenied('bybit {"retCode":10005,"retMsg":"Permission denied, please check your API key permissions."}')
        rows = [{"coin": "USDT", "productId": "428", "amount": f"{self.earn:.8f}", "totalPnl": "0.0123",
                 "yesterdayYield": "0.0011"}] if self.earn > 0 else []
        return {"retCode": 0, "result": {"list": rows}}

    async def privatePostV5EarnPlaceOrder(self, params=None):
        self._auth()
        if self.perm_error:
            raise ccxt.PermissionDenied('bybit {"retCode":10005,"retMsg":"Permission denied"}')
        p = dict(params or {})
        self.earn_orders.append(p)
        amount = float(p["amount"])
        assert p["category"] == "FlexibleSaving" and p["accountType"] == "UNIFIED" and p["productId"] == "428"
        assert len(p["orderLinkId"]) <= 36
        if p["orderType"] == "Stake":
            assert amount <= self.balance.get("USDT", 0) + 1e-9, "кладём больше, чем есть"
            self.balance["USDT"] = self.balance.get("USDT", 0) - amount
            self.earn += amount
        else:
            amount = min(amount, self.earn)
            self.earn -= amount
            if self.redeem_lag:
                self._pending += amount
            else:
                self.balance["USDT"] = self.balance.get("USDT", 0) + amount
        return {"retCode": 0, "retMsg": "OK", "result": {"orderId": "1", "orderLinkId": p["orderLinkId"]}}

    async def fetch_balance(self, params=None):
        if self._pending:
            self.redeem_lag -= 1
            if self.redeem_lag <= 0:
                self.balance["USDT"] = self.balance.get("USDT", 0) + self._pending
                self._pending = 0.0
        return await super().fetch_balance(params)


def setup(b, usdt=20.0, **kw):
    ex = EarnExchange("Bybit", {"TON/USDT": mk_market("TON", "USDT"), "BTC/USDT": mk_market("BTC", "USDT")},
                      {"TON/USDT": {"bid": 2.0, "ask": 2.002, "quoteVolume": 5e6, "last": 2.0},
                       "BTC/USDT": {"bid": 50_000, "ask": 50_001, "quoteVolume": 1e9, "last": 50_000}},
                      {"USDT": usdt}, **kw)
    ex.apiKey, ex.secret = "k", "s"
    b.scanner.exchanges = {"bybit": ex}
    b.trader.creds = {"bybit": {"apiKey": "k", "secret": "s"}}
    b.trader.key_status = {}
    return b.savings, ex


# --- разбор ответов Bybit ----------------------------------------------------------------------------------

def test_parse_product_positions_and_rounding():
    p = svm.parse_product({"result": {"list": [
        {"coin": "USDT", "productId": "1", "status": "Available", "estimateApr": "3.1%", "minStakeAmount": "1",
         "maxStakeAmount": "500", "precision": "4", "category": "FlexibleSaving",
         "tierAprDetails": [{"min": "0", "max": "500", "estimateApr": "8%"}, {"min": "500", "max": "-1",
                                                                             "estimateApr": "2%"}]},
        {"coin": "USDT", "productId": "2", "status": "Available", "estimateApr": "2%", "category": "FlexibleSaving"},
        {"coin": "BTC", "productId": "3", "status": "Available", "estimateApr": "9%", "category": "FlexibleSaving"},
    ]}})
    assert p["id"] == "1" and p["apr"] == 3.1 and p["prec"] == 4 and p["min"] == 1 and p["top_apr"] == 8
    assert svm.parse_product({"result": {"list": []}}) is None
    rows, total, earned, yday = svm.parse_positions({"result": {"list": [
        {"coin": "USDT", "productId": "1", "amount": "7.5", "totalPnl": "0.02", "yesterdayYield": "0.001"},
        {"coin": "BTC", "productId": "3", "amount": "1"}]}})
    assert rows == [{"product": "1", "amount": 7.5}] and total == 7.5 and earned == 0.02 and yday == 0.001
    assert svm.floor_to(5.6789, 2) == 5.67 and svm.ceil_to(5.6711, 2) == 5.68 and svm.floor_to(3.0, 2) == 3.0
    assert svm.is_perm_error(ccxt.PermissionDenied("bybit 10005")) and not svm.is_perm_error(ValueError("timeout"))


# --- положить ----------------------------------------------------------------------------------------------

def test_off_by_default_and_parks_idle_money_minus_reserve(bot_env):
    b, _ = bot_env
    sv, ex = setup(b, usdt=20.0)
    assert not sv.on and run(sv.step(force=True)) is None and not ex.earn_orders  # без согласия — ничего
    sv.st["on"], sv.st["keep"] = True, 3.0
    text = run(sv.step(force=True))
    assert "положил $17.00" in text and "5.50%" in text
    assert ex.earn == 17.0 and ex.balance["USDT"] == 3.0 and sv.st["staked"] == 17.0
    assert ex.earn_orders[-1]["orderType"] == "Stake" and ex.earn_orders[-1]["amount"] == "17.00"
    # меньше $1 сверху — не дёргаем биржу
    ex.balance["USDT"] = 3.5
    assert run(sv.step(force=True)) is None and len(ex.earn_orders) == 1
    # без force — не чаще раза в 10 минут
    ex.balance["USDT"] = 10.0
    assert run(sv.step()) is None
    # пока ждёт подтверждения ручная сделка — не кладём
    b.trader.pending["x"] = object()
    assert run(sv.step(force=True)) is None
    b.trader.pending.clear()


def test_slow_redeem_product_keeps_one_trade_ready(bot_env):
    b, _ = bot_env
    sv, ex = setup(b, usdt=30.0)
    orig = ex.publicGetV5EarnProduct

    async def slow(params=None):
        data = await orig(params)
        data["result"]["list"][0]["redeemProcessingMinute"] = "60"
        return data

    ex.publicGetV5EarnProduct = slow
    b.settings.max_trade_usd = 10
    sv.st["on"] = True
    run(sv.step(force=True))
    keep = b.trader.trade_cap()  # v63: держим наготове размер сделки с учётом щита (а не голый /set max_trade)
    assert ex.balance["USDT"] == keep and ex.earn == 30.0 - keep


def test_spendable_and_portfolio_count_parked_money(bot_env):
    b, _ = bot_env
    sv, ex = setup(b, usdt=12.0)
    sv.st["on"] = True
    run(sv.step(force=True))
    assert ex.balance["USDT"] == 0 and ex.earn == 12.0
    assert run(b.trader.free("bybit", "USDT")) == 0 and run(b.trader.spendable("bybit", "USDT")) == 12.0
    assert b.trader.parked("bingx", "USDT") == 0 and b.trader.parked("bybit", "BTC") == 0
    pf = run(b.trader.portfolio())
    item = pf["exchanges"][0]
    assert abs(item["total_usd"] - 12.0) < 1e-6 and any("копилка" in c["coin"] for c in item["coins"])


# --- забрать перед покупкой ------------------------------------------------------------------------------

def test_make_room_redeems_only_whats_missing_and_cools_down(bot_env):
    b, _ = bot_env
    sv, ex = setup(b, usdt=30.0)
    sv.st["on"] = True
    run(sv.step(force=True))
    ex.balance["USDT"] = 1.0  # пришёл доллар сверху
    free = run(b.trader.make_room("bybit", "USDT", 6.0))
    red = ex.earn_orders[-1]
    assert red["orderType"] == "Redeem" and red["toAccountType"] == "UNIFIED"
    assert 5.0 <= float(red["amount"]) <= 5.05 and free >= 6.0
    assert sv.st["cool_until"] > time.time() and run(sv.step()) is None  # сразу обратно не кладём
    assert "забрал" in sv.st["last"]
    # денег на счёте хватает — копилку не трогаем
    n = len(ex.earn_orders)
    run(b.trader.make_room("bybit", "USDT", 2.0))
    assert len(ex.earn_orders) == n


def test_make_room_waits_for_money_to_arrive(bot_env, monkeypatch):
    b, _ = bot_env
    sv, ex = setup(b, usdt=10.0)
    sv.st["on"] = True
    run(sv.step(force=True))
    ex.redeem_lag = 2
    sleeps = []

    async def fast_sleep(sec):
        sleeps.append(sec)

    monkeypatch.setattr(svm.asyncio, "sleep", fast_sleep)
    assert run(b.trader.make_room("bybit", "USDT", 5.0)) >= 5.0 and sleeps


def test_newstrade_live_buy_takes_money_from_savings(bot_env):
    from tests.test_newstrade_v48 import candles, ev

    b, _ = bot_env
    sv, ex = setup(b, usdt=20.0)
    ex.ohlcv = {"TON/USDT": candles(time.time(), 2.0)}
    b.news.st["on"] = True
    nt = b.newstrade
    sv.st["on"] = True
    run(sv.step(force=True))
    assert ex.balance["USDT"] == 0
    b.trader.state.live = True
    nt.st["cats"]["listing_major"] = [10, 9.0, 7]
    nt.st["real"] = True
    run(nt.process([ev()]))
    pos = nt.st["open"][0]
    assert pos["live"] and ex.created and ex.created[0][0] == "buy_cost"
    assert any(o["orderType"] == "Redeem" for o in ex.earn_orders)
    assert ex.earn > 0  # забрал только на сделку, остальное лежит дальше


def test_permission_error_is_explained_and_not_retried(bot_env):
    b, _ = bot_env
    sv, ex = setup(b)
    ex.perm_error = True
    sv.st["on"] = True
    assert run(sv.step(force=True)) is None
    why = sv.problem()
    assert why and "Earn" in why and "галочк" in why
    assert run(sv.step(force=True)) is None  # не долбим биржу
    assert "⚠️" in sv.text() and "не работает" in sv.short_line()
    # хозяин поставил галочку и включил заново — работает
    ex.perm_error = False
    text = run(sv.set_on(True))
    assert "положил" in text and ex.earn > 0 and sv.problem() is None


def test_no_bybit_key_means_no_savings(bot_env):
    b, _ = bot_env
    sv, ex = setup(b)
    b.trader.creds = {}
    sv.st["on"] = True
    assert "ключ Bybit" in sv.problem() and run(sv.step(force=True)) is None and not ex.earn_orders


def test_state_survives_restart(bot_env):
    b, _ = bot_env
    sv, ex = setup(b)
    sv.st["on"], sv.st["keep"] = True, 2.5
    run(sv.step(force=True))
    b.copy.restore(b.copy.export())
    assert b.savings.st["on"] and b.savings.st["keep"] == 2.5 and b.savings.st["staked"] == 17.5


# --- Telegram --------------------------------------------------------------------------------------------

def test_telegram_panel_buttons_on_off(bot_env):
    b, session = bot_env
    sv, ex = setup(b, usdt=9.0)

    async def go():
        await send(b, "/savings")
        assert "Копилка" in session.sent[-1][1] and "выключена" in session.sent[-1][1]
        assert "sv:on" in buttons(session.markups[-1])
        await press(b, "sv:on")
        assert ex.earn == 9.0 and any("положил $9.00" in t for _, t in session.sent[-3:])
        assert "sv:off" in buttons(session.markups[-1])
        await send(b, "/savings keep 2")
        assert sv.st["keep"] == 2.0
        await press(b, "sv:off")
        assert ex.earn == 0 and ex.balance["USDT"] == 9.0 and not sv.on
        assert any("Вернул $9.00" in t for _, t in session.sent[-3:])
        n = len(session.sent)
        await send(b, "/savings", user=555)  # чужой — ничего не видит и не меняет
        assert all("Лежит в копилке" not in t for _, t in session.sent[n:])

    run(go())


def test_profit_plan_points_earn_row_to_savings_with_real_apr(bot_env):
    b, _ = bot_env
    sv, ex = setup(b)
    sv.st["on"] = True
    run(sv.step(force=True))
    d = b.profit.status_dict(5)
    assert d["earn_apr"] == 5.5
    row = d["plan"]["rows"][-1]
    assert row["route"] == "earn" and row["cmd"] == "/savings"
    assert "Копилка" in b.profit.text(5)


# --- Профит-центр: спред и новости ---------------------------------------------------------------------

def spread_run(pnl, spent=10.0, mode="live", i=0):
    return {"id": f"r{i}", "mode": mode, "coin": "TON", "src": "bybit", "dst": "bingx", "stage": "done",
            "spent": spent, "pnl": pnl, "closed": time.time() - 3600 + i}


def test_profit_sees_spread_and_newstrade(bot_env):
    b, _ = bot_env
    assert "spread" in ROUTES and "news" in ROUTES
    b.spread.st["runs"] = [spread_run(0.05, mode="test", i=i) for i in range(10)]
    b.newstrade.st["closed"] = [{"coin": "TON", "pct": 1.2, "pnl": 0.1, "live": False, "closed": time.time()}
                                for _ in range(9)]
    ids = {e["id"]: e for e in b.profit.engines()}
    assert ids["spread_test"]["n"] == 10 and ids["spread_test"]["route"] == "spread"
    assert ids["news_demo"]["n"] == 9 and ids["news_demo"]["route"] == "news"
    assert "spread_real" not in ids and "news_real" not in ids


def test_guard_pauses_losing_real_spread_and_news(bot_env):
    b, _ = bot_env
    b.trader.creds = {"bybit": {"apiKey": "k", "secret": "s"}, "bingx": {"apiKey": "k", "secret": "s"}}
    b.trader.state.live = True
    b.spread.st["paper"] = False
    b.spread.st["runs"] = [spread_run(-0.3 - 0.01 * i, i=i) for i in range(10)]
    b.newstrade.st["real"] = True
    b.newstrade.st["closed"] = [{"coin": "TON", "pct": -2.0 - 0.1 * i, "pnl": -0.2, "live": True,
                                 "closed": time.time()} for i in range(10)]
    events = b.profit.check()
    texts = " ".join(e["text"] for e in events)
    assert "Спред между биржами" in texts and "Сделки по новостям" in texts
    assert b.spread.st["paused_until"] > time.time() + GUARD_PAUSE_SEC - 60
    assert any("Страж" in p for p in b.spread.problems())
    assert "Страж" in (b.newstrade.live_ready() or "")
    b.profit.resume("spread")
    b.profit.resume("news")
    assert not any("Страж" in p for p in b.spread.problems())
    assert b.newstrade.live_ready() is None
