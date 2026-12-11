"""🛡 Щит капитала (bot/capital.py): пол, запертая прибыль, осторожный режим, пауза после плохого дня, пополнения,
переводы в пути, блок всех покупок у пола, кнопки в Telegram."""

import asyncio

import pytest

from bot.trading import TradeError
from tests.test_ai_flow import buttons, press
from tests.test_telegram_flow import send

H = 3600
DAY = 24 * H
T0 = 1_800_000_000.0


def run(coro):
    return asyncio.run(coro)


def live(b):
    b.trader.state.live = True
    return b.capital


def test_first_money_sets_floor_and_limits(bot_env):
    b, _ = bot_env
    cap = live(b)
    b.settings.max_trade_usd = 10                # v63: по умолчанию $35
    assert cap.level(T0) == "wait" and cap.buy_block(T0) is None
    msgs = cap.update(100.0, T0)
    assert len(msgs) == 1 and "$100.00" in msgs[0][0] and "$85.00" in msgs[0][0]
    assert cap.floor() == pytest.approx(85.0)
    assert cap.level(T0) == "ok"
    assert b.trader.trade_cap() == 10.0          # /set max_trade 10 меньше 1/5 капитала ($20)
    assert b.trader.loss_cap() == 2.0            # /set daily_loss 2 меньше 3% вложенного ($3)
    b.settings.max_trade_usd = 50
    b.settings.daily_loss_usd = 10
    assert b.trader.trade_cap() == 20.0          # одна сделка ≤ 1/5 капитала
    assert b.trader.loss_cap() == 3.0            # убыток в день ≤ 3% вложенного


def test_paper_mode_never_limits(bot_env):
    b, _ = bot_env
    cap = b.capital
    cap.update(100.0, T0)
    cap.update(80.0, T0 + 2 * DAY)
    assert cap.level() == "stop"
    assert b.trader.state.live is False
    assert cap.buy_block() is None and b.trader.trade_cap() == b.settings.max_trade_usd
    b.trader._check_limits(5.0, True, "auto")    # тест-режим: щит только смотрит


def test_deposit_is_not_profit(bot_env):
    b, _ = bot_env
    cap = live(b)
    cap.update(5.0, T0)
    msgs = cap.update(105.0, T0 + 900)
    assert any("пополнение" in m[0] for m in msgs)
    st = cap.st
    assert st["base"] == pytest.approx(105.0) and st["peak"] == pytest.approx(105.0) and st["deposits"] == 100.0
    assert cap.floor() == pytest.approx(105 * 0.85)
    # рост за долгий перерыв — это рынок, а не пополнение
    cap.update(130.0, T0 + 900 + 4 * H)
    assert st["base"] == pytest.approx(105.0) and st["peak"] == pytest.approx(130.0)


def test_profit_lock_raises_floor(bot_env):
    b, _ = bot_env
    cap = live(b)
    cap.update(100.0, T0)
    for i, eq in enumerate((108, 116, 124, 130), 1):  # растёт без скачков ≥10% за проверку
        cap.update(float(eq), T0 + i * DAY)
    assert cap.floor() == pytest.approx(100.0)  # 85 + 0.5 × 30: вложенное уже не потерять
    assert cap.short_line().startswith("🛡 Капитал $130.00")
    cap.update(118.0, T0 + 10 * DAY)
    assert cap.level(T0 + 10 * DAY) == "ok"   # запас (118 − 100) / 15 > половины
    msgs = cap.update(100.0, T0 + 12 * DAY)
    assert cap.level(T0 + 12 * DAY) == "stop" and any("СТОП" in m[0] for m in msgs)


def test_careful_then_stop_blocks_every_buy(bot_env):
    b, _ = bot_env
    cap = live(b)
    b.settings.max_trade_usd = 10                # v63: по умолчанию $35
    cap.update(100.0, T0)
    cap.update(96.0, T0 + 2 * DAY)
    assert cap.level(T0 + 2 * DAY) == "ok"
    msgs = cap.update(92.0, T0 + 4 * DAY)    # потрачено 8 из 15 → больше половины запаса
    assert cap.level(T0 + 4 * DAY) == "careful" and any("вдвое меньше" in m[0] for m in msgs)
    assert b.trader.trade_cap() == 5.0
    with pytest.raises(TradeError, match="щит"):
        b.trader._check_limits(8.0, True, "auto")
    b.trader._check_limits(5.0, True, "auto")
    msgs = cap.update(85.0, T0 + 6 * DAY)
    assert cap.st["stopped"] and any("СТОП" in m[0] for m in msgs)
    for source in ("auto", "manual", "spread"):
        with pytest.raises(TradeError, match="пол"):
            b.trader._check_limits(1.0, True, source)
    b.trader._check_limits(1.0, False, "auto")  # продавать можно всегда
    cap.update(95.0, T0 + 7 * DAY)            # отскок не снимает стоп сам
    assert cap.level(T0 + 7 * DAY) == "stop"
    assert b.autonomy.pilot_block({}, T0 + 7 * DAY) is not None
    text = cap.resume(T0 + 7 * DAY)
    assert "Продолжаю" in text and cap.st["base"] == 95.0 and cap.level(T0 + 7 * DAY) == "ok"
    assert cap.floor() == pytest.approx(95 * 0.85)


def test_bad_day_pause(bot_env):
    b, _ = bot_env
    cap = live(b)
    cap.update(100.0, T0)
    cap.update(98.0, T0 + H)
    msgs = cap.update(94.5, T0 + 2 * H)
    assert cap.level(T0 + 2 * H) == "pause" and any("пауза 12 часов" in m[0] for m in msgs)
    assert "пауза" in cap.buy_block(T0 + 2 * H)
    cap.update(94.0, T0 + 3 * H)              # пауза не продлевается каждую проверку
    assert cap.st["pause_until"] == pytest.approx(T0 + 2 * H + 12 * H)
    assert cap.level(T0 + 15 * H) == "ok" and cap.buy_block(T0 + 15 * H) is None


def test_transfer_in_flight_does_not_stop(bot_env):
    b, _ = bot_env
    cap = live(b)
    cap.update(100.0, T0)
    b.trader.state.transfers = {"items": [{"status": "sent", "at": T0 + 100, "amount": 40, "coin": "USDT"}]}
    msgs = cap.update(60.0, T0 + 900)
    assert cap.level(T0 + 900) == "ok" and not cap.st["stopped"]
    assert all("СТОП" not in m[0] for m in msgs)
    b.trader.state.transfers["items"][0]["status"] = "done"
    cap.update(99.5, T0 + 1800)
    assert cap.level(T0 + 1800) == "ok"


def test_big_drop_asks_about_withdrawal_and_rebase(bot_env):
    b, _ = bot_env
    cap = live(b)
    cap.update(100.0, T0)
    msgs = cap.update(60.0, T0 + 900)
    assert any(ask for _, ask in msgs)
    assert cap.level(T0 + 900) == "stop"      # без ответа хозяина — считаем убытком (безопасная сторона)
    text = cap.rebase(T0 + 1000)
    assert "вложено $60.00" in text and cap.level(T0 + 1000) == "ok"


def test_capital_command_and_buttons(bot_env):
    b, session = bot_env
    cap = live(b)

    async def portfolio():
        return {"total_usd": 100.0, "exchanges": [{"exchange": "bybit", "total_usd": 100.0}]}

    b.trader.creds = {"bybit": {"apiKey": "k", "secret": "s"}}
    b.trader.portfolio = portfolio

    async def go():
        await send(b, "/capital")
        texts = [t for _, t in session.sent]
        assert any("охраняет $100.00" in t for t in texts)
        assert "Щит капитала" in texts[-1] and "пол $85.00" in texts[-1]
        assert "cg:risk:20" in buttons(session.markups[-1])
        await press(b, "cg:risk:20")
        assert cap.st["risk"] == 0.2 and "пол теперь $80.00" in "\n".join(t for _, t in session.sent[-2:])
        await press(b, "cg:off")
        assert cap.st["on"] and "Выключить щит?" in session.sent[-1][1]
        await press(b, "cg:off!")
        assert not cap.st["on"] and cap.buy_block() is None
        await press(b, "cg:on")
        assert cap.st["on"]
        await press(b, "cg:refresh", user=111)
        assert cap.st["on"]

    run(go())


def test_refresh_ignores_partial_balances(bot_env):
    from bot import capital

    b, _ = bot_env
    cap = live(b)
    cap.update(100.0, T0)

    async def portfolio():
        return {"total_usd": 40.0, "exchanges": [{"exchange": "bybit", "total_usd": 40.0},
                                                 {"exchange": "bingx", "error": "timeout"}]}

    b.trader.creds = {"bybit": {}, "bingx": {}}
    b.trader.portfolio = portfolio
    assert run(capital.refresh(b)) == []
    assert cap.st["eq"] == 100.0 and not cap.st["stopped"]


def test_state_survives_save(bot_env):
    b, _ = bot_env
    cap = live(b)
    cap.update(100.0, T0)
    raw = b.trader.export()
    b.trader.restore(raw)
    assert b.capital.st["base"] == 100.0 and b.capital.floor() == pytest.approx(85.0)
