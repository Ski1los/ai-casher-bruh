"""🧠 Мозг рынка: индикаторы, режим рынка, пауза покупок при обвале, запасной источник, данные для ИИ."""
import asyncio
import time

from bot import market_brain as mb
from bot import ta
from bot.meme_ai import parse_verdict

NOW = 1_800_000_000.0


# --- индикаторы -----------------------------------------------------------------------------------

def test_indicators_basic():
    flat = [100.0] * 60
    assert ta.ema(flat, 20) == 100.0 and ta.ema(flat[:5], 20) is None
    up = [100 + i for i in range(60)]
    assert ta.rsi(up) == 100.0 and ta.trend(up) == "up"
    down = [200 - i for i in range(60)]
    assert ta.rsi(down) < 1 and ta.trend(down) == "down"
    assert ta.trend(flat) == "flat"
    assert round(ta.change_pct([100, 110], 1), 6) == 10.0 and ta.change_pct([100], 1) is None
    a = ta.atr_pct([101.0] * 30, [99.0] * 30, [100.0] * 30)
    assert abs(a - 2.0) < 1e-9
    zig = [100 + (1 if i % 2 else -1) for i in range(60)]
    assert 40 < ta.rsi(zig) < 60


# --- фейковые биржи ---------------------------------------------------------------------------------

def bybit_kline(closes):
    rows = [[str(int(NOW * 1000) - (len(closes) - i) * 3_600_000), str(c), str(c * 1.002), str(c * 0.998), str(c), "1", "1"]
            for i, c in enumerate(closes)]
    return {"retCode": 0, "result": {"list": list(reversed(rows))}}  # Bybit: новые сначала


def fake_get(prices: dict, fail_bybit=False, funding="0.0001", oi=(100, 100, 100, 100, 100), buy="0.5"):
    calls = []

    async def get(url, params=None):
        calls.append(url)
        sym = (params or {}).get("symbol", "")
        if "bybit" in url:
            if fail_bybit:
                raise RuntimeError("api.bybit.com: ошибка 403")
            coin = sym.replace("USDT", "")
            if url.endswith("/kline"):
                return bybit_kline(prices[coin])
            if url.endswith("/tickers"):
                return {"result": {"list": [{"fundingRate": funding}]}}
            if url.endswith("/open-interest"):
                return {"result": {"list": [{"openInterest": str(x)} for x in oi]}}
            if url.endswith("/account-ratio"):
                return {"result": {"list": [{"buyRatio": buy, "sellRatio": "0.5"}]}}
        if "bingx" in url:
            coin = sym.replace("-USDT", "")
            if "klines" in url:
                cl = prices[coin]
                return {"code": 0, "data": [{"time": int(NOW * 1000) - (len(cl) - i) * 3_600_000, "open": c, "close": c,
                                             "high": c * 1.002, "low": c * 0.998} for i, c in enumerate(cl)]}
            return {"data": {"lastFundingRate": "0.0002"}}
        if "coingecko" in url:
            return {"data": {"market_cap_percentage": {"btc": 57.3}, "market_cap_change_percentage_24h_usd": 0.4}}
        raise AssertionError(url)

    return get, calls


def calm():
    return {c: [p] * 80 for c, p in (("BTC", 90000.0), ("ETH", 3000.0), ("SOL", 150.0))}


def test_calm_market_no_pause():
    br = mb.Brain()
    br._get, calls = fake_get(calm())
    msgs = asyncio.run(br.tick(NOW))
    assert msgs == [] and br.pause(NOW) is None
    assert br.reg["label"].endswith("спокойно") and abs(br.reg["score"]) < 30
    assert br.coins["BTC"]["long_ratio"] == 0.5 and br.coins["BTC"]["funding_pct"] == 0.01
    assert br.glob["btc_dominance"] == 57.3 and br.src["SOL"] == "Bybit"
    assert "Рынок:" in br.short(NOW) and br.fresh(NOW) and not br.fresh(NOW + mb.STALE_SEC + 1)
    assert any("coingecko" in u for u in calls)


def test_crash_pauses_buys_and_notifies_once():
    p = calm()
    p["BTC"] = [90000.0] * 79 + [87300.0]  # −3% за последний час
    br = mb.Brain()
    br._get, _ = fake_get(p)
    msgs = asyncio.run(br.tick(NOW))
    assert len(msgs) == 1 and "Обвал рынка" in msgs[0] and "BTC" in msgs[0]
    until, why = br.pause(NOW)
    assert until == NOW + mb.PAUSE_SEC and "обвал" in why
    assert asyncio.run(br.tick(NOW + 900)) == []  # обвал продолжается — не спамим, пауза продлевается
    assert br.pause(NOW + 900)[0] == NOW + 900 + mb.PAUSE_SEC
    br._get, _ = fake_get(calm())
    asyncio.run(br.tick(NOW + 1800))
    assert br.pause(NOW + 1800) is not None and br.pause(NOW + 900 + mb.PAUSE_SEC + 1) is None  # пауза доживает свой час


def test_liquidation_cascade_detected():
    p = calm()
    p["BTC"] = [90000.0] * 76 + [89000.0, 88200.0, 87600.0, 87200.0]  # −3.1% за 4 ч, но не −2.5% за час
    br = mb.Brain()
    br._get, _ = fake_get(p, oi=(90, 93, 96, 98, 100))
    asyncio.run(br.tick(NOW))
    assert br.pause(NOW) and "ликвидаций" in br.pause(NOW)[1]
    assert any("ликвидации лонгов" in r for r in br.reg["reasons"])


def test_overheated_crowd_lowers_score():
    p = {c: [100 + i * 0.5 for i in range(80)] for c in ("BTC", "ETH", "SOL")}
    br = mb.Brain()
    br._get, _ = fake_get(p)
    asyncio.run(br.tick(NOW))
    hot_free = br.reg["score"]
    br2 = mb.Brain()
    br2._get, _ = fake_get(p, funding="0.0008", buy="0.72")
    asyncio.run(br2.tick(NOW))
    assert br2.reg["score"] < hot_free
    assert any("толпа в лонгах" in r for r in br2.reg["reasons"])


def test_bybit_blocked_falls_back_to_bingx():
    br = mb.Brain()
    br._get, calls = fake_get(calm(), fail_bybit=True)
    asyncio.run(br.tick(NOW))
    assert set(br.src.values()) == {"BingX"} and br.coins["BTC"]["funding_pct"] == 0.02
    assert br.coins["BTC"]["price"] == 90000.0


def test_everything_down_keeps_old_picture():
    br = mb.Brain()

    async def down(url, params=None):
        raise RuntimeError("нет сети")

    br._get = down
    assert asyncio.run(br.tick(NOW)) == [] and br.at == 0 and "нет сети" in br.err
    assert br.context(NOW)["ready"] is False and "собираю" in br.text(NOW)


def test_news_pause_includes_market_crash(bot_env):
    b, _ = bot_env
    b.brain.pause_until, b.brain.pause_why = time.time() + 600, "🔴 обвал рынка: BTC -3.0% за час"
    p = b.news.pause()
    assert p and "обвал" in p[1]
    b.news.st["on"] = False  # даже если новости выключены — обвал всё равно стопорит покупки
    assert b.news.pause() and "обвал" in b.news.pause()[1]
    b.brain.pause_until = 0


def test_sniper_judge_gets_market_line(bot_env):
    b, _ = bot_env
    b.brain._get, _ = fake_get(calm())
    asyncio.run(b.brain.tick())
    assert b.sniper._market_hint(time.time()).startswith("Рынок:")
    assert "market_brain" in b.ai_context() and b.ai_context()["market_brain"]["regime"]


def test_market_command(bot_env):
    from tests.test_telegram_flow import send

    b, session = bot_env
    b.brain._get, _ = fake_get(calm())

    async def flow():
        await send(b, "/market")

    asyncio.run(flow())
    text = session.sent[-1][1]
    assert "Мозг рынка" in text and "BTC" in text and "SOL" in text and "доля BTC 57.3%" in text


def test_judge_chain_fields_kept():
    v = parse_verdict('{"pro":"объём растёт","con":"дев держит 20%","fail":"дев продаст","verdict":"skip","conf":80,'
                      '"why":"риск дева","risk":"дев"}')
    assert v["verdict"] == "skip" and v["con"] == "дев держит 20%" and v["fail"] == "дев продаст"
    assert "pro" not in parse_verdict('{"verdict":"buy","conf":60}')


def test_help_fits_telegram():
    from bot.telegram_bot import HELP_TEXT
    assert len(HELP_TEXT) <= 4096 and "/market" in HELP_TEXT
