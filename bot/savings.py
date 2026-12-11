"""💰 Копилка (/savings): свободные USDT на Bybit сами лежат под проценты Bybit Earn и сами возвращаются, когда нужны.

Зачем. Бот большую часть времени ждёт сигнала, и деньги на торговом счёте просто лежат. Bybit платит проценты
за «Гибкие сбережения» (Flexible Savings) — их можно забрать в любую минуту. Копилка:
  1. раз в 10 минут кладёт свободные USDT (кроме запаса, который ты оставил) в Flexible Savings;
  2. перед каждой покупкой (автопилот, спред, сделки по новостям, треугольники, ручные сделки) и перед выводом
     сама забирает из копилки столько, сколько не хватает, — и только потом покупает;
  3. показывает честно: сколько лежит, под какой процент и сколько уже заработано.

Риск: цена USDT не меняется, это не торговля. Остаётся риск самой биржи (как и для денег на торговом счёте) и то,
что процент Bybit плавает. Деньги никуда не уходят из Bybit.

Честно о сумме: проценты небольшие — со $100 под 5% годовых это ~$0.40 в месяц. Но это доход без риска цены
на деньгах, которые иначе лежат без дела. Ключу Bybit нужна галочка «Earn» (если её нет, бот так и скажет).
"""

from __future__ import annotations

import asyncio
import html
import logging
import math
import time
import uuid
from typing import TYPE_CHECKING

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .trading import TradeError, human_error

if TYPE_CHECKING:  # pragma: no cover
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

EX = "bybit"                    # Earn через API есть только у Bybit (у BingX его нет в открытом API)
COIN = "USDT"
CATEGORY = "FlexibleSaving"
ACCOUNT = "UNIFIED"             # кладём с торгового (единого) счёта и туда же возвращаем
STEP_SEC = 10 * 60              # как часто проверяем, есть ли свободные деньги
PRODUCT_TTL = 6 * 3600          # продукт (id, процент, минимум) перечитываем раз в 6 ч
POS_TTL = 60                    # сколько лежит в копилке — кэш на минуту (для расчётов перед покупкой)
MIN_PARK = 1.0                  # меньше $1 не кладём
COOL_SEC = 30 * 60              # деньги понадобились → 30 минут не кладём обратно (не гоняем туда-сюда)
PERM_RETRY_SEC = 6 * 3600       # нет права Earn в ключе → повторяем раз в 6 ч (или сразу после /savings on)
ERR_RETRY_SEC = 30 * 60
REDEEM_WAIT_SEC = 8             # сколько ждём, пока деньги из копилки вернутся на торговый счёт
EVENTS_KEEP = 12
PERM_HELP = ("у ключа Bybit нет права «Earn». Как добавить: Bybit → аватар → API → у ключа «Изменить» → поставь "
             "галочку «Earn» (рядом с «Торговля») → Сохранить. Ключ и секрет не меняются, в Render ничего менять "
             "не нужно — через пару минут нажми «🔄 Обновить»")


def new_state() -> dict:
    return {"on": False, "keep": 0.0, "product": {}, "staked": 0.0, "pos_at": 0.0, "earned": 0.0, "yday": 0.0,
            "parked_total": 0.0, "redeemed_total": 0.0, "cool_until": 0.0, "perm_until": 0.0, "err": "",
            "err_until": 0.0, "last": "", "events": [], "last_step": 0.0}


def floor_to(x: float, digits: int) -> float:
    digits = max(0, min(int(digits), 8))
    k = 10 ** digits
    return math.floor(float(x) * k + 1e-9) / k


def ceil_to(x: float, digits: int) -> float:
    digits = max(0, min(int(digits), 8))
    k = 10 ** digits
    return math.ceil(float(x) * k - 1e-9) / k


def _num(v, default: float = 0.0) -> float:
    try:
        return float(str(v).replace("%", "").strip())
    except (TypeError, ValueError):
        return default


def parse_product(data: dict) -> dict | None:
    """Ответ /v5/earn/product → лучший доступный продукт USDT FlexibleSaving (id, процент, минимум, точность)."""
    best = None
    for p in ((data or {}).get("result") or {}).get("list") or []:
        if str(p.get("coin") or "") != COIN or str(p.get("status") or "Available") != "Available":
            continue
        if str(p.get("category") or CATEGORY) != CATEGORY or not p.get("productId"):
            continue
        prec = p.get("orderPrecisionDigital", p.get("precision"))
        row = {"id": str(p["productId"]), "apr": _num(p.get("estimateApr")), "min": _num(p.get("minStakeAmount")),
               "max": _num(p.get("maxStakeAmount")), "prec": int(_num(prec, 2)) if prec not in (None, "") else 2,
               "redeem_min": _num(p.get("redeemProcessingMinute"))}
        tiers = p.get("tierAprDetails") or []
        if tiers:  # ступени: на первые N долларов процент выше — показываем лучшую ступень отдельно
            try:
                top = max(tiers, key=lambda t: _num(t.get("estimateApr")))
                row["top_apr"], row["top_max"] = _num(top.get("estimateApr")), _num(top.get("max"))
            except (TypeError, ValueError, AttributeError):
                pass
        if best is None or row["apr"] > best["apr"]:
            best = row
    return best


def parse_positions(data: dict) -> tuple[list[dict], float, float, float]:
    """Ответ /v5/earn/position → ([{product, amount}], всего в копилке, заработано всего, вчера)."""
    rows, total, earned, yday = [], 0.0, 0.0, 0.0
    for p in ((data or {}).get("result") or {}).get("list") or []:
        if str(p.get("coin") or COIN) != COIN:
            continue
        amount = _num(p.get("amount"))
        total += amount
        earned += _num(p.get("totalPnl"))
        yday += _num(p.get("yesterdayYield"))
        if amount > 0 and p.get("productId"):
            rows.append({"product": str(p["productId"]), "amount": amount})
    return rows, round(total, 8), round(earned, 8), round(yday, 8)


def is_perm_error(e: BaseException) -> bool:
    text = f"{type(e).__name__} {e}".lower()
    return ("permissiondenied" in text or "10005" in text or "permission denied" in text
            or "no permission" in text or "permission" in text and "earn" in text)


class Savings:
    def __init__(self, b: ArbitrageBot) -> None:
        self.b = b
        self._lock = asyncio.Lock()
        self._positions: list[dict] = []

    # --- состояние --------------------------------------------------------------------------------

    @property
    def st(self) -> dict:
        cs = self.b.copy.st
        st = cs.get("savings")
        if not isinstance(st, dict):
            st = cs["savings"] = {}
        for k, v in new_state().items():
            if k not in st:
                st[k] = type(v)(v) if isinstance(v, (list, dict)) else v
        return st

    def _changed(self) -> None:
        self.b.copy.changes += 1

    def _event(self, text: str, now: float) -> None:
        st = self.st
        st["last"] = text
        st["events"].append([now, text[:200]])
        del st["events"][:-EVENTS_KEEP]
        self._changed()

    @property
    def on(self) -> bool:
        return bool(self.st["on"])

    def problem(self, now: float | None = None) -> str | None:
        """Что мешает копилке работать (None — всё в порядке)."""
        now = time.time() if now is None else now
        t = self.b.trader
        if EX not in t.creds:
            return "нужен ключ Bybit (/keys)"
        if t.key_status.get(EX, "ok") != "ok":
            return f"ключ Bybit не работает: {t.key_status[EX]}"
        if self.st["perm_until"] > now:
            return PERM_HELP
        return None

    def parked(self, name: str, ccy: str) -> float:
        """Сколько этих денег лежит в копилке (по последним данным) — их можно забрать перед покупкой."""
        if name != EX or ccy != COIN:
            return 0.0
        return float(self.st["staked"] or 0)

    # --- биржа ------------------------------------------------------------------------------------

    def _ex(self):
        return self.b.trader._ex(EX)

    async def _product(self, now: float, force: bool = False) -> dict | None:
        st = self.st
        p = st["product"]
        if p and not force and now - float(p.get("at") or 0) < PRODUCT_TTL:
            return p
        ex = self._ex()
        fn = getattr(ex, "publicGetV5EarnProduct", None) or ex.privateGetV5EarnProduct
        row = parse_product(await fn({"category": CATEGORY, "coin": COIN}))
        if row:
            row["at"] = now
            st["product"] = row
            self._changed()
        return row

    async def refresh(self, now: float | None = None, force: bool = False) -> float:
        """Сколько лежит в копилке (и сколько заработано) — с биржи, кэш на минуту."""
        now = time.time() if now is None else now
        st = self.st
        if not force and now - float(st["pos_at"] or 0) < POS_TTL:
            return float(st["staked"])
        rows, total, earned, yday = parse_positions(
            await self._ex().privateGetV5EarnPosition({"category": CATEGORY, "coin": COIN}))
        self._positions = rows
        changed = abs(total - float(st["staked"])) > 1e-9 or abs(earned - float(st["earned"])) > 1e-9
        st["staked"], st["pos_at"] = total, now
        st["earned"] = max(float(st["earned"]), earned) if earned else float(st["earned"])
        st["yday"] = yday
        if changed:
            self._changed()
        return total

    async def _order(self, kind: str, product: str, amount: float, digits: int) -> None:
        amt = floor_to(amount, digits) if kind == "Stake" else ceil_to(amount, digits)
        params = {"category": CATEGORY, "orderType": kind, "accountType": ACCOUNT, "coin": COIN,
                  "amount": f"{amt:.{max(0, min(digits, 8))}f}", "productId": product,
                  "orderLinkId": f"ac{kind[0].lower()}{uuid.uuid4().hex[:24]}"}
        if kind == "Redeem":
            params["toAccountType"] = ACCOUNT
        res = await self._ex().privatePostV5EarnPlaceOrder(params)
        code = str((res or {}).get("retCode", "0"))
        if code not in ("0", ""):
            raise TradeError(f"Bybit Earn: {(res or {}).get('retMsg') or code} (код {code})")

    def _fail(self, e: BaseException, now: float, what: str) -> str:
        st = self.st
        if is_perm_error(e):
            st["perm_until"] = now + PERM_RETRY_SEC
            st["err"] = PERM_HELP
        else:
            st["err"] = f"{what}: {human_error(e)}"
            st["err_until"] = now + ERR_RETRY_SEC
        self._changed()
        log.info("Копилка, %s: %s", what, e)
        return st["err"]

    # --- положить ---------------------------------------------------------------------------------

    def _busy(self) -> str | None:
        """Сейчас деньги могут понадобиться в любую секунду — класть не будем."""
        b = self.b
        if b.trader.pending:
            return "ждёт подтверждения ручная сделка"
        tf = getattr(b, "transfers", None)
        if tf is not None and any(it.get("status") in ("sent", "out") for it in tf.st["items"]):
            return "идёт перевод между биржами"
        return None

    async def step(self, now: float | None = None, force: bool = False) -> str | None:
        """Кладёт свободные USDT в копилку. → текст события (или None, если ничего не делали)."""
        now = time.time() if now is None else now
        st = self.st
        if not st["on"] or self.problem(now):
            return None
        if not force and (now - float(st["last_step"]) < STEP_SEC - 5 or st["cool_until"] > now
                          or st["err_until"] > now):
            return None
        st["last_step"] = now
        if self._busy():
            return None
        async with self._lock:
            try:
                prod = await self._product(now)
                if not prod:
                    st["err"] = "у Bybit сейчас нет доступных «Гибких сбережений» USDT"
                    st["err_until"] = now + ERR_RETRY_SEC
                    return None
                await self.refresh(now, force=True)
                free = await self.b.trader.free(EX, COIN)
            except Exception as e:
                self._fail(e, now, "проверка")
                return None
            reserve = float(st["keep"] or 0)
            if float(prod.get("redeem_min") or 0) > 0:  # Bybit возвращает не сразу — сделку держим наготове
                reserve = max(reserve, float(self.b.trader.trade_cap()))  # размер сделки с учётом щита и ступени
            idle = free - reserve
            amount = floor_to(idle, prod["prec"])
            if prod.get("max"):
                amount = min(amount, max(0.0, prod["max"] - float(st["staked"])))
            if amount < max(MIN_PARK, prod.get("min") or 0):
                if st["err"] and not st["perm_until"] > now:
                    st["err"] = ""
                    self._changed()
                return None
            try:
                await self._order("Stake", prod["id"], amount, prod["prec"])
            except Exception as e:
                self._fail(e, now, "не смог положить")
                return None
            st["err"], st["perm_until"] = "", 0.0
            st["staked"] = round(float(st["staked"]) + amount, 8)
            st["pos_at"] = 0.0
            st["parked_total"] = round(float(st["parked_total"]) + amount, 4)
            text = (f"💰 Копилка: положил ${amount:.2f} под {prod['apr']:.2f}% годовых (Bybit Flexible Savings). "
                    "Понадобятся — заберу сам перед покупкой.")
            self._event(text, now)
            return text

    # --- забрать ----------------------------------------------------------------------------------

    async def make_room(self, name: str, ccy: str, need: float, now: float | None = None) -> float:
        """Перед покупкой/выводом: на торговом счёте меньше need? Забираем недостающее из копилки. → свободно теперь."""
        t = self.b.trader
        free = await t.free(name, ccy)
        if name != EX or ccy != COIN or free >= need - 1e-9 or float(self.st["staked"] or 0) <= 0:
            return free
        if EX not in t.creds or t.key_status.get(EX, "ok") != "ok":
            return free
        now = time.time() if now is None else now
        async with self._lock:
            try:
                staked = await self.refresh(now, force=True)
            except Exception as e:
                log.info("Копилка: не прочитал остаток: %s", e)
                staked = float(self.st["staked"])
            if staked <= 0:
                return free
            prod = self.st["product"] or {}
            digits = int(prod.get("prec", 2))
            want = min(staked, max(need - free, 0) * 1.002 + 0.01)  # +0.2% и цент: на округление и комиссии
            if staked - want < max(MIN_PARK, prod.get("min") or 0) * 0.5:
                want = staked  # крошку не оставляем
            rows = self._positions or ([{"product": prod.get("id"), "amount": staked}] if prod.get("id") else [])
            left = want
            try:
                for row in sorted(rows, key=lambda r: -r["amount"]):
                    if left <= 1e-9:
                        break
                    part = min(left, row["amount"])
                    if part >= row["amount"] - 10 ** -digits:
                        part = row["amount"]
                    await self._order("Redeem", row["product"], part, digits)
                    left -= part
            except Exception as e:
                msg = self._fail(e, now, "не смог забрать")
                raise TradeError(f"деньги лежат в 💰 копилке Bybit, а забрать не вышло: {msg}") from e
            got = want - max(left, 0)
            st = self.st
            st["staked"] = round(max(0.0, staked - got), 8)
            st["pos_at"] = 0.0
            st["cool_until"] = now + COOL_SEC
            st["redeemed_total"] = round(float(st["redeemed_total"]) + got, 4)
            self._event(f"💰 Копилка: забрал ${got:.2f} на торговый счёт — понадобились для сделки", now)
            deadline = time.monotonic() + REDEEM_WAIT_SEC
            while True:  # «Гибкие сбережения» USDT обычно возвращаются сразу; ждём до 8 секунд
                free = await t.free(name, ccy)
                if free >= need - 1e-6 or time.monotonic() >= deadline:
                    return free
                await asyncio.sleep(1.0)

    async def redeem_all(self, now: float | None = None) -> float:
        staked = await self.refresh(now, force=True)
        if staked <= 0:
            return 0.0
        await self.make_room(EX, COIN, await self.b.trader.free(EX, COIN) + staked, now)
        return staked

    async def set_on(self, on: bool, now: float | None = None) -> str:
        now = time.time() if now is None else now
        st = self.st
        st["on"] = bool(on)
        st["perm_until"] = st["err_until"] = 0.0
        st["cool_until"] = 0.0
        self._changed()
        if on:
            why = self.problem(now)
            if why:
                return f"💰 Копилка включена, но пока не может работать: {why}."
            text = await self.step(now, force=True)
            if st["err"]:
                return f"💰 Копилка включена, но: {st['err']}"
            return "💰 Копилка включена." + (f"\n{text}" if text else
                                            " Свободных USDT сверх запаса сейчас нет — положу, когда появятся.")
        try:
            got = await self.redeem_all(now)
        except Exception as e:
            return f"💰 Копилка выключена, но вернуть деньги не вышло: {html.escape(human_error(e))}. Нажми ещё раз позже."
        return "💰 Копилка выключена." + (f" Вернул ${got:.2f} на торговый счёт Bybit." if got else "")

    # --- показ ------------------------------------------------------------------------------------

    def month_usd(self) -> float:
        p = self.st["product"] or {}
        return float(self.st["staked"] or 0) * float(p.get("apr") or 0) / 100 / 12

    def status_dict(self) -> dict:
        st = self.st
        p = st["product"] or {}
        return {"on": bool(st["on"]), "staked": round(float(st["staked"]), 2), "apr": p.get("apr"),
                "earned": round(float(st["earned"]), 4), "yesterday": round(float(st["yday"]), 4),
                "keep": float(st["keep"]), "month_usd": round(self.month_usd(), 4), "problem": self.problem(),
                "error": st["err"], "last": st["last"]}

    def short_line(self) -> str:
        st = self.st
        if not st["on"] and not float(st["staked"] or 0):
            return ""
        p = st["product"] or {}
        if self.problem():
            return "💰 Копилка: ⚠️ не работает — /savings"
        return (f"💰 Копилка: ${float(st['staked']):.2f} под {float(p.get('apr') or 0):.2f}% · заработано "
                f"${float(st['earned']):.4f}")

    def text(self) -> str:
        st = self.st
        p = st["product"] or {}
        lines = ["💰 <b>Копилка — проценты на свободные USDT (Bybit Earn)</b>",
                 f"Статус: {'🟢 включена' if st['on'] else '⏸ выключена'}"]
        why = self.problem()
        if why:
            lines.append(f"⚠️ {html.escape(why)}")
        elif st["err"]:
            lines.append(f"⚠️ {html.escape(st['err'])}")
        lines.append(f"Лежит в копилке: <b>${float(st['staked']):.2f}</b>"
                     + (f" под {float(p['apr']):.2f}% годовых" if p.get("apr") else ""))
        if p.get("top_apr") and p.get("top_max") and float(p["top_apr"]) > float(p.get("apr") or 0):
            lines.append(f"   Bybit даёт {float(p['top_apr']):.2f}% на первые ${float(p['top_max']):g}")
        lines.append(f"Заработано: ${float(st['earned']):.4f}" + (f" (вчера ${float(st['yday']):.4f})" if st["yday"] else "")
                     + (f" · примерно ${self.month_usd():.2f} в месяц при текущем проценте" if st["staked"] else ""))
        lines.append(f"Запас на торговом счёте (не кладу): ${float(st['keep']):g} — изменить: /savings keep 3")
        if st["last"]:
            lines.append(f"Последнее: {html.escape(st['last'])}")
        lines.append("")
        lines.append("Как работает: свободные USDT на Bybit раз в 10 минут кладу в «Гибкие сбережения». Перед "
                     "любой покупкой или выводом забираю, сколько не хватает, — сделки не пропускаются. Цена USDT не "
                     "меняется, деньги не уходят с Bybit. Проценты Bybit начисляет на счёт Funding.")
        lines.append("Честно: со $5–100 это центы в месяц. Зато без риска и на деньгах, которые иначе лежат без дела.")
        return "\n".join(lines)


def keyboard(b: ArbitrageBot) -> InlineKeyboardMarkup:
    sv = b.savings
    rows = [[InlineKeyboardButton(text="⏏ Выключить и вернуть всё" if sv.on else "💰 Включить копилку",
                                  callback_data="sv:off" if sv.on else "sv:on")],
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="sv:show"),
             InlineKeyboardButton(text="💰 Профит-центр", callback_data="pf:show")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def savings_loop(b: ArbitrageBot) -> None:
    await asyncio.sleep(120)
    while True:
        try:
            if b.savings.on:
                before = b.copy.changes
                await b.savings.step()
                if not b.savings.problem() and time.time() - float(b.savings.st["pos_at"] or 0) > 3600:
                    try:
                        await b.savings.refresh(force=True)
                    except Exception as e:
                        log.info("Копилка: остаток: %s", e)
                if b.copy.changes != before:
                    b.save_copy()
        except Exception:
            log.exception("Копилка: цикл")
        b._beats["savings"] = time.time()
        await b.traffic.sleep(STEP_SEC)


def register(b: ArbitrageBot) -> None:
    from .users_ui import is_main_owner

    dp = b.dp

    @dp.message(Command("savings", "копилка", "kopilka", "piggy"))
    async def cmd_savings(message: Message) -> None:
        if not b._allowed(message) or message.from_user is None:
            return
        uid = message.from_user.id
        if not b.is_owner(uid):
            await message.answer("⛔ Копилка доступна только владельцу бота.")
            return
        sv = b.savings
        args = (message.text or "").split()[1:]
        head = args[0].lower() if args else ""
        if head in ("on", "off", "вкл", "выкл"):
            if not is_main_owner(b, uid):
                await message.answer("Включает и выключает копилку только главный владелец.")
                return
            text = await sv.set_on(head in ("on", "вкл"))
            b.save_copy()
            await b._answer(message, text)
        elif head in ("keep", "запас") and len(args) > 1:
            try:
                keep = max(0.0, min(float(args[1].replace(",", ".").replace("$", "")), 100000.0))
            except ValueError:
                await message.answer("Пример: /savings keep 3 — оставлять $3 на торговом счёте")
                return
            sv.st["keep"] = keep
            sv._changed()
            b.save_copy()
            await b._answer(message, f"Готово: на торговом счёте Bybit всегда оставляю ${keep:g}, остальное — в копилку.")
        else:
            try:
                if not sv.problem():
                    await sv.refresh(force=True)
            except Exception as e:
                sv._fail(e, time.time(), "проверка")
        await b._answer(message, sv.text(), keyboard(b))

    @dp.callback_query(F.data.startswith("sv:"))
    async def cb_savings(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not b.is_owner(uid):
            await cb.answer("Только владелец", show_alert=True)
            return
        sv = b.savings
        action = cb.data.split(":")[1]
        chat = cb.message.chat.id if cb.message else uid
        if action in ("on", "off"):
            if not is_main_owner(b, uid):
                await cb.answer("Это меняет только главный владелец", show_alert=True)
                return
            await cb.answer("Секунду…")
            text = await sv.set_on(action == "on")
            b.save_copy()
            await b._send(chat, text)
            await b._send(chat, sv.text(), keyboard(b))
            return
        await cb.answer()
        try:
            if not sv.problem():
                await sv.refresh(force=True)
        except Exception as e:
            sv._fail(e, time.time(), "проверка")
        await b._send(chat, sv.text(), keyboard(b))


__all__ = ["Savings", "register", "savings_loop", "keyboard", "parse_product", "parse_positions", "floor_to"]
