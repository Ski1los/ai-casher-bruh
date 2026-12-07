"""v54: 🎯 снайпер мемкоинов — новость/сигнал → токен → проверки риска → демо-сделка → строгий выход → экзамен."""

from __future__ import annotations

import asyncio
import time

from bot import sniper as snm
from bot.dex import Pair
from tests.test_ai_flow import buttons, press
from tests.test_telegram_flow import send

bot_env = __import__("tests.test_telegram_flow", fromlist=["bot_env"]).bot_env

MINT = "So1aNaMemeMint1111111111111111111111111111"
COPY = "CopyMint22222222222222222222222222222222222"


def run(coro):
    return asyncio.run(coro)


def pair(mint=MINT, symbol="WIF", price=1.0, liq=80_000, age_h=5, chg5=5.0, chg1h=20.0, buys=300, sells=200,
         name="dogwifhat"):
    return Pair(chain="solana", dex="raydium", url="", pair_address="P" + mint[:8], symbol=symbol, name=name,
                address=mint, quote="SOL", price_usd=price, change={"m5": chg5, "h1": chg1h}, liquidity_usd=liq,
                volume_h24=1e6, market_cap=5e6, created_at=time.time() - age_h * 3600, buys_h1=buys, sells_h1=sells)


GOOD_SEC = {"top10": 0.15, "dev": 0.0, "insider": 0.02, "bundler": 0.03, "rug": 0.02, "holders": 2500,
            "dev_sold": True, "honeypot": False, "mint_ok": True, "freeze_ok": True}
GOOD_CHAIN = {"value": {"data": {"parsed": {"type": "mint", "info": {"mintAuthority": None, "freezeAuthority": None}}}}}


def wire(b, p=None, sec=None, chain=None, rt=-0.015, rug=None):
    """Подменить сеть: DexScreener, GMGN/RugCheck, Solana RPC, Jupiter."""
    state = {"pair": p or pair(), "rt": rt}

    async def pairs(mints):
        pr = state["pair"]
        return {m: pr for m in mints if pr is not None and pr.address == m}

    async def token_check(mint, now=None):
        return dict(GOOD_SEC if sec is None else sec)

    async def rug_safe(mint):
        return rug if rug is not None else {"score": 5, "risks": [], "lp_locked": 100.0}

    async def rpc_call(method, params):
        return GOOD_CHAIN if chain is None else chain

    async def sol_usd():
        return 150.0

    async def roundtrip(mint, lamports):
        if isinstance(state["rt"], Exception):
            raise state["rt"]
        return state["rt"]

    b.copy._pairs = pairs
    b.pulse.token_check = token_check
    b.dex.rug_safe = rug_safe
    b.copy.rpc.call = rpc_call
    b.copy.sol_usd = sol_usd
    b.meme.roundtrip = roundtrip
    return state


def offer(b, src=("smart",), f=None, mint=MINT):
    ff = {"src": list(src), "smart": 2, "kol": 1}
    ff.update(f or {})
    return b.sniper.offer([{"mint": mint, "symbol": "WIF", "f": ff, "who": "GMGN"}])


# --- чистые функции -------------------------------------------------------------------------------------------

def test_extract_terms_cashtags_tickers_names():
    terms = snm.extract_terms("Elon tweets about $WIF and BONK, Coinbase will list Popcat", known={"BONK"})
    assert ("WIF", "cashtag") in terms and all(t != "BONK" for t, _ in terms)  # BONK есть на бирже — это /newstrade
    assert ("Popcat", "name") in terms
    assert snm.extract_terms("SEC and ETF news: BTC hits ATH") == []  # служебные слова и мейджоры — не мемкоины


def test_pick_token_dominance_and_copies():
    top = pair(liq=200_000)
    copy = pair(mint=COPY, liq=10_000)
    eth = Pair(chain="ethereum", dex="uni", url="", pair_address="x", symbol="WIF", name="", address="0x1",
               quote="ETH", price_usd=1, liquidity_usd=9e6)
    p, why = snm.pick_token([copy, top, eth], "wif")
    assert p is top and why == ""
    p, why = snm.pick_token([top, pair(mint=COPY, liq=150_000)], "WIF")
    assert p is None and "копии" in why
    p, why = snm.pick_token([pair(liq=5_000)], "WIF")
    assert p is None and "мало" in why
    assert snm.pick_token([], "WIF")[0] is None


def test_chain_flags_token2022():
    info = {"value": {"data": {"parsed": {"type": "mint", "info": {
        "mintAuthority": "Dev111", "freezeAuthority": None, "extensions": [
            {"extension": "permanentDelegate", "state": {"delegate": "Evil"}},
            {"extension": "transferFeeConfig", "state": {"newerTransferFee": {"transferFeeBasisPoints": 900}}},
            {"extension": "transferHook", "state": {"programId": "Hook"}}]}}}}}
    f = snm.chain_flags(info)
    assert f["ok"] and not f["mint_ok"] and f["freeze_ok"] and set(f["danger"]) == {"delegate", "fee", "hook"}
    assert snm.chain_flags(GOOD_CHAIN) == {"ok": True, "mint_ok": True, "freeze_ok": True, "danger": [], "fee_bps": 0}
    assert snm.chain_flags(None) == {"ok": False}


def test_assess_blocks_every_danger():
    base = {"liq": 80_000, "smart": 2, "bs": 1.5, "age_h": 3, "chg5m": 5, "chg1h": 10, **GOOD_SEC}
    a = snm.assess(base, {"ok": True, "mint_ok": True, "freeze_ok": True, "danger": []}, -0.01)
    assert a["ok"] and a["score"] >= 65 and not a["blocks"]
    cases = {
        "mint": ({}, {"ok": True, "mint_ok": False, "freeze_ok": True, "danger": []}, None),
        "freeze": ({"freeze_ok": False}, None, None),
        "delegate": ({}, {"ok": True, "mint_ok": True, "freeze_ok": True, "danger": ["delegate"]}, None),
        "honeypot": ({"honeypot": True}, None, None),
        "roundtrip": ({}, None, -0.12),
        "liq": ({"liq": 9_000}, None, None),
        "no_sells": ({"buys_h1": 80, "sells_h1": 0}, None, None),
        "young": ({"age_h": 0.05, "smart": 0}, None, None),
        "late": ({"chg1h": 300}, None, None),
        "top10": ({"top10": 0.7}, None, None),
        "dev": ({"dev": 0.4, "dev_sold": False}, None, None),
        "bundler": ({"bundler": 0.5}, None, None),
        "rugcheck": ({"rugcheck": 80}, None, None),
    }
    for want, (patch, chain, rt) in cases.items():
        r = snm.assess({**base, **patch}, chain, rt)
        assert want in r["blocks"] and not r["ok"], want
    # без умных денег и с плохими цифрами — оценка ниже порога, даже без запретов
    weak = snm.assess({"liq": 16_000, "bs": 0.7, "holders": 50, "top10": 0.4, "rug": 0.2}, None, -0.05)
    assert not weak["blocks"] and not weak["ok"] and weak["score"] < 65
    # источник, доказанно теряющий на демо, тянет оценку вниз
    lost = snm.assess({**base, "src": ["promo"]}, None, -0.01, {"promo": -12.0})
    assert lost["raw"] < a["raw"] and any("в минусе" in m for m in lost["minus"])


# --- сделки на демо -------------------------------------------------------------------------------------------

def test_pulse_offer_to_demo_buy_and_message(bot_env):
    b, session = bot_env
    wire(b)
    sn = b.sniper
    assert offer(b) == 1 and offer(b) == 0  # повтор в очередь не попадает
    events = run(sn.step())
    assert MINT in sn.st["open"] and not sn.st["open"][MINT]["live"]
    pos = sn.st["open"][MINT]
    assert 1.0 <= pos["usd"] <= 5.0 and sn.st["cash"] < snm.DEMO_START
    assert events and "Демо-покупка" in events[0]["text"] and "оценка" in events[0]["text"]
    assert "cb:sn:sell:" + MINT in [u for _, u in events[0]["buttons"]]
    # тот же токен второй раз за 6 часов не проверяется
    assert offer(b) == 0


def test_risky_token_rejected_with_reason(bot_env):
    b, _ = bot_env
    wire(b, chain={"value": {"data": {"parsed": {"type": "mint", "info": {"mintAuthority": "Dev",
                                                                             "freezeAuthority": None}}}}})
    offer(b)
    run(b.sniper.step())
    st = b.sniper.st
    assert not st["open"] and "mint не отозван" in st["skips"][-1]["why"] and st["why"]["mint"] == 1
    # honeypot по Jupiter
    wire(b, rt=Exception("токен нельзя продать обратно — похоже на ловушку (honeypot)"))
    offer(b, mint=COPY)
    b.copy._pairs = lambda m: asyncio.sleep(0, {COPY: pair(mint=COPY)})
    run(b.sniper.step())
    assert not st["open"] and "honeypot" in st["skips"][-1]["why"]


def test_exits_stop_half_trailing_rug_and_flat(bot_env):
    b, _ = bot_env
    sn = b.sniper
    now = time.time()
    pos = {"entry": 1.0, "max": 1.0, "liq0": 80_000, "half": False, "at": now}
    assert "стоп" in sn.exit_why(pos, 0.74, 80_000, now)[0]
    assert "rug" in sn.exit_why(pos, 1.0, 30_000, now)[0]
    why, half = sn.exit_why(pos, 2.05, 80_000, now)
    assert half and "половину" in why
    pos.update(half=True, max=1.6)
    assert "откат" in sn.exit_why(pos, 1.25, 80_000, now)[0]
    assert sn.exit_why(pos, 1.5, 80_000, now)[0] is None
    flat = {"entry": 1.0, "max": 1.03, "liq0": 80_000, "half": False, "at": now - 3700}
    assert "за час" in sn.exit_why(flat, 0.97, 80_000, now)[0]
    old = {"entry": 1.0, "max": 1.3, "liq0": 80_000, "half": False, "at": now - 7 * 3600}
    assert "6 час" in sn.exit_why(old, 1.2, 80_000, now)[0]


def test_demo_round_trip_books_result_and_exam(bot_env):
    b, _ = bot_env
    state = wire(b)
    sn = b.sniper
    offer(b)
    run(sn.step())
    cash0 = sn.equity()
    state["pair"] = pair(price=2.1)  # +110%: продаю половину
    ev1 = run(sn.step())
    assert sn.st["open"][MINT]["half"] and any("половину" in e["text"] for e in ev1)
    state["pair"] = pair(price=1.6)  # откат > 20% от максимума — закрываю остаток
    ev2 = run(sn.step())
    assert MINT not in sn.st["open"] and any("закрыт" in e["text"] for e in ev2)
    c = sn.st["closed"][-1]
    assert c["pct"] > 50 and sn.equity() > cash0 and sn.st["srcs"]["smart"][0] == 1
    assert not sn.passed("smart")  # одной сделки мало для экзамена
    sn.st["srcs"]["smart"] = [8, 80.0, 5]
    assert sn.passed("smart")
    sn.st["srcs"]["smart"] = [8, 80.0, 2]  # в плюс только 2 из 8 — не сдал
    assert not sn.passed("smart")


def test_threshold_only_goes_up(bot_env):
    b, _ = bot_env
    sn = b.sniper
    sn.st["bands"]["65"] = [snm.BAND_N, -30.0, 4]
    note = sn._learn(time.time())
    assert sn.st["min_score"] == 75 and "поднимаю" in note
    sn.st["bands"]["75"] = [snm.BAND_N, 45.0, 9]  # в плюсе — порог не трогаем
    assert sn._learn(time.time()) is None and sn.st["min_score"] == 75


def test_news_to_token_queue(bot_env):
    b, _ = bot_env
    sn = b.sniper
    calls = []

    async def search(q):
        calls.append(q)
        return [pair(liq=300_000), pair(mint=COPY, liq=8_000)]

    b.dex.search = search
    b.news.known = lambda: {"BONK"}
    ev = {"title": "Binance Alpha adds $WIF, BONK rallies", "cat": "listing_major", "old": False}
    run(sn.process_news([ev]))
    assert calls[0] == "WIF" and sn.st["queue"][0]["mint"] == MINT and sn.st["queue"][0]["src"] == ["news"]
    assert sn.wake.is_set()
    n = len(calls)
    run(sn.process_news([ev]))  # тот же тикер в течение 6 часов не ищем снова
    assert len(calls) == n
    run(sn.process_news([{"title": "$PEPE exploit drains pool", "cat": "hack", "old": False}]))
    assert len(calls) == n  # плохие новости не покупаем


def test_news_name_only_needs_ai(bot_env):
    b, _ = bot_env
    wire(b)
    sn = b.sniper
    sn.st["queue"] = [{"mint": MINT, "symbol": "WIF", "src": ["news"], "f": {}, "at": time.time(),
                       "news": "Popcat goes viral", "who": "", "kind": "name"}]
    run(sn.step())
    assert not sn.st["open"] and "ИИ не ответил" in sn.st["skips"][-1]["why"]


# --- реал: только после экзамена и включения ------------------------------------------------------------------

class FakeMeme:
    """Кошелёк бота: покупки/продажи записываются, сеть не нужна."""

    def __init__(self, real):
        self.real = real
        self.bought = []

    async def buy(self, mint, usd, **kw):
        self.bought.append((mint, usd))
        self.real.st["positions"][mint] = {"usd_in": usd}
        return {"text": "ok"}

    async def sell(self, mint, why, now=None):
        self.real.st["positions"].pop(mint, None)
        self.real.st["closed"].append({"mint": mint, "pnl_usd": -0.6, "closed": time.time() + 1})
        return {"text": "sold", "buttons": []}


def test_real_only_after_exam_and_streak_returns_to_demo(bot_env, monkeypatch):
    b, _ = bot_env
    state = wire(b)
    sn = b.sniper
    fake = FakeMeme(b.meme)
    monkeypatch.setattr(type(b.meme), "configured", property(lambda self: True))
    monkeypatch.setattr(b.meme, "buy", fake.buy)
    monkeypatch.setattr(b.meme, "sell", fake.sell)
    sn.st["real"] = True
    offer(b)
    run(sn.step())
    assert not fake.bought and not sn.st["open"][MINT]["live"]  # источник не сдал экзамен → демо
    sn.st["open"].clear()
    sn.st["seen"].clear()
    sn.st["srcs"]["smart"] = [10, 90.0, 6]
    for i, m in enumerate((MINT, COPY)):
        state["pair"] = pair(mint=m)
        offer(b, mint=m)
        run(sn.step())
        assert fake.bought[-1] == (m, 2.0) and sn.st["open"][m]["live"], i
        state["pair"] = pair(mint=m, price=0.7)  # стоп
        run(sn.step())
        assert m not in sn.st["open"]
    assert not sn.st["real"] and "подряд" in sn.st["reverted"]


def test_stop_command_returns_to_demo(bot_env):
    b, _ = bot_env
    b.sniper.st["real"] = True
    run(b.trader.panic())
    assert not b.sniper.st["real"] and "/stop" in b.sniper.st["reverted"]


# --- Telegram, /demos, /doctor --------------------------------------------------------------------------------

def test_sniper_command_and_buttons(bot_env):
    b, session = bot_env
    sn = b.sniper

    async def flow():
        await send(b, "/sniper")
        text = session.sent[-1][1]
        assert "Снайпер мемкоинов" in text and "только демо" in text
        assert "sn:real" in buttons(session.markups[-1])
        await send(b, "/sniper real")
        assert "Реальные сделки снайпера" in session.sent[-1][1] and not sn.st["real"]
        await press(b, "sn:realyes")
        assert sn.st["real"]
        await press(b, "sn:demo")
        assert not sn.st["real"]
        await send(b, "/sniper size 3")
        assert sn.st["real_usd"] == 3
        await send(b, "/sniper size 999")
        assert sn.st["real_usd"] == snm.REAL_MAX_USD
        await send(b, "/sniper off")
        assert not sn.st["on"]
        await press(b, "sn:on")
        assert sn.st["on"]
        await send(b, "/sniper real", user=222)  # чужой
        await press(b, "sn:realyes", user=222)
        assert not sn.st["real"]

    run(flow())


def test_demos_row_doctor_and_state_restore(bot_env):
    b, _ = bot_env
    from bot import demo_report
    from bot.copytrade import new_state
    from bot.doctor import _automat_checks
    assert "sniper" in new_state()
    row = next(r for r in demo_report.rows(b) if r["id"] == "sniper")
    assert row["on"] and "ждёт" in row["why"]
    checks = [c for c in _automat_checks(b, time.time()) if "Снайпер" in c.title]
    assert checks and "демо-счёт" in checks[0].text
    b.sniper.st["on"] = False
    assert any("снайпер" in x for x in demo_report.enable_all(b)) and b.sniper.st["on"]
    assert not b.sniper.st["real"]
    assert "/sniper" in b.sniper.short_line()
