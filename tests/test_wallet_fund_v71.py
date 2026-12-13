"""v71: 💸 кошелёк «Бот» ⇄ биржи — пополнение без своего SOL (бот покупает SOL на бирже), возврат, автопополнение."""

from __future__ import annotations

import asyncio
import base64
import time

import pytest

from bot import wallet_fund
from bot.memetrade import MemeWallet
from bot.solkey import Keypair, b58decode, b58encode
from bot.wallet_fund import LAMPORTS, WALLET
from tests.test_ai_flow import buttons, press
from tests.test_telegram_flow import send
from tests.test_transfers_v42 import BYBIT_ADDR, setup

wallet_fund.SETTLE_SEC = 0
KP = Keypair(bytes(range(1, 33)))
BINGX_SOL = b58encode(bytes([7] * 32))


class Rpc:
    def __init__(self, lamports=0):
        self.lamports = lamports
        self.sent: list[bytes] = []
        self.status = {"err": None, "confirmationStatus": "confirmed"}

    async def call(self, method, params):
        if method == "getBalance":
            return {"value": self.lamports}
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": "4uQeVj5tqViQh7yWWGStvkEG1Zmhx6uasJtWCJziofM"}}
        if method == "sendTransaction":
            tx = base64.b64decode(params[0])
            self.sent.append(tx)
            return "SiGnAtUrE1"
        if method == "getSignatureStatuses":
            return {"value": [self.status]}
        raise AssertionError(method)


def wallet_setup(b, usdt=50.0, sol=0.0, book=True, lamports=0):
    bybit, bingx = setup(b, bybit_bal={"USDT": usdt, "SOL": sol}, bingx_bal={"USDT": 3.0})
    bingx.address = BINGX_SOL
    for ex in (bybit, bingx):
        ex.nets["SOL"]["nets"]["SOL"]["fee"] = 0.001  # ≈$0.15
    rpc = Rpc(lamports)
    b.meme.wallet = MemeWallet(KP, rpc, None)
    b.meme._balance = (0.0, None)

    async def query_address(params=None):
        rows = [{"coin": "SOL", "chain": "SOL", "address": KP.address}] if book else []
        return {"result": {"rows": rows if (params or {}).get("coin") != "baseCoin" else []}}

    bybit.privateGetV5AssetWithdrawQueryAddress = query_address
    return bybit, bingx, rpc


def bad(plan):
    return [t for s, t in plan.checks if s == "bad"]


def test_no_sol_needed_bot_buys_sol_then_withdraws_to_own_wallet(bot_env):
    b, session = bot_env
    bybit, _, _ = wallet_setup(b, usdt=50.0, sol=0.0)

    async def run():
        await send(b, "/transfer wallet 10 bybit")
        text = session.sent[-1][1]
        assert "Пополнение кошелька «Бот»" in text and "своего SOL не нужно: куплю SOL" in text, text
        assert "адрес кошелька есть в адресной книге Bybit" in text
        go = next(x for x in buttons(session.markups[-1]) if x.startswith("xf:go:"))
        await press(b, go)
        assert bybit.created and bybit.created[0][0] == "buy_cost" and bybit.created[0][1] == "SOL/USDT"
        assert bybit.created[0][2] >= 5.5  # минимальный ордер биржи
        code, amount, addr, params = bybit.withdrawn[0]
        assert (code, addr, params["network"]) == ("SOL", KP.address, "SOL") and amount == pytest.approx(10 / 150, rel=0.01)
        assert "Отправлено" in session.sent[-1][1] and "купил SOL" in session.sent[-1][1]
        assert b.transfers.st["day_sent"] == pytest.approx(10, rel=0.02)
        # биржа отправила → кошелёк пополнен, щит не считает это убытком
        b.trader.capital.st.update(base=100.0, peak=100.0, eq=100.0, marks=[[time.time(), 100.0]])
        bybit.withdrawals[0].update(status="ok", txid="sig")
        msgs = await b.transfers.track()
        assert len(msgs) == 1 and "SOL дошёл на кошелёк «Бот»" in msgs[0]
        assert b.transfers.st["items"][-1]["status"] == "done"
        assert b.trader.capital.st["base"] == pytest.approx(90, rel=0.02)

    asyncio.run(run())


def test_wallet_address_is_never_user_supplied_and_book_is_enforced(bot_env):
    b, _ = bot_env
    wallet_setup(b, book=False)
    plan = asyncio.run(b.transfers.wallet.analyze_to_wallet("bybit", 10))
    assert plan.address == KP.address
    assert any("адресной книге Bybit" in x and KP.address in x for x in bad(plan))
    # без разрешения переводов и без денег — нельзя
    wallet_setup(b, usdt=2.0)
    b.transfers.st["allowed"] = False
    plan = asyncio.run(b.transfers.wallet.analyze_to_wallet("bybit", 10))
    reasons = " ".join(bad(plan))
    assert "не разрешены" in reasons and "свободно $2.00" in reasons
    # больше лимита за раз
    wallet_setup(b)
    plan = asyncio.run(b.transfers.wallet.analyze_to_wallet("bybit", 40))
    assert any("больше лимита" in x for x in bad(plan))
    # кошелёк не подключён
    b.meme.wallet = None
    plan = asyncio.run(b.transfers.wallet.analyze_to_wallet("bybit", 10))
    assert any("не подключён" in x for x in bad(plan))


def test_existing_sol_is_used_without_buying(bot_env):
    b, _ = bot_env
    bybit, _, _ = wallet_setup(b, usdt=0.0, sol=1.0)
    plan = asyncio.run(b.transfers.wallet.analyze_to_wallet("bybit", 10))
    assert plan.ok and plan.buy_usd == 0
    b.transfers.keep(plan)
    asyncio.run(b.transfers.execute(plan.id))
    assert not bybit.created and bybit.withdrawn[0][2] == KP.address


def test_return_sol_to_exchange_signs_plain_transfer_and_tracks_deposit(bot_env):
    b, session = bot_env
    _, bingx, rpc = wallet_setup(b, lamports=int(0.2 * LAMPORTS))

    async def run():
        await press(b, "xf:wb")
        assert "xf:wb:bingx" in buttons(session.markups[-1])
        await press(b, "xf:wb:bingx")
        text = session.sent[-1][1]
        assert "Кошелёк «Бот» → BingX" in text and "через API биржи" in text, text
        go = next(x for x in buttons(session.markups[-1]) if x.startswith("xf:go:"))
        await press(b, go)
        tx = rpc.sent[0]
        msg = tx[65:]
        keys = [msg[4 + 32 * i: 36 + 32 * i] for i in range(3)]
        assert keys[0] == KP.public and keys[1] == b58decode(BINGX_SOL) and keys[2] == bytes(32)
        lamports = int.from_bytes(msg[-8:], "little")
        assert lamports == int(0.2 * LAMPORTS) - 5_000  # всё, кроме комиссии сети
        item = b.transfers.st["items"][-1]
        assert item["src"] == WALLET and item["status"] == "out"
        bingx.deposits.append({"status": "ok", "amount": item["amount"]})
        msgs = await b.transfers.track()
        assert msgs and "Перевод дошёл" in msgs[0]

    asyncio.run(run())


def test_return_keeps_reserve_for_open_memecoins_and_lost_tx_reported(bot_env):
    b, _ = bot_env
    _, _, rpc = wallet_setup(b, lamports=int(0.05 * LAMPORTS))
    b.meme.st["positions"]["MiNt"] = {"symbol": "PEPE", "usd_in": 2}
    plan = asyncio.run(b.transfers.wallet.analyze_from_wallet("bingx", "all"))
    assert plan.ok and plan.amount == pytest.approx(0.04 - 0.000005)
    plan = asyncio.run(b.transfers.wallet.analyze_from_wallet("bingx", 0.045))
    assert any("нужен запас" in x for x in bad(plan))
    b.meme.st["positions"].clear()
    plan = asyncio.run(b.transfers.wallet.analyze_from_wallet("bingx", 0.0495))
    assert any("сеть Solana так не разрешает" in x for x in bad(plan))
    # транзакция упала в сети → честно говорим, что SOL остался на кошельке
    plan = asyncio.run(b.transfers.wallet.analyze_from_wallet("bingx", "all"))
    b.transfers.keep(plan)
    asyncio.run(b.transfers.execute(plan.id))
    rpc.status = {"err": {"InstructionError": [0, "x"]}}
    msgs = asyncio.run(b.transfers.track())
    assert msgs and "SOL остался на кошельке" in msgs[0]


def test_auto_topup_only_when_enabled_low_and_real_trading(bot_env):
    b, _ = bot_env
    bybit, _, rpc = wallet_setup(b, lamports=int(0.01 * LAMPORTS))  # $1.5 на кошельке
    wf = b.transfers.wallet
    assert asyncio.run(wf.auto_step()) is None  # автопополнение выключено по умолчанию
    b.transfers.st["wallet_auto"] = True
    assert asyncio.run(wf.auto_step()) is None  # реальная торговля мемкоинами выключена
    b.meme.st["on"] = True
    plan = asyncio.run(wf.auto_step())
    assert plan is not None and plan.ok and plan.target_usd == pytest.approx(8.5)
    assert bybit.withdrawn and bybit.withdrawn[0][2] == KP.address
    assert asyncio.run(wf.auto_step()) is None  # не чаще раза в сутки и не пока перевод в пути
    rpc.lamports = int(0.1 * LAMPORTS)
    b.meme._balance = (0.0, None)
    b.transfers.st["wallet_last"] = 0
    b.transfers.st["items"].clear()
    assert asyncio.run(wf.auto_step()) is None  # денег на кошельке достаточно


def test_panel_and_meme_buttons(bot_env):
    b, session = bot_env
    wallet_setup(b)

    async def run():
        await send(b, "/transfer")
        kb = buttons(session.markups[-1])
        assert {"xf:wl", "xf:wb", "xf:wauto"} <= set(kb) and "кошелёк «Бот»" in session.sent[-1][1]
        await press(b, "xf:wauto")
        assert b.transfers.st["wallet_auto"]
        await press(b, "xf:wl")
        assert "xf:wl:bybit:10" in buttons(session.markups[-1])
        await press(b, "xf:wl:bybit:10")
        assert "Пополнение кошелька «Бот»" in session.sent[-1][1]
        from bot import meme_ui
        assert {"xf:wl", "xf:wb"} <= set(buttons(meme_ui.keyboard(b)))

    asyncio.run(run())
    assert BYBIT_ADDR  # фикстура переводов подключена
