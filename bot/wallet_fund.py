"""💸 Кошелёк «Бот» ⇄ биржи (v71): пополнить кошелёк мемкоинов с Bybit/BingX без своего SOL и вернуть деньги обратно.

* **Биржа → «Бот».** Нет SOL — не страшно: бот сам покупает SOL на бирже за твои USDT и выводит в сети Solana
  на адрес кошелька «Бот». Адрес бот вычисляет из SOLANA_TRADER_KEY — вписать другой адрес нельзя ни командой,
  ни через ИИ. Перед выводом — тот же анализ, что у переводов между биржами: право вывода у ключа, открыт ли вывод
  SOL, комиссия, минимум, лимиты ($30 за раз / $100 в сутки — общие с /transfer), адресная книга Bybit.
* **«Бот» → биржа.** Бот подписывает обычный перевод SOL ключом кошелька на твой адрес пополнения биржи, который
  берёт через API биржи. Если есть открытые мемкоин-позиции — оставляет запас SOL на комиссии продажи.
* **🤖 Автопополнение** (по желанию, выключено, пока не включишь): реальная мемкоин-торговля включена, а на «Боте»
  меньше $3 → бот докидывает до $10, не чаще раза в сутки и не при стопе 🛡 щита капитала.
* **Щит капитала** не принимает уход денег на кошелёк за убыток: дошедший перевод вычитается из «вложено»,
  вернувшиеся деньги — прибавляются (не считаются прибылью).
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import math
import secrets
import time
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .solkey import transfer_tx
from .trading import TradeError, human_error

if TYPE_CHECKING:
    from .telegram_bot import ArbitrageBot
    from .transfers import TransferPlan

log = logging.getLogger(__name__)

WALLET = "wallet"
WALLET_NAME = "кошелёк «Бот»"
SOL = "SOL"
LAMPORTS = 1_000_000_000
TX_FEE_LAMPORTS = 5_000          # базовая комиссия сети Solana за одну подпись
RENT_MIN_LAMPORTS = 890_880      # на счёте должно остаться 0 или не меньше этого (иначе сеть отклонит)
MIN_BUY_USD = 5.5                # минимальный ордер Bybit/BingX ~$5 + запас
BUY_PAD = 1.02                   # +2% на комиссию покупки и движение цены
AMOUNTS = (5, 10, 20)
AUTO_EVERY_SEC = 24 * 3600
SIG_LOST_SEC = 180
SETTLE_SEC = 1.5                 # подождать после покупки SOL: биржа зачисляет купленное не мгновенно               # транзакция не появилась в сети за 3 мин — считаем, что не прошла


def _sol_net(cur: dict) -> dict | None:
    return (cur.get("nets") or {}).get(SOL)


class WalletFund:
    def __init__(self, b: ArbitrageBot) -> None:
        self.b = b

    @property
    def tf(self):
        return self.b.transfers

    @property
    def mt(self):
        return self.b.meme

    def in_flight(self) -> bool:
        return any(it.get("status") in ("sent", "out") and WALLET in (it.get("src"), it.get("dst"))
                   for it in self.tf.st["items"])

    def reserve_lamports(self) -> int:
        """Открытые мемкоин-позиции — оставить SOL на комиссии их продажи."""
        return int(float(self.mt.st["reserve_sol"]) * LAMPORTS) if self.mt.st["positions"] else 0

    def _base_checks(self, plan: TransferPlan, ex_name: str, role: str) -> bool:
        t = self.b.trader
        if not self.mt.configured:
            plan.add("bad", "кошелёк «Бот» не подключён — /meme → «❔ Как подключить кошелёк»"
                     + (f" ({self.mt.key_error})" if self.mt.key_error else ""))
        if ex_name not in t.creds:
            plan.add("bad", f"{self.tf.name(ex_name)} ({role}): нет API-ключа — /keys")
        elif t.key_status.get(ex_name, "ok") != "ok":
            plan.add("bad", f"{self.tf.name(ex_name)} ({role}): ключ не работает — {t.key_status[ex_name]}")
        return not any(s == "bad" for s, _ in plan.checks)

    # --- биржа → кошелёк ----------------------------------------------------------------------------

    async def analyze_to_wallet(self, src: str, usd: float, source: str = "manual",
                                force: bool = False) -> TransferPlan:
        from .transfers import AUTO_FEE_PCT, MAX_FEE_PCT, TransferPlan, floor_step, fmt, mask

        tf, t = self.tf, self.b.trader
        plan = TransferPlan(secrets.token_hex(4), SOL, 0.0, src, WALLET, source=source, kind="to_wallet",
                            target_usd=float(usd))
        if not self._base_checks(plan, src, "откуда"):
            return plan
        await tf.key_checks(plan, src, force)
        try:
            cur = await tf.currency(src, SOL, force)
        except Exception as e:
            plan.add("bad", f"биржа не отдала статус SOL: {human_error(e)}")
            return plan
        net = _sol_net(cur)
        if not cur.get("found") or net is None:
            plan.add("bad", f"{tf.name(src)} не выводит SOL в сети Solana")
            return plan
        if cur.get("withdraw") is False or net.get("withdraw") is False or net.get("active") is False:
            plan.add("bad", f"вывод SOL с {tf.name(src)} сейчас закрыт самой биржей (техработы сети) — попробуй позже")
            return plan
        plan.network, plan.src_net = SOL, net["key"]
        plan.fee = float(net["fee"]) if net.get("fee") is not None else None
        fee = plan.fee or 0.0
        price = await tf.price_usd(src, SOL)
        if not price:
            plan.add("bad", "не знаю цену SOL — проверю позже")
            return plan
        st = tf.st
        amount = float(usd) / price
        mn = float(net.get("min") or 0)
        if mn and amount < mn:
            if mn * price <= st["max_usd"] + 1e-9:
                plan.add("warn", f"минимум вывода {fmt(mn)} SOL (≈${mn * price:.2f}) — поднял сумму до минимума")
                amount = mn
            else:
                plan.add("bad", f"минимум вывода {fmt(mn)} SOL (≈${mn * price:.2f}) больше лимита ${st['max_usd']:g}")
                return plan
        prec = net.get("precision")
        amount = floor_step(amount + 1e-12, prec) if prec else float(f"{amount:.4f}")
        if mn and amount < mn:  # округление вниз не должно уронить ниже минимума
            amount = mn
        plan.amount = amount
        plan.usd = amount * price
        plan.add("ok", f"вывод SOL с {tf.name(src)} открыт, сеть Solana"
                 + (f" (комиссия {fmt(fee)} SOL ≈ ${fee * price:.2f})" if plan.fee is not None else ""))
        try:
            free_sol = await tf.free_coin(src, SOL)
        except Exception as e:
            plan.add("bad", f"не смог узнать баланс на {tf.name(src)}: {human_error(e)}")
            return plan
        need = amount + fee
        if free_sol + 1e-12 >= need:
            plan.add("ok", f"на {tf.name(src)} уже есть {fmt(free_sol)} SOL — покупать не нужно")
        else:
            buy = max(MIN_BUY_USD, (need - free_sol) * price * BUY_PAD)
            plan.buy_usd = round(math.ceil(buy * 100) / 100, 2)
            quote = self.b.settings.quote
            try:
                usdt = await t.spendable(src, quote)
            except Exception as e:
                plan.add("bad", f"не смог узнать баланс {quote}: {human_error(e)}")
                return plan
            if usdt + 1e-9 < plan.buy_usd:
                plan.add("bad", f"на {tf.name(src)} свободно ${usdt:.2f} {quote}, а на покупку SOL нужно "
                                f"${plan.buy_usd:.2f}")
            else:
                plan.add("ok", f"своего SOL не нужно: куплю SOL на ${plan.buy_usd:.2f} из твоих {quote} "
                               f"(свободно ${usdt:.2f}), лишнее останется на бирже")
        if fee:
            pct = fee / amount * 100
            cap = AUTO_FEE_PCT if source == "auto" else MAX_FEE_PCT
            if pct > cap:
                plan.add("bad", f"комиссия вывода {pct:.1f}% суммы — дороже {cap:g}%, возьми сумму побольше")
        if plan.usd > st["max_usd"] + 1e-9:
            plan.add("bad", f"${plan.usd:.2f} больше лимита ${st['max_usd']:g} за перевод (/transfer limit)")
        elif st["day_sent"] + plan.usd > st["day_usd"] + 1e-9:
            plan.add("bad", f"лимит ${st['day_usd']:g} в сутки: сегодня уже ${st['day_sent']:.2f} (/transfer limit)")
        else:
            plan.add("ok", f"≈${plan.usd:.2f} — в пределах лимитов (${st['max_usd']:g} за раз, ${st['day_usd']:g} в сутки)")
        plan.address = self.mt.address or ""
        plan.add("ok", f"куда: {WALLET_NAME} {mask(plan.address)} — адрес бот берёт из ключа кошелька, другой вписать нельзя")
        if src == "bybit":
            book = None
            try:
                book = await tf.address_book(src, SOL)
            except Exception as e:
                log.info("Адресная книга Bybit: %s", e)
            hint = (f"Bybit выводит через API только на адреса из адресной книги: добавь {plan.address} "
                    "(сеть Solana, монета SOL) в Активы → Вывод → Управление адресами — один раз")
            if book is None:
                plan.add("warn", hint)
            elif not any(str(x.get("address") or "").strip() == plan.address for x in book):
                plan.add("bad", "адреса кошелька нет в адресной книге Bybit. " + hint + ", потом повтори")
            else:
                plan.add("ok", "адрес кошелька есть в адресной книге Bybit")
        if not st["allowed"]:
            plan.add("bad", "переводы ещё не разрешены — /transfer → «🔓 Разрешить переводы»")
        return plan

    async def execute_to_wallet(self, old: TransferPlan, actor: int | None = None) -> dict:
        from .transfers import KEEP_ITEMS, floor_step, is_ip_error, withdraw_error

        tf, t = self.tf, self.b.trader
        plan = await self.analyze_to_wallet(old.src, old.target_usd, source=old.source, force=True)
        if not plan.ok:
            raise TradeError("перед выводом проверил ещё раз — нельзя: "
                             + "; ".join(x for s, x in plan.checks if s == "bad"))
        bought = 0.0
        if plan.buy_usd > 0:
            quote = self.b.settings.quote
            ex = t._ex(plan.src)
            symbol = f"{SOL}/{quote}"
            await t.make_room(plan.src, quote, plan.buy_usd)
            try:
                await ex.create_market_buy_order_with_cost(symbol, t._cost(ex, symbol, plan.buy_usd))
            except Exception as e:
                raise TradeError(f"не смог купить SOL: {human_error(e)}") from None
            bought = plan.buy_usd
            await asyncio.sleep(SETTLE_SEC)
            free_sol = await tf.free_coin(plan.src, SOL)
            fee = plan.fee or 0.0
            if free_sol + 1e-12 < plan.amount + fee:
                cur = await tf.currency(plan.src, SOL)
                net = _sol_net(cur) or {}
                amt = floor_step(max(0.0, free_sol - fee), net.get("precision"))
                if amt <= 0 or (net.get("min") and amt < float(net["min"])):
                    raise TradeError(f"купил SOL на ${bought:.2f}, но для вывода не хватает (свободно "
                                     f"{free_sol:.6g} SOL). SOL остался на {tf.name(plan.src)}, повтори через минуту")
                plan.amount = amt
        ex = tf.wd_ex(plan.src)
        params: dict = {"network": plan.src_net}
        if plan.src == "bybit":
            params["accountType"] = "FUND,UTA"
        try:
            res = await ex.withdraw(SOL, plan.amount, plan.address, params)
        except Exception as e:
            if is_ip_error(e):
                await tf.check_ip()
                tf._wd_info.pop(plan.src, None)
            note = f" (SOL на ${bought:.2f} уже куплен и лежит на бирже)" if bought else ""
            raise TradeError(withdraw_error(plan, e, tf.ip_now) + note) from None
        st = tf.st
        st["day_sent"] = round(st["day_sent"] + (plan.usd or 0), 4)
        item = {"id": str((res or {}).get("id") or ""), "at": time.time(), "coin": SOL, "amount": plan.amount,
                "src": plan.src, "dst": WALLET, "network": SOL, "fee": plan.fee, "usd": plan.usd, "status": "sent",
                "source": plan.source, "by": actor, "txid": None, "bought_usd": bought}
        st["items"].append(item)
        del st["items"][:-KEEP_ITEMS]
        self.b.save_trading()
        return item

    # --- кошелёк → биржа ----------------------------------------------------------------------------

    async def analyze_from_wallet(self, dst: str, amount: float | str = "all", source: str = "manual",
                                  force: bool = False) -> TransferPlan:
        from .transfers import TransferPlan, fmt, mask

        tf = self.tf
        plan = TransferPlan(secrets.token_hex(4), SOL, 0.0, WALLET, dst, source=source, kind="from_wallet")
        if not self._base_checks(plan, dst, "куда"):
            return plan
        try:
            cur = await tf.currency(dst, SOL, force)
        except Exception as e:
            plan.add("bad", f"биржа не отдала статус SOL: {human_error(e)}")
            return plan
        net = _sol_net(cur)
        if not cur.get("found") or net is None:
            plan.add("bad", f"{tf.name(dst)} не принимает SOL в сети Solana")
            return plan
        if cur.get("deposit") is False or net.get("deposit") is False or net.get("active") is False:
            plan.add("bad", f"ввод SOL на {tf.name(dst)} сейчас закрыт биржей — монеты могут зависнуть, подожди")
            return plan
        plan.add("ok", f"ввод SOL на {tf.name(dst)} открыт, сеть Solana")
        plan.network, plan.dst_net = SOL, net["key"]
        plan.fee = TX_FEE_LAMPORTS / LAMPORTS
        lam = await self.mt.balance(max_age=0 if force else 15)
        if lam is None:
            plan.add("bad", f"не смог узнать баланс кошелька: {self.mt.last_error or 'сеть Solana не ответила'}")
            return plan
        reserve = self.reserve_lamports()
        if isinstance(amount, str):
            send = lam - TX_FEE_LAMPORTS - reserve
        else:
            send = int(round(float(amount) * LAMPORTS))
        left = lam - send - TX_FEE_LAMPORTS
        if send <= 0:
            plan.add("bad", "на кошельке нет свободного SOL для вывода"
                     + (f" (запас {fmt(reserve / LAMPORTS)} SOL — на продажу открытых мемкоинов)" if reserve else ""))
            return plan
        if left < reserve:
            plan.add("bad", f"на кошельке {fmt(lam / LAMPORTS)} SOL: столько не отправить — открыты мемкоины, "
                            f"нужен запас {fmt(reserve / LAMPORTS)} SOL на их продажу")
            return plan
        if 0 < left < RENT_MIN_LAMPORTS:
            plan.add("bad", "останется меньше 0.00089 SOL — сеть Solana так не разрешает. Отправь всё или чуть меньше")
            return plan
        plan.amount = send / LAMPORTS
        plan.add("ok", f"на кошельке {fmt(lam / LAMPORTS)} SOL, отправлю {fmt(plan.amount)} SOL"
                 + (f", оставлю {fmt(left / LAMPORTS)} SOL" if left else "")
                 + (" (запас на продажу открытых мемкоинов)" if reserve else ""))
        price = await tf.price_usd(dst, SOL)
        plan.usd = None if price is None else plan.amount * price
        if plan.usd is not None and plan.usd < 1:
            plan.add("warn", f"≈${plan.usd:.2f} — биржа может не зачислить совсем маленький депозит")
        try:
            plan.address, plan.tag = await tf.deposit_address(dst, SOL, plan.dst_net)
            plan.add("ok", f"адрес пополнения {tf.name(dst)} (бот взял через API биржи): {mask(plan.address)}")
        except Exception as e:
            plan.add("bad", f"{tf.name(dst)} не выдала адрес пополнения SOL: {human_error(e)}")
        if plan.tag:
            plan.add("bad", "биржа требует мемо к адресу — такой перевод сделай вручную в Phantom")
        if not tf.st["allowed"]:
            plan.add("bad", "переводы ещё не разрешены — /transfer → «🔓 Разрешить переводы»")
        return plan

    async def execute_from_wallet(self, old: TransferPlan, actor: int | None = None) -> dict:
        from .transfers import KEEP_ITEMS

        tf, mt = self.tf, self.mt
        async with mt._lock:  # не одновременно со сделками мемкоинов
            plan = await self.analyze_from_wallet(old.dst, old.amount, source=old.source, force=True)
            if not plan.ok:
                raise TradeError("перед отправкой проверил ещё раз — нельзя: "
                                 + "; ".join(x for s, x in plan.checks if s == "bad"))
            lamports = int(round(plan.amount * LAMPORTS))
            try:
                rpc = mt.wallet.rpc
                bh = await rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}])
                tx = transfer_tx(mt.wallet.kp, plan.address, lamports, bh["value"]["blockhash"])
                sig = await rpc.call("sendTransaction", [base64.b64encode(tx).decode(),
                                                         {"encoding": "base64", "preflightCommitment": "confirmed"}])
            except Exception as e:
                raise TradeError(f"сеть Solana не приняла перевод: {human_error(e)}") from None
            mt._balance = (0.0, None)
        st = tf.st
        item = {"id": str(sig or ""), "at": time.time(), "coin": SOL, "amount": plan.amount, "src": WALLET,
                "dst": plan.dst, "network": SOL, "fee": plan.fee, "usd": plan.usd, "status": "out",
                "source": plan.source, "by": actor, "txid": str(sig or "")}
        st["items"].append(item)
        del st["items"][:-KEEP_ITEMS]
        self.b.save_trading()
        return item

    # --- слежение -----------------------------------------------------------------------------------

    async def tx_lost(self, it: dict, now: float) -> bool:
        """Перевод с кошелька: транзакция упала или так и не попала в сеть?"""
        if it.get("confirmed") or not it.get("txid") or not self.mt.configured:
            return False
        res = await self.mt.wallet.rpc.call("getSignatureStatuses", [[it["txid"]], {"searchTransactionHistory": True}])
        val = ((res or {}).get("value") or [None])[0]
        if val is None:
            return now - it["at"] > SIG_LOST_SEC
        if val.get("err"):
            return True
        it["confirmed"] = True
        return False

    def arrived_text(self, it: dict) -> str:
        """Вывод с биржи на кошелёк завершён: учесть в щите и сообщить."""
        from .transfers import fmt

        self.mt._balance = (0.0, None)
        cap = getattr(self.b.trader, "capital", None)
        if cap is not None and it.get("usd"):
            cap.moved(-float(it["usd"]))
        return (f"✅ <b>SOL дошёл на {WALLET_NAME}</b>: {fmt(it['amount'])} SOL с "
                f"{html.escape(self.tf.name(it['src']))}. Можно торговать мемкоинами: /meme, /sniper")

    def returned(self, it: dict) -> None:
        cap = getattr(self.b.trader, "capital", None)
        if cap is not None and it.get("usd"):
            cap.moved(float(it["usd"]))

    # --- 🤖 автопополнение ------------------------------------------------------------------------------

    def real_trading_on(self) -> bool:
        sn = getattr(self.b, "sniper", None)
        return bool(self.mt.on or (sn is not None and sn.st.get("real")))

    async def auto_step(self, now: float | None = None) -> TransferPlan | None:
        now = time.time() if now is None else now
        tf, t = self.tf, self.b.trader
        st = tf.st
        if not (st["allowed"] and st["wallet_auto"]) or not self.mt.configured or not self.real_trading_on():
            return None
        if now - st["wallet_last"] < AUTO_EVERY_SEC or self.in_flight():
            return None
        cap = getattr(t, "capital", None)
        if cap is not None and cap.buy_block(now):
            return None
        lam = await self.mt.balance(max_age=60)
        srcs = [n for n in t.working if n in self.b.scanner.exchanges]
        if lam is None or not srcs:
            return None
        price = await tf.price_usd(srcs[0], SOL)
        if not price:
            return None
        have = lam / LAMPORTS * price
        if have >= st["wallet_low"]:
            return None
        usd = round(min(st["wallet_target"] - have, st["max_usd"]), 2)
        if usd < 1:
            return None
        st["wallet_last"] = now  # даже если не вышло — не долбим биржи
        plan = None
        for src in srcs:
            plan = await self.analyze_to_wallet(src, usd, source="auto")
            if plan.ok:
                break
        if plan is None or not plan.ok:
            log.info("Автопополнение кошелька: нельзя — %s",
                     "; ".join(x for s, x in (plan.checks if plan else []) if s == "bad"))
            return plan
        tf.keep(plan)
        await tf.execute(plan.id)
        return plan

    # --- кнопки -------------------------------------------------------------------------------------

    def panel_lines(self) -> list[str]:
        st = self.tf.st
        if not self.mt.configured:
            return ["", f"💸 <b>{WALLET_NAME}</b> (мемкоины): не подключён — /meme → «❔ Как подключить кошелёк»"]
        from .transfers import mask

        return ["", f"💸 <b>{WALLET_NAME}</b> {mask(self.mt.address or '')} (мемкоины)",
                f"🤖 Автопополнение: {'вкл' if st['wallet_auto'] else 'выкл'} — если меньше ${st['wallet_low']:g}, "
                f"докину до ${st['wallet_target']:g} (раз в сутки, только когда включена реальная торговля мемкоинами)"]

    def to_menu(self) -> tuple[str, InlineKeyboardMarkup | None]:
        t = self.b.trader
        if not self.mt.configured:
            return ("💸 Сначала подключи кошелёк «Бот»: /meme → «❔ Как подключить кошелёк». Свой SOL не нужен — "
                    "его купит бот на бирже."), None
        exs = [n for n in t.creds if n in self.b.scanner.exchanges]
        if not exs:
            return "💸 Нужен API-ключ Bybit или BingX: /keys", None
        rows = [[InlineKeyboardButton(text=f"{self.tf.name(n)} ${a}", callback_data=f"xf:wl:{n}:{a}") for a in AMOUNTS]
                for n in exs]
        text = ("💸 <b>Пополнить кошелёк «Бот» с биржи</b>\n"
                "Выбери биржу и сумму. Если SOL на бирже нет — бот сам купит его за USDT и выведет в сети Solana. "
                "Перед выводом покажу проверку и спрошу подтверждение.\n"
                "Своя сумма: <code>/transfer wallet 15 bybit</code>")
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def from_menu(self) -> tuple[str, InlineKeyboardMarkup | None]:
        t = self.b.trader
        if not self.mt.configured:
            return "🏦 Кошелёк «Бот» не подключён — /meme → «❔ Как подключить кошелёк»", None
        exs = [n for n in t.creds if n in self.b.scanner.exchanges]
        if not exs:
            return "🏦 Нужен API-ключ Bybit или BingX: /keys", None
        rows = [[InlineKeyboardButton(text=f"Весь свободный SOL → {self.tf.name(n)}", callback_data=f"xf:wb:{n}")]
                for n in exs]
        text = ("🏦 <b>Вернуть деньги с кошелька «Бот» на биржу</b>\n"
                "Бот отправит SOL на твой адрес пополнения (берёт его через API биржи). Мемкоины сначала продай в /meme — "
                "уходит только SOL. Если позиции открыты, оставлю запас на их продажу.\n"
                "Часть: <code>/transfer home bybit 0.05</code> (в SOL)")
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
