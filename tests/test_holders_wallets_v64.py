"""v64: 🕵️ разбор холдеров мемкоина (связанные кошельки, дев, бандлы) и 🔥 слежка за кошельками с большим плюсом."""

import asyncio
import time

from aiohttp import web
from aiohttp.test_utils import TestServer

import bot.sniper as snm
from bot.copytrade import MAX_ACTIVE, RECHECK_SEC, CopyTrader, analyze_history
from bot.dex import DexClient, parse_rug
from bot.holders import analyze, blocks, lines, minus
from tests.test_copytrade import FakeDex, FakeRpc

MINT = "Mint111111111111111111111111111111111111111"
DEV = "Dev1111111111111111111111111111111111111111"
POOLV = "Vau1t11111111111111111111111111111111111111"
AMM = "AmmOwner11111111111111111111111111111111111"
SUPPLY = 1_000_000_000


B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def addr(i: int) -> str:
    return ("Ho1der" + B58[i // 58] + B58[i % 58]).ljust(44, "1")


def holder(owner, pct, amount=None, insider=False, address=None):
    return {"owner": owner, "address": address or owner[:40] + "Acct", "pct": pct, "insider": insider,
            "uiAmount": amount if amount is not None else pct * 1e7, "amount": 0}


def report(**kw):
    d = {"mint": MINT, "score_normalised": 20, "risks": [], "token": {"supply": SUPPLY, "decimals": 6},
         "creator": DEV, "creatorBalance": 0, "creatorTokens": [], "totalHolders": 900,
         "knownAccounts": {AMM: {"name": "Pump AMM", "type": "AMM"}},
         "markets": [{"liquidityA": POOLV, "lp": {"lpLockedPct": 100, "baseUSD": 40_000, "quoteUSD": 40_000}}],
         "topHolders": [holder(AMM, 30.0), holder("x" * 44, 5.0, address=POOLV)]
         + [holder(addr(i), 3.0 - i * 0.2) for i in range(8)],
         "insiderNetworks": None, "graphInsidersDetected": 0}
    d.update(kw)
    return d


def run(coro):
    return asyncio.run(coro)


# --- разбор холдеров --------------------------------------------------------------------------------------------

def test_clean_token_has_no_flags_and_gives_wallet_candidates():
    h = analyze(report())
    assert h["top10x"] < 0.2  # пул (AMM и хранилище пула) не считается китом
    assert h["dev"] == 0 and h["cluster"] == 0 and h["insider_top"] == 0 and h["twins"] < 3 and h["serial"] == 0
    assert blocks(h) == [] and minus(h) == []
    assert h["owners"][0] == addr(0) and AMM not in h["owners"] and len(h["owners"]) == 8
    rug = parse_rug(report())
    assert rug["lp_locked"] == 100 and not rug["risks"] and rug["holders"]["owners"]
    assert any("связанных кошельков нет" in x for x in lines(h))


def test_dev_buying_through_linked_wallets_is_blocked():
    tops = report()["topHolders"][:2] + [holder(DEV, 12.0)] + [holder(addr(i), 6.0, amount=6e7, insider=True)
                                                                for i in range(4)]
    data = report(topHolders=tops, creatorBalance=0.12 * SUPPLY,
                  insiderNetworks=[{"id": "n1", "size": 9, "activeAccounts": 7, "type": "transfer",
                                    "tokenAmount": 0.5 * SUPPLY, "currentHolding": 0.31 * SUPPLY}],
                  creatorTokens=[{"mint": f"Old{i}"} for i in range(12)] + [{"mint": MINT}])
    h = analyze(data)
    keys = {k for k, _ in blocks(h)}
    assert {"cluster", "insider_top", "dev_hold", "twins", "serial"} <= keys
    assert h["cluster"] == 0.31 and h["cluster_n"] == 7 and h["serial"] == 12 and h["twins"] == 4
    assert DEV not in h["owners"] and not any(o == addr(0) for o in h["owners"])  # дев и инсайдеры — не кандидаты
    rug = parse_rug(data)
    assert sum(r["level"] == "danger" and r["name"].startswith("🕵️") for r in rug["risks"]) >= 5
    assert any("связанные кошельки (7 шт.) держат 31%" in r["name"] for r in rug["risks"])


def test_sniper_blocks_on_holders_and_never_adds_points():
    chain = {"ok": True, "mint_ok": True, "freeze_ok": True, "danger": []}
    base = {"liq": 30_000, "bs": 1.0, "age_h": 3, "chg5m": 1, "chg1h": 10, "top10": 0.25, "dev": 0.08,
            "insider": 0.02, "bundler": 0.02, "snipers": 0.02, "rug": 0.05, "holders": 300}
    plain = snm.assess(base, chain, -0.01)
    clean = snm.assess({**base, "cluster": 0.0, "insider_top": 0.0, "dev_rc": 0.0, "twins": 0, "serial": 0}, chain,
                       -0.01)
    assert plain["score"] < 90 and clean["score"] == plain["score"] and clean["ok"]  # чистые холдеры не дают лишних баллов
    soft = snm.assess({**base, "cluster": 0.1, "serial": 4}, chain, -0.01)
    assert soft["score"] == plain["score"] - 14 and any("связанные" in m for m in soft["minus"])
    bad = snm.assess({**base, "cluster": 0.25, "cluster_n": 6}, chain, -0.01)
    assert not bad["ok"] and "cluster" in bad["blocks"] and "семья" in snm.BLOCK_TEXT["cluster"]


def test_rugcheck_full_report_cached_small_and_summary_fallback():
    hits = {"report": 0, "summary": 0}

    async def full(req):
        hits["report"] += 1
        if req.match_info["mint"] == MINT:
            return web.json_response(report())
        return web.json_response({}, status=404)

    async def summary(req):
        hits["summary"] += 1
        return web.json_response({"score_normalised": 40, "risks": [], "lpLockedPct": 50})

    async def main():
        app = web.Application()
        app.router.add_get("/rug/v1/tokens/{mint}/report", full)
        app.router.add_get("/rug/v1/tokens/{mint}/report/summary", summary)
        server = TestServer(app)
        await server.start_server()
        base = str(server.make_url("")).rstrip("/")
        c = DexClient(base, base + "/rug/v1")
        try:
            r = await c.rugcheck(MINT)
            assert r["score"] == 20 and r["holders"]["owners"] and r["lp_locked"] == 100
            assert await c.rugcheck(MINT) is r and hits["report"] == 1  # выжимка из кэша, без запроса
            assert not any("/report" in k for k in c._cache)  # большой отчёт целиком не храним
            other = "Zther11111111111111111111111111111111111111"
            r2 = await c.rugcheck(other)
            assert r2["score"] == 40 and r2["holders"] is None and hits["summary"] == 1
        finally:
            await c.close()
            await server.close()

    run(main())


# --- кошельки с большим плюсом ------------------------------------------------------------------------------------

def swaps(rets, now, per_mint_sol=0.1):
    out = []
    for i, r in enumerate(rets):
        out.append({"ts": now - 7200 + i * 600, "mint": f"M{i}", "side": "buy", "sol": per_mint_sol, "amount": 100.0})
        out.append({"ts": now - 7000 + i * 600, "mint": f"M{i}", "side": "sell", "sol": per_mint_sol * (1 + r / 100),
                    "amount": 100.0})
    return out


def test_history_counts_profit_percent_and_marks_hot():
    now = time.time()
    hot = analyze_history(swaps([80, 40, 25, -10], now), now)
    assert hot["grade"] == "good" and hot["hot"] and hot["roi"] == 33.8 and "🔥" in hot["grade_text"]
    mild = analyze_history(swaps([5, 3, -2], now), now)
    assert mild["grade"] == "good" and not mild["hot"] and mild["roi"] == 2.0


def make_ct(now):
    ct = CopyTrader(FakeDex(), FakeRpc())
    ct.st["on"] = True
    hists = {}

    async def fake_analyze(address, now_=None):
        return hists.get(address) or analyze_history([], now)

    ct.analyze = fake_analyze
    return ct, hists


def test_holders_become_candidates_and_hot_wallet_replaces_weakest():
    now = time.time()
    ct, hists = make_ct(now)
    for i in range(MAX_ACTIVE):  # мест нет: все заняты авто-кошельками без ⭐
        w = ct._new_wallet(f"w{i}", "auto", now)
        w["hist"], w["hist_at"], w["rets"] = analyze_history(swaps([5, 3, -2], now), now), now, [1.0 - i]
        ct.st["wallets"][addr(50 + i)] = w
    hot_addr, meh_addr = addr(1), addr(2)
    hists[hot_addr] = analyze_history(swaps([80, 40, 25, -10], now), now)
    hists[meh_addr] = analyze_history(swaps([5, 3, -2], now), now)
    assert ct.note_holders([meh_addr, hot_addr, "bad"], "CAT", now) == 2
    assert ct.note_holders([hot_addr], "CAT", now) == 0  # тот же токен — второй раз не считаем
    ct.note_holders([hot_addr], "DOG", now)  # холдер второго хорошего токена — выше в очереди
    assert ct.st["candidates"][hot_addr]["seen"] == 2 and ct.st["candidates"][hot_addr]["holder"]
    report = run(ct.discover(now, force=True))
    assert hot_addr in ct.st["wallets"] and "холдер" in ct.st["wallets"][hot_addr]["name"]
    assert meh_addr not in ct.st["wallets"] and meh_addr in ct.st["candidates"]  # обычный плюс — ждёт места
    gone = addr(50 + MAX_ACTIVE - 1)  # худшие копии — уступил место
    assert gone not in ct.st["wallets"] and gone in ct.st["graveyard"]
    assert any("уступил место" in r for r in report) and any("🔥" in x["text"] for x in ct.st["lessons"])
    assert len(ct.active()) == MAX_ACTIVE


def test_daily_recheck_drops_wallet_that_went_negative():
    now = time.time()
    ct, hists = make_ct(now)
    a = addr(7)
    w = ct._new_wallet("старый", "auto", now - RECHECK_SEC - 10)
    w["hist"] = analyze_history(swaps([30, 20, 10], now), now)
    ct.st["wallets"][a] = w
    hists[a] = analyze_history(swaps([-30, -20, 5], now), now)
    report = run(ct.discover(now, force=True))
    assert a not in ct.st["wallets"] and a in ct.st["graveyard"] and any("🧹" in r for r in report)


def test_exit_when_linked_wallets_start_dumping():
    from types import SimpleNamespace

    cur = {"cluster": 0.30, "dev": None}

    async def token_check(mint, now):
        return None  # без GMGN

    async def rug_safe(mint):
        return {"holders": {"cluster": cur["cluster"], "dev": cur["dev"]}}

    fake = SimpleNamespace(b=SimpleNamespace(pulse=SimpleNamespace(token_check=token_check),
                                             dex=SimpleNamespace(rug_safe=rug_safe)))
    now = time.time()
    pos = {"mint": MINT, "dev0": None, "cl0": 0.30, "dev_at": now - 10_000}
    assert run(snm.Sniper._dev_check(fake, pos, now)) is None
    cur["cluster"] = 0.12
    pos["dev_at"] = now - 10_000
    why = run(snm.Sniper._dev_check(fake, pos, now))
    assert why and "связанные кошельки сбрасывают: держали 30%, стало 12%" in why
    pos2 = {"mint": MINT, "dev0": 0.08, "cl0": None, "dev_at": now - 10_000}  # дев без GMGN — по RugCheck
    cur["dev"] = 0.02
    assert "разработчик продаёт" in run(snm.Sniper._dev_check(fake, pos2, now))
