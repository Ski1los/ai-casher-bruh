"""🛡 Щит капитала (/capital): чтобы деньги на бирже не ушли в ноль.

Зачем. У каждого способа заработка свои лимиты (автопилот — $2 убытка в день, спред, новости, треугольники — свои),
но вместе за много дней они могут медленно «съесть» депозит: $2 в день × 50 дней = $100. Щит смотрит на ВЕСЬ
капитал на Bybit + BingX (включая копилку Earn) и решает за всех сразу:

  * **Пол.** Капитал не должен опуститься ниже «пола»: вложено × (1 − риск). При риске 15% со $100 пол $85.
    Опустился до пола — 🔴 стоп: никаких новых покупок ни одним способом, пока владелец сам не нажмёт «Продолжить».
  * **Пол растёт вместе с прибылью.** Половина каждого нового максимума навсегда «запирается»: был пик $130 —
    пол поднимается до $100 (85 + 0.5 × 30), то есть вложенное уже не потерять. Пик $200 — пол $135.
  * **Размер сделок по запасу.** Потрачена половина запаса на риск — 🟡 сделки вдвое меньше. Одна сделка — не больше
    1/5 капитала, дневной убыток — не больше 3% вложенного (и не больше твоих /set лимитов).
  * **Плохой день.** Капитал упал на 5% от максимума за сутки — 🟠 пауза 12 часов (рынок против нас, переждать).
  * **Пополнения не считаются прибылью.** Резкий рост баланса (+10% и $5 за 15 минут) — это пополнение: щит прибавляет
    его к вложенному. Вывел деньги — нажми «Я пополнил/вывел»: пересчитает от текущего баланса.
  * **Переводы между биржами не пугают щит:** пока монеты в пути, он не ставит стоп и не двигает пик.

Работает только для настоящих денег (в тестовом режиме ничего не ограничивает). Проверка — раз в 15 минут вместе
с графиком баланса. Честно: щит не гарантирует прибыль и не спасает от проблем самой биржи; между проверками
открытая позиция может упасть ниже пола — её ведёт свой стоп-лосс. Зато медленно слить всё в ноль бот не даст.
Состояние — в trader.state.capital (сохраняется вместе с торговлей).
"""

from __future__ import annotations

import html
import logging
import time
from typing import TYPE_CHECKING

from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

if TYPE_CHECKING:  # pragma: no cover
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

RISK_DEFAULT = 0.15            # сколько от вложенного можно потерять, прежде чем бот встанет
RISK_CHOICES = (0.10, 0.15, 0.20, 0.25)
LOCK = 0.5                     # какая доля прибыли сверх вложенного «запирается» (пол поднимается)
CAREFUL_ROOM = 0.5             # осталось меньше половины запаса на риск → сделки вдвое меньше
CAREFUL_MULT = 0.5
TRADE_SHARE = 0.2              # одна сделка — не больше 1/5 капитала
DAY_SHARE = 0.03               # убыток за день — не больше 3% вложенного
DROP_24H = 0.05                # −5% от максимума за сутки → пауза
DROP_PAUSE_SEC = 12 * 3600
DAY_SEC = 24 * 3600
MARK_EVERY = 3600              # точки для «за сутки» — раз в час
DEPOSIT_MIN = 5.0              # рост на $5 и 10% между проверками — пополнение, а не прибыль
DEPOSIT_SHARE = 0.10
GAP_SEC = 3 * 3600             # между проверками больше 3 часов — рост не считаем пополнением (мог быть рынок)
WITHDRAW_ASK = 0.10            # упал на 10% и $5 за одну проверку — спросим, не вывод ли это
MIN_BASE = 1.0                 # меньше $1 на бирже — щит ждёт денег
TRANSIT_MAX_SEC = 24 * 3600    # перевод «в пути» дольше суток уже не считаем (застрял — пусть щит видит)
EVENTS_KEEP = 10
# v63 🪜 Ступени: доля капитала на одну сделку растёт, только когда бот ДОКАЗАЛ плюс настоящими сделками автопилота,
# и сразу падает при неудачах. Предел сверху — всегда /set max_trade.
STEPS = (  # (название, доля капитала на сделку, сделок нужно, доля в плюс, средняя сделка %, капитал ≥ вложено ×)
    ("🥉 Ступень 1 · старт", TRADE_SHARE, 0, 0.0, -100.0, 0.0),
    ("🥈 Ступень 2 · проверен", 1 / 3, 8, 0.6, 0.05, 1.0),
    ("🥇 Ступень 3 · доказал плюс", 0.5, 20, 0.6, 0.3, 1.03),
)
STEP_WINDOW = 20               # судим по последним 20 настоящим сделкам
STEP_DROP_LOSSES = 3           # 3 убытка подряд — на ступень ниже

LEVELS = {
    "wait": ("⚪", "ждёт денег на бирже"),
    "ok": ("🟢", "норма — сделки полного размера"),
    "careful": ("🟡", "осторожно — сделки вдвое меньше"),
    "pause": ("🟠", "пауза после плохого дня — новые покупки ждут"),
    "stop": ("🔴", "стоп — капитал у пола, новых покупок нет"),
    "off": ("⚫", "выключен — бот торгует только по своим лимитам"),
}


def new_state() -> dict:
    return {"on": True, "risk": RISK_DEFAULT, "base": 0.0, "peak": 0.0, "eq": 0.0, "at": 0.0, "stopped": False,
            "stop_at": 0.0, "pause_until": 0.0, "pause_why": "", "marks": [], "events": [], "deposits": 0.0,
            "started": 0.0, "step": 0}


def money(x: float) -> str:
    return f"${x:,.2f}".replace(",", " ")


class Capital:
    def __init__(self, b: ArbitrageBot) -> None:
        self.b = b

    # --- состояние --------------------------------------------------------------------------------

    @property
    def st(self) -> dict:
        t = self.b.trader
        st = getattr(t.state, "capital", None)
        if not isinstance(st, dict):
            st = t.state.capital = {}
        for k, v in new_state().items():
            st.setdefault(k, v)
        return st

    def _event(self, text: str, now: float) -> None:
        self.st["events"].append([now, text])
        del self.st["events"][:-EVENTS_KEEP]

    @property
    def armed(self) -> bool:
        """Щит что-то решает: включён, знает капитал и бот торгует настоящими деньгами."""
        st = self.st
        return bool(st["on"] and st["base"] >= MIN_BASE and self.b.trader.state.live)

    def floor(self) -> float:
        st = self.st
        return st["base"] * (1 - st["risk"]) + LOCK * max(0.0, st["peak"] - st["base"])

    def room(self) -> float:
        """Доля запаса на риск, что ещё осталась: 1 — всё цело (или в плюсе), 0 — капитал у пола."""
        st = self.st
        risk_usd = st["base"] * st["risk"]
        if risk_usd <= 0:
            return 1.0
        return (st["eq"] - self.floor()) / risk_usd

    def level(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        st = self.st
        if not st["on"]:
            return "off"
        if st["base"] < MIN_BASE:
            return "wait"
        if st["stopped"]:
            return "stop"
        if st["pause_until"] > now:
            return "pause"
        if self.room() < CAREFUL_ROOM:
            return "careful"
        return "ok"

    def mult(self, now: float | None = None) -> float:
        lv = self.level(now)
        return 0.0 if lv in ("stop", "pause") else CAREFUL_MULT if lv == "careful" else 1.0

    # --- что спрашивает торговля ------------------------------------------------------------------

    def buy_block(self, now: float | None = None) -> str | None:
        """Почему сейчас нельзя покупать настоящими деньгами (None — можно)."""
        if not self.armed:
            return None
        now = time.time() if now is None else now
        st, lv = self.st, self.level(now)
        if lv == "stop":
            return (f"🛡 щит капитала: капитал {money(st['eq'])} дошёл до пола {money(self.floor())} — новых покупок нет. "
                    "Продолжить можно только вручную: /capital")
        if lv == "pause":
            left = max(1, round((st["pause_until"] - now) / 3600))
            return f"🛡 щит капитала: {st['pause_why'] or 'плохой день'} — пауза новых покупок ещё ~{left} ч (/capital)"
        return None

    def block_reason(self, now: float | None = None) -> str | None:
        """Для автомата: не включать деньги, пока щит не в норме (даже если реальный режим ещё выключен)."""
        st = self.st
        if not st["on"] or st["base"] < MIN_BASE:
            return None
        lv = self.level(now)
        if lv in ("stop", "pause", "careful"):
            return f"🛡 щит капитала: {LEVELS[lv][1]} (/capital)"
        return None

    def real_rets(self) -> list[float]:
        """% настоящих сделок автопилота (старые → новые)."""
        try:
            from .profit import _scalp_trades
            return _scalp_trades(self.b, True)[0]
        except Exception as e:  # нет журнала — ступень 1
            log.info("Ступени: %s", e)
            return []

    def step(self, rets: list[float] | None = None) -> int:
        """🪜 Какую ступень бот заслужил фактами: 0 — старт, 1 — проверен, 2 — доказал плюс."""
        st = self.st
        rets = (self.real_rets() if rets is None else rets)[-STEP_WINDOW:]
        if self.level() == "careful" or st["base"] < MIN_BASE:
            return 0
        got = 0
        for i, (_n, _share, need, win, avg, grow) in enumerate(STEPS):
            if i == 0:
                continue
            if (len(rets) >= need and sum(r > 0 for r in rets) / len(rets) >= win
                    and sum(rets) / len(rets) >= avg and st["eq"] >= st["base"] * grow):
                got = i
        if got and len(rets) >= STEP_DROP_LOSSES and all(r <= 0 for r in rets[-STEP_DROP_LOSSES:]):
            got -= 1  # полоса неудач — ступенью ниже, пока не исправится
        return got

    def share(self) -> float:
        return STEPS[self.step()][1]

    def trade_cap(self) -> float:
        s = self.b.settings
        cap = float(s.max_trade_usd)
        if not self.armed:
            return cap
        cap = min(cap, self.st["eq"] * self.share())  # стоп и паузу ловит buy_block — здесь только размер
        if self.level() == "careful":
            cap *= CAREFUL_MULT
        return max(0.0, round(cap, 2))

    def loss_cap(self) -> float:
        s = self.b.settings
        cap = float(s.daily_loss_usd)
        if not self.armed:
            return cap
        return round(min(cap, self.st["base"] * DAY_SHARE), 2)

    # --- проверка капитала ------------------------------------------------------------------------

    def in_transit(self, now: float) -> bool:
        """Монеты едут между биржами — их сейчас не видно ни на одной (это не убыток)."""
        t = self.b.trader
        tr = t.state.transfers if isinstance(t.state.transfers, dict) else {}
        for it in tr.get("items") or []:
            if it.get("status") in ("sent", "out") and now - float(it.get("at") or 0) < TRANSIT_MAX_SEC:
                return True
        sp = t.state.spread if isinstance(t.state.spread, dict) else {}
        for run in sp.get("runs") or []:
            if (run.get("stage") == "sent" and run.get("mode") == "live"
                    and now - float(run.get("opened") or now) < TRANSIT_MAX_SEC):
                return True
        return False

    def update(self, eq: float | None, now: float | None = None, transit: bool | None = None) -> list[tuple[str, bool]]:
        """Новая оценка капитала (все биржи прочитаны без ошибок). → сообщения [(текст, кнопки «вывел?»)]."""
        now = time.time() if now is None else now
        st = self.st
        if eq is None or eq < 0 or not st["on"]:
            return []
        transit = self.in_transit(now) if transit is None else transit
        out: list[tuple[str, bool]] = []
        prev, prev_at = st["eq"], st["at"]
        if st["base"] < MIN_BASE:
            st["eq"], st["at"] = eq, now
            if eq >= MIN_BASE:
                st.update(base=eq, peak=eq, started=now, marks=[[now, eq]], stopped=False, pause_until=0.0)
                self._event(f"начал охранять {money(eq)}", now)
                out.append((self.hello_text(), False))
            return out
        was = self.level(now)  # по прошлой оценке — чтобы сообщить о смене режима один раз
        jump = eq - prev
        fresh = prev > 0 and now - prev_at <= GAP_SEC
        if fresh and not transit and jump >= max(DEPOSIT_MIN, DEPOSIT_SHARE * prev):
            st["base"] += jump
            st["peak"] += jump
            st["deposits"] += jump
            st["marks"] = [[m[0], m[1] + jump] for m in st["marks"]]
            self._event(f"пополнение +{money(jump)} (не прибыль)", now)
            out.append((f"🛡 <b>Вижу пополнение +{money(jump)}</b> — учёл как вложенные деньги, а не прибыль.\n"
                        f"Вложено {money(st['base'])}, пол {money(self.floor())}: ниже бот не опустит капитал "
                        f"(новых покупок не будет). Подробно: /capital", False))
        elif fresh and not transit and -jump >= max(DEPOSIT_MIN, WITHDRAW_ASK * prev):
            out.append((f"🛡 Капитал за одну проверку упал на {money(-jump)} ({money(prev)} → {money(eq)}). "
                        "Если ты вывел деньги — нажми «Я пополнил/вывел», и я пересчитаю. Если нет — считаю это убытком "
                        "и берегу остаток.", True))
        if transit:  # монеты в пути (их не видно ни на одной бирже): оценку не меняем, пик и стоп не трогаем
            st["at"] = now
            return out
        st["eq"], st["at"] = eq, now
        if eq > st["peak"]:
            st["peak"] = eq
        marks = st["marks"]
        if not marks or now - marks[-1][0] >= MARK_EVERY:
            marks.append([now, eq])
        del marks[:-25]
        hi = max([m[1] for m in marks if now - m[0] <= DAY_SEC] + [eq])
        if st["pause_until"] <= now and not st["stopped"] and eq <= hi * (1 - DROP_24H):
            st["pause_until"] = now + DROP_PAUSE_SEC
            st["pause_why"] = f"за сутки капитал −{(1 - eq / hi) * 100:.1f}% ({money(hi)} → {money(eq)})"
            st["marks"] = [[now, eq]]  # следующая пауза — только после нового падения от этого уровня
            self._event(f"пауза 12 ч: {st['pause_why']}", now)
            out.append((f"🛡🟠 <b>Щит капитала: пауза 12 часов</b> — {st['pause_why']}.\n"
                        "Новые покупки ждут, открытые позиции ведут свои стоп-лоссы. Плохой день лучше переждать, "
                        "чем отыгрываться. Подробно: /capital", False))
        if not st["stopped"] and eq <= self.floor():
            st["stopped"], st["stop_at"] = True, now
            self._event(f"стоп у пола: {money(eq)} ≤ {money(self.floor())}", now)
            out.append((f"🛡🔴 <b>Щит капитала: СТОП</b>. Капитал {money(eq)} дошёл до пола {money(self.floor())}.\n"
                        "Все новые покупки остановлены (автопилот, спред, новости, треугольники, ручные). Открытые позиции "
                        "ведут свои стоп-лоссы, продать сам: /balance → /sell.\n"
                        "Это не ошибка: так бот не даёт слить депозит. Продолжить — только вручную в /capital, когда "
                        "разберёшься, что пошло не так (/profit покажет, какой способ терял).", False))
        lv = self.level(now)
        if lv == "careful" and was == "ok":
            self._event("осторожный режим: сделки вдвое меньше", now)
            out.append((f"🛡🟡 Щит капитала: потрачено больше половины запаса на риск (капитал {money(eq)}, пол "
                        f"{money(self.floor())}). Дальше сделки вдвое меньше — меньше потерь, пока полоса неудач.", False))
        elif lv == "ok" and was == "careful":
            self._event("снова норма", now)
        step = self.step()
        old = int(st.get("step") or 0)
        if step != old:
            st["step"] = step
            name, share = STEPS[step][0], STEPS[step][1]
            up = step > old
            self._event(f"{'вверх' if up else 'вниз'}: {name}", now)
            out.append(((f"🪜 <b>Новая ступень: {name}</b> — бот доказал плюс настоящими сделками. " if up else
                         f"🪜 <b>Ступенью ниже: {name}</b> — были неудачи, размер сделок уменьшен. ")
                        + f"Теперь одна сделка — до {share:.0%} капитала (≈{money(self.trade_cap())}, не больше "
                        f"/set max_trade ${self.b.settings.max_trade_usd:g}). Подробно: /capital", False))
        return out

    def moved(self, usd: float, now: float | None = None) -> None:
        """💸 Деньги ушли на кошелёк «Бот» (usd < 0) или вернулись с него (usd > 0): это не убыток и не прибыль —
        двигаем вложенное, пик, оценку и точки «за сутки» на ту же сумму (v71)."""
        st = self.st
        if not usd or st["base"] < MIN_BASE:
            return
        now = time.time() if now is None else now
        for k in ("base", "peak", "eq"):
            st[k] = max(0.0, st[k] + usd)
        st["marks"] = [[m[0], max(0.0, m[1] + usd)] for m in st["marks"]]
        self._event(f"{'вернул с' if usd > 0 else 'отправил на'} кошелёк «Бот» {money(abs(usd))} (не убыток)", now)

    # --- действия владельца -----------------------------------------------------------------------

    def rebase(self, now: float | None = None) -> str:
        """Пополнил/вывел: считать вложенным текущий капитал (стоп и пауза снимаются)."""
        now = time.time() if now is None else now
        st = self.st
        eq = st["eq"]
        st.update(base=eq if eq >= MIN_BASE else 0.0, peak=eq, stopped=False, pause_until=0.0, marks=[[now, eq]])
        self._event(f"пересчёт от {money(eq)}", now)
        if eq < MIN_BASE:
            return "🛡 Пересчитал: на биржах меньше $1 — щит подождёт, пока появятся деньги."
        return (f"🛡 Пересчитал: вложено {money(eq)}, пол {money(self.floor())} (риск {st['risk'] * 100:g}%). "
                "Стоп и пауза сняты.")

    def resume(self, now: float | None = None) -> str:
        """Снять стоп: новый отсчёт от текущего капитала — бот снова может рискнуть той же долей."""
        now = time.time() if now is None else now
        old = self.st["base"]
        text = self.rebase(now)
        self._event(f"стоп снят владельцем (было вложено {money(old)})", now)
        return text.replace("Пересчитал", "Продолжаю")

    def set_risk(self, risk: float, now: float | None = None) -> str:
        now = time.time() if now is None else now
        st = self.st
        st["risk"] = min(RISK_CHOICES, key=lambda r: abs(r - risk))
        if st["stopped"] and st["eq"] > self.floor():
            st["stopped"] = False
        self._event(f"риск {st['risk'] * 100:g}%", now)
        return f"🛡 Риск {st['risk'] * 100:g}%: пол теперь {money(self.floor())}."

    def set_on(self, on: bool, now: float | None = None) -> str:
        now = time.time() if now is None else now
        self.st["on"] = bool(on)
        self._event("включён" if on else "выключен владельцем", now)
        return ("🛡 Щит капитала включён." if on else
                "⚫ Щит капитала выключен: бот торгует только по обычным лимитам (/set). Включить: /capital")

    # --- показ ------------------------------------------------------------------------------------

    def hello_text(self) -> str:
        st = self.st
        return (f"🛡 <b>Щит капитала охраняет {money(st['base'])}</b>\n"
                f"Пол {money(self.floor())}: если капитал опустится до него, бот остановит все новые покупки. "
                f"Половина прибыли сверх вложенного запирается — пол растёт вместе с ней. Подробно: /capital")

    def steps_text(self) -> str:
        rets = self.real_rets()[-STEP_WINDOW:]
        cur = self.step(rets)
        name, share = STEPS[cur][0], STEPS[cur][1]
        lines = [f"\n🪜 <b>{name}</b>: одна сделка до {share:.0%} капитала"]
        if rets:
            lines.append(f"Настоящих сделок автопилота: {len(rets)}, в плюс {sum(r > 0 for r in rets)}, "
                         f"в среднем {sum(rets) / len(rets):+.2f}%")
        if cur + 1 < len(STEPS):
            n2, sh2, need, win, avg, grow = STEPS[cur + 1]
            lines.append(f"Следующая — {n2} (до {sh2:.0%}): от {need} сделок, ≥{win:.0%} в плюс, средняя ≥{avg:+g}%"
                         + (f", капитал ≥ вложено +{(grow - 1) * 100:.0f}%" if grow > 1 else ", капитал не в минусе"))
        return "\n".join(lines)

    def status_dict(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        st = self.st
        lv = self.level(now)
        return {"on": st["on"], "level": lv, "icon": LEVELS[lv][0], "level_text": LEVELS[lv][1], "risk": st["risk"],
                "invested": round(st["base"], 2), "equity": round(st["eq"], 2), "peak": round(st["peak"], 2),
                "floor": round(self.floor(), 2), "trade_cap": self.trade_cap(), "loss_cap": self.loss_cap(),
                "armed": self.armed, "pause_until": st["pause_until"] if lv == "pause" else 0,
                "step": STEPS[self.step()][0]}

    def short_line(self) -> str:
        st = self.st
        if not st["on"] or st["base"] < MIN_BASE:
            return ""
        icon, _ = LEVELS[self.level()]
        pnl = st["eq"] - st["base"]
        return (f"🛡 Капитал {money(st['eq'])} ({pnl:+.2f}$) · пол {money(self.floor())} · {icon} /capital")

    def plan_rows(self) -> list[dict]:
        b = self.b
        pr = getattr(b, "profit", None)
        if pr is None or self.st["eq"] < MIN_BASE:
            return []
        try:
            from .profit import earn_apr, plan
            return plan(pr.engines(), round(self.st["eq"], 2), earn_apr(b)[0])["rows"]
        except Exception as e:
            log.info("План для щита: %s", e)
            return []

    def text(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        st, t = self.st, self.b.trader
        lv = self.level(now)
        icon, lvt = LEVELS[lv]
        lines = ["🛡 <b>Щит капитала</b> — чтобы деньги на бирже не ушли в ноль", f"Режим: {icon} <b>{lvt}</b>"]
        if lv == "pause":
            lines.append(f"Причина: {html.escape(st['pause_why'])}, ещё ~{max(1, round((st['pause_until'] - now) / 3600))} ч")
        if st["base"] >= MIN_BASE:
            pnl = st["eq"] - st["base"]
            pct = pnl / st["base"] * 100
            floor = self.floor()
            lines += ["",
                      f"Капитал: <b>{money(st['eq'])}</b> (вложено {money(st['base'])}, <b>{pnl:+.2f}$</b> / {pct:+.1f}%)",
                      f"Максимум: {money(st['peak'])} · <b>пол {money(floor)}</b> — ниже бот капитал не опустит",
                      f"До пола: {money(max(0.0, st['eq'] - floor))} · риск {st['risk'] * 100:g}% от вложенного"]
            if st["peak"] > st["base"]:
                lines.append(f"🔒 Заперто прибыли: {money(LOCK * (st['peak'] - st['base']))} (половина сверх вложенного)")
        elif st["on"]:
            lines.append("\nДенег на биржах пока не вижу (или ключ не работает). Как только пополнишь Bybit/BingX — "
                         "щит сам запомнит сумму и начнёт её охранять.")
        if st["on"] and st["base"] >= MIN_BASE:
            lines.append(self.steps_text())
        if st["on"]:
            if t.state.live:
                lines.append(f"\nЛимиты сейчас: до <b>{money(self.trade_cap())}</b> на сделку, убыток до "
                             f"<b>{money(self.loss_cap())}</b> в день (в /set: ${self.b.settings.max_trade_usd:g} и "
                             f"${self.b.settings.daily_loss_usd:g} — действует меньшее)")
            else:
                lines.append("\n🧪 Сейчас тестовый режим — щит ничего не ограничивает, только следит. С настоящими "
                             "деньгами (/live) он режет размер сделок и ставит стоп у пола.")
        rows = self.plan_rows()
        if rows:
            lines.append(f"\n🧭 <b>Куда работают {money(st['eq'])}</b> (по фактам из /profit):")
            for r in rows[:5]:
                lines.append(f"• {html.escape(r['title'])}: <b>${r['usd']:g}</b>")
        lines.append("\n<b>Правила:</b> пол = вложено − риск; половина прибыли запирается (пол растёт); потрачено >½ "
                     "запаса — сделки вдвое меньше; −5% за сутки — пауза 12 ч; одна сделка ≤ 1/5 капитала (на ступенях 2–3 — до 1/3 и 1/2), "
                     "убыток в день ≤ 3% вложенного; пополнения не считаются прибылью; проверка раз в 15 минут.")
        lines.append("<i>Честно: прибыль это не гарантирует и не спасает от проблем самой биржи. Зато медленно слить "
                     "депозит в ноль бот не даст.</i>")
        if st["events"]:
            lines.append("\n<b>Последнее:</b>")
            for ts, ev in st["events"][-4:][::-1]:
                ago = max(0, round((now - ts) / 3600))
                lines.append(f"• {html.escape(ev)} ({'только что' if ago < 1 else f'{ago} ч назад'})")
        return "\n".join(lines)


def keyboard(b: ArbitrageBot) -> InlineKeyboardMarkup:
    st = b.capital.st
    rows: list[list[InlineKeyboardButton]] = []
    if st["stopped"]:
        rows.append([InlineKeyboardButton(text="▶️ Продолжить (новый отсчёт)", callback_data="cg:resume")])
    rows.append([InlineKeyboardButton(text=("• " if abs(st["risk"] - r) < 1e-9 else "") + f"риск {r * 100:g}%",
                                      callback_data=f"cg:risk:{int(r * 100)}") for r in RISK_CHOICES])
    rows.append([InlineKeyboardButton(text="💸 Я пополнил/вывел", callback_data="cg:rebase"),
                 InlineKeyboardButton(text="🔄 Обновить", callback_data="cg:refresh")])
    rows.append([InlineKeyboardButton(text="⚫ Выключить щит" if st["on"] else "🛡 Включить щит",
                                      callback_data="cg:off" if st["on"] else "cg:on")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def ask_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💸 Я пополнил/вывел", callback_data="cg:rebase"),
                                                  InlineKeyboardButton(text="🛡 Щит", callback_data="cg:refresh")]])


def confirm_kb(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Да", callback_data=f"cg:{action}!"),
                                                  InlineKeyboardButton(text="✖️ Нет", callback_data="cg:refresh")]])


CONFIRM = {
    "resume": ("▶️ <b>Снять стоп?</b> Отсчёт начнётся заново от текущего капитала: бот снова сможет потерять ту же долю "
               "(риск из настроек). Сначала посмотри /profit — какой способ терял, и выключи его."),
    "rebase": ("💸 <b>Пересчитать от текущего баланса?</b> Нажимай, только если ты сам пополнил или вывел деньги. "
               "Вложенным станет то, что сейчас на биржах; стоп и пауза снимутся."),
    "off": ("⚫ <b>Выключить щит?</b> Тогда общий пол и паузы не действуют — остаются только лимиты /set."),
}


async def refresh(b: ArbitrageBot) -> list[tuple[str, bool]]:
    """Прочитать балансы всех бирж и показать щиту (только если ни одна биржа не ответила ошибкой)."""
    t = b.trader
    if not t.working:
        return []
    data = await t.portfolio()
    if any("error" in x for x in data.get("exchanges") or []):
        return []
    return b.capital.update(float(data["total_usd"]))


async def tell(b: ArbitrageBot, msgs: list[tuple[str, bool]]) -> None:
    for text, ask in msgs:
        await b.notify(text, ask_kb() if ask else None, urgent=True)


def register(b: ArbitrageBot) -> None:
    from .users_ui import is_main_owner

    dp = b.dp

    async def show(chat: int) -> None:
        await b._send(chat, b.capital.text(), keyboard(b))

    @dp.message(Command("capital", "капитал", "shield", "щит"))
    async def cmd_capital(message: Message) -> None:
        if not b._allowed(message) or message.from_user is None:
            return
        if not b.is_owner(message.from_user.id):
            await message.answer("⛔ Щит капитала доступен только владельцу бота.")
            return
        try:
            msgs = await refresh(b)
            b.save_trading()
            await tell(b, msgs)
        except Exception as e:
            log.info("Щит: обновление: %s", e)
        await b._answer(message, b.capital.text(), keyboard(b))

    @dp.callback_query(F.data.startswith("cg:"))
    async def cb_capital(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not b.is_owner(uid):
            await cb.answer("Только владелец", show_alert=True)
            return
        parts = (cb.data or "").split(":")
        action = parts[1] if len(parts) > 1 else "refresh"
        chat = cb.message.chat.id if cb.message else uid
        cap = b.capital
        if action not in ("refresh",) and not is_main_owner(b, uid):
            await cb.answer("Это меняет только главный владелец", show_alert=True)
            return
        if action in CONFIRM:
            await cb.answer()
            await b._send(chat, CONFIRM[action], confirm_kb(action))
            return
        await cb.answer("Секунду…" if action == "refresh" else "Готово")
        if action == "resume!":
            text = cap.resume()
        elif action == "rebase!":
            try:
                await refresh(b)
            except Exception as e:
                log.info("Щит: баланс перед пересчётом: %s", e)
            text = cap.rebase()
        elif action == "off!":
            text = cap.set_on(False)
        elif action == "on":
            text = cap.set_on(True)
        elif action == "risk" and len(parts) > 2 and parts[2].isdigit():
            text = cap.set_risk(int(parts[2]) / 100)
        else:
            text = ""
            try:
                await tell(b, await refresh(b))
            except Exception as e:
                log.info("Щит: обновление: %s", e)
        b.save_trading()
        if text:
            await b._send(chat, text)
        await show(chat)


__all__ = ["Capital", "register", "refresh", "tell", "keyboard", "new_state", "LEVELS"]
