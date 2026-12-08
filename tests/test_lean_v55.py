"""v55 оптимизация: оценка баланса по ценам из скана (без запроса на каждую монету), статика приложения
хранится только сжатой, снайпер честно говорит, сколько токенов из новостей поставил в очередь."""

import asyncio
import gzip
import time

from tests.test_telegram_flow import exchanges


def run(coro):
    return asyncio.run(coro)


def test_scan_prices_value_balances_without_extra_requests(bot_env):
    b, _ = bot_env
    run(b.scanner.scan())
    at, bids = b.scanner.bids["a"]
    assert bids["BTC"] == 50_000 and bids["PEPE"] == 0.0000099 and time.time() - at < 5
    ex = b.scanner.exchanges["a"]
    calls = []

    async def fetch_ticker(symbol):
        calls.append(symbol)
        return {"bid": 1.0}

    ex.fetch_ticker = fetch_ticker
    prices = run(b.trader.usd_prices("a", ["USDT", "BTC", "PEPE"]))
    assert prices == {"USDT": 1.0, "BTC": 50_000, "PEPE": 0.0000099}
    assert calls == []  # всё нашлось в скане
    b.scanner.bids["a"] = (time.time() - 3600, bids)  # скан старый — цены спрашиваем у биржи
    prices = run(b.trader.usd_prices("a", ["BTC"]))
    assert calls == ["BTC/USDT"] and prices["BTC"] == 1.0


def test_unknown_exchange_prices_still_work(bot_env):
    b, _ = bot_env
    b.scanner.exchanges = exchanges()
    b.scanner.bids.clear()
    ex = b.scanner.exchanges["b"]

    async def fetch_ticker(symbol):
        return {"bid": 2.5}

    ex.fetch_ticker = fetch_ticker
    assert run(b.trader.usd_prices("b", ["BTC"])) == {"BTC": 2.5}


def test_webapp_keeps_only_gzip(tmp_path):
    from bot.webapp import WebApp

    (tmp_path / "index.html").write_text("<html>{{V}}</html>")
    (tmp_path / "app.js").write_text("console.log('hi');" * 100)

    class B:
        pass

    app = WebApp(B(), "1:x", static_dir=tmp_path)
    packed, ctype = app._static["app.js"]
    assert ctype == "application/javascript"
    assert gzip.decompress(packed) == ("console.log('hi');" * 100).encode()

    class Req:
        headers = {}

    resp = app._file(Req(), "app.js", cache=True)
    assert resp.body == ("console.log('hi');" * 100).encode() and "Content-Encoding" not in resp.headers
    Req.headers = {"Accept-Encoding": "gzip, br"}
    resp = app._file(Req(), "index.html", cache=False)
    assert resp.headers["Content-Encoding"] == "gzip" and app._version.encode() in gzip.decompress(resp.body)


def test_sniper_process_news_returns_count(bot_env):
    b, _ = bot_env
    sn = b.sniper
    assert run(sn.process_news([])) == 0
    sn.st["on"] = False
    assert run(sn.process_news([{"title": "Binance will list $WIF"}])) == 0
