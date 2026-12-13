"""v66: 🛫 предполётные проверки кодом (Quant Core), протокол ИИ, CMD:-команды, тревоги, трение стакана."""

import asyncio
import time
from types import SimpleNamespace

from bot import preflight
from bot.ai import AIAssistant, OrderIntent, extract_alerts, normalize_cmd
from bot.trading import friction_warnings
from tests.test_telegram_flow import send


def run(coro):
    return asyncio.run(coro)


def fake_ai(reply: str) -> AIAssistant:
    async def chat(messages, max_tokens=1200, background=False):
        return reply

    return AIAssistant(SimpleNamespace(chat=chat, last_model="m", configured=True))


def test_cmd_lines_become_orders_and_settings():
    raw = ("✅ РАЗРЕШЕНО\nМатематика: 0.8% − 0.2% = 0.6%\n"
           "CMD:ORDER|buy|bybit|BTC|5|none|Спред 0.8%, стакан подтверждает\n"
           "CMD:ORDER|sell|bingx|SOL|all|150.5|фиксируем\n"
           "CMD:SET|tri_min|0.4|комиссии выросли")
    norm = normalize_cmd(raw)
    assert "ORDER buy bybit BTC 5 — Спред 0.8%" in norm and "ORDER sell bingx SOL all @150.5 — фиксируем" in norm
    assert "SET tri_min=0.4 — комиссии выросли" in norm
    ans = run(fake_ai(raw).ask(1, "купи биткоин на 5$", {}))
    assert [(o.side, o.exchange, o.coin, o.amount, o.price) for o in ans.orders] == [
        ("buy", "bybit", "BTC", "5", None), ("sell", "bingx", "SOL", "all", 150.5)]
    assert [(p.key, p.value) for p in ans.proposals] == [("tri_min", 0.4)]
    assert "CMD:" not in ans.html


def test_critical_alert_cancels_orders_and_is_shown_first():
    raw = ("🛑 ЗАБЛОКИРОВАНО\nORDER buy bybit PEPE 5 — пробуем\n"
           "CMD:ALERT|CRITICAL|Honeypot: продать нельзя\nALERT WARNING — ликвидность $8k")
    text, alerts = extract_alerts(raw)
    assert alerts == [("CRITICAL", "Honeypot: продать нельзя"), ("WARNING", "ликвидность $8k")]
    assert "ALERT" not in text
    ans = run(fake_ai(raw).ask(1, "купи PEPE", {}))
    assert ans.orders == [] and ans.alerts[0][0] == "CRITICAL"
    assert ans.html.startswith("🚨 <b>КРИТИЧНО</b>: Honeypot")


def test_withdraw_advice_still_filtered_with_new_protocol():
    ans = run(fake_ai("Включи право вывод у ключа, так быстрее.\nALERT INFO — всё ок").ask(1, "ключи?", {}))
    assert "Включи право вывод" not in ans.html and "ℹ️: всё ок" in ans.html


def test_friction_warnings_slippage_and_depth():
    asks = [[100.0, 0.1], [100.5, 0.1], [101.0, 0.1]]  # ≈$30 в трёх лучших уровнях
    w = friction_warnings(asks, 20.0, 100.4)
    assert any("проскальзывание ≈0.40%" in x for x in w) and any("объёма лучших 3 уровней" in x for x in w)
    deep = [[100.0, 100.0], [100.01, 100.0], [100.02, 100.0]]
    assert friction_warnings(deep, 20.0, 100.0) == []
    assert friction_warnings([], 20.0, 100.0) == []


def test_preflight_blocks_live_buys_when_market_snapshot_is_stale(bot_env):
    b, _ = bot_env
    now = time.time()
    b.trader.state.live = True
    b.brain.at = now - preflight.MARKET_STALE_SEC - 1
    b.brain.coins = {"BTC": {"chg_1h": 0.0}}
    pf = preflight.check(b, now)
    market = next(c for c in pf["checks"] if c["name"] == "MARKET_REGIME")
    assert market["status"] == "blocked"
    assert "устарел" in market["why"]
    assert preflight.buy_block(b, now)

    # Безопасное восстановление: свежий снимок снимает именно stale-блокировку.
    b.brain.at = now
    pf = preflight.check(b, now)
    market = next(c for c in pf["checks"] if c["name"] == "MARKET_REGIME")
    assert market["status"] != "blocked"
    assert preflight.buy_block(b, now) is None


def test_preflight_blocks_ai_buy_on_crash_and_command(bot_env):
    b, session = bot_env
    pf = preflight.check(b)
    assert pf["status"] in ("ok", "demo") and pf["label"] and pf["checks"]
    assert any(c["name"] == "MARKET_REGIME" for c in pf["checks"])
    assert "preflight" in b.ai_context() and b.ai_context()["preflight"]["status"] == pf["status"]
    # обвал рынка: «мозг» ставит паузу → покупку по совету ИИ код не готовит (только в реальном режиме)
    b.brain.pause_until, b.brain.pause_why = time.time() + 3600, "обвал: BTC −3% за час"
    b.brain.coins = {"BTC": {"chg_1h": -3.0}}
    pf = preflight.check(b)
    market = next(c for c in pf["checks"] if c["name"] == "MARKET_REGIME")
    assert pf["status"] == "blocked" and market["status"] == "blocked" and "BTC -3.0%" in market["why"]
    assert "обвал" in preflight.buy_block(b)
    b.trader.state.live = True
    from bot import trading_ui
    text, rows = run(trading_ui.plans_from_intents(b, [OrderIntent("buy", "bybit", "BTC", "5")]))
    assert "Покупку BTC не готовлю" in text and rows == []

    async def flow():
        await send(b, "/preflight")
        out = session.sent[-1][1]
        assert "Предполётная проверка" in out and "ЗАБЛОКИРОВАНО" in out and "🧠 Рынок" in out

    run(flow())


def test_preflight_key_with_withdraw_but_transfers_off_is_blocked(bot_env):
    b, _ = bot_env
    b.trader.key_info = {"bybit": {"spot_trade": True, "withdraw": True}}
    b.trader.state.transfers = {"allowed": False}
    ops = next(c for c in preflight.check(b)["checks"] if c["name"] == "OPERATIONAL_SAFETY")
    assert ops["status"] == "blocked" and "переводы выключены" in ops["why"]
    b.trader.state.transfers = {"allowed": True}  # вывод включён намеренно для 🔁 переводов (FU46) — это не блок
    ops = next(c for c in preflight.check(b)["checks"] if c["name"] == "OPERATIONAL_SAFETY")
    assert ops["status"] == "ok" and "для 🔁 переводов" in ops["why"]
