"""🛫 Предполётные проверки (v66, по мотивам промта «Quant Core»): статус ✅ / ⚠️ / 🛑 считает КОД, а не ИИ.

Идея промта хорошая: перед любой сделкой пройти чек-лист — щит капитала, режим рынка, вердикт стратегии, безопасность
ключей, хватит ли денег. Но просить ИИ проверить это «мысленно» ненадёжно: модель может ошибиться или придумать
цифры. Поэтому проверки считает бот по своим настоящим данным, ИИ получает готовый итог (блок preflight) и обязан
на него опираться, а ордер, который предложил ИИ, код дополнительно не пропустит при обвале рынка.

Статусы: ok — разрешено, demo — только демо/осторожно, blocked — заблокировано.
Ничего не запрашивает по сети: только то, что бот уже знает (дёшево по памяти и трафику).
"""

from __future__ import annotations

import time

ORDER = {"ok": 0, "demo": 1, "blocked": 2}
LABEL = {"ok": "✅ РАЗРЕШЕНО", "demo": "⚠️ ТОЛЬКО ДЕМО / ОСТОРОЖНО", "blocked": "🛑 ЗАБЛОКИРОВАНО"}
BTC_DROP_1H = -2.0       # BTC упал больше чем на 2% за час — новые покупки по совету ИИ не открываем
FUNDING_BAD = -0.05      # средний фандинг BTC/ETH ниже −0,05% — рынок перегрет вниз, осторожно
REGIME_BAD = -40         # режим рынка «мозга» ниже −40 из ±100 — только осторожно
SMALL_USD = 50.0         # меньше $50 — ручной межбиржевой арбитраж убыточен из-за платы за вывод
MIN_ORDER_USD = 5.0      # минимальный ордер Bybit/BingX через API
MARKET_STALE_SEC = 75 * 60  # старше окна market_brain — реальный вход запрещён до свежего снимка


def _worst(a: str, b: str) -> str:
    return a if ORDER[a] >= ORDER[b] else b


def _usdt(b) -> tuple[float | None, float | None]:
    """(свободно USDT на всех биржах, всего ≈$) из последнего чтения балансов — без запроса к бирже."""
    quote = b.settings.quote
    free = total = 0.0
    seen = False
    for _name, at_rows in (getattr(b.trader, "balance_cache", None) or {}).items():
        rows = at_rows[1] if isinstance(at_rows, (tuple, list)) and len(at_rows) > 1 else []
        for c, f, _t, u in rows:
            seen = True
            if c == quote:
                free += float(f or 0)
            total += float(u or 0)
    return (round(free, 2), round(total, 2)) if seen else (None, None)


def check(b, now: float | None = None) -> dict:
    """{"status", "label", "checks": [{"name", "status", "why"}], "verdicts": {...}} — для ИИ, /preflight и ордеров."""
    now = time.time() if now is None else now
    t = b.trader
    checks: list[dict] = []

    def add(name: str, status: str, why: str) -> None:
        checks.append({"name": name, "status": status, "why": why})

    live = bool(t.state.live)
    # 1. 🛡 щит капитала и дневные лимиты
    cap = getattr(t, "capital", None)
    block = cap.buy_block(now) if cap is not None else None
    if block:
        add("CAPITAL_SHIELD", "blocked", block)
    else:
        lvl = cap.level(now) if cap is not None else "off"
        trade_cap = t.trade_cap()
        if lvl == "careful":
            add("CAPITAL_SHIELD", "demo", f"щит осторожничает: сделки урезаны, максимум ${trade_cap:g}")
        else:
            add("CAPITAL_SHIELD", "ok", f"максимум на сделку ${trade_cap:g}"
                + (f", пол капитала ${cap.floor():.2f}" if cap is not None and cap.armed else ""))
    s = t.settings
    t._roll_day()
    if t.state.day_trades >= s.daily_trades:
        add("DAILY_LIMIT", "blocked", f"лимит {s.daily_trades:g} сделок за сутки исчерпан")
    elif t.state.day_pnl_usd <= -t.loss_cap():
        add("DAILY_LIMIT", "blocked", f"дневной убыток ${-t.state.day_pnl_usd:.2f} достиг лимита ${t.loss_cap():g}")
    # 2. 🧠 режим рынка
    brain = getattr(b, "brain", None)
    mk = "ok"
    why = []
    market_at = getattr(brain, "at", 0.0) if brain is not None else 0.0
    market_age = max(0.0, now - market_at) if market_at else None
    if market_age is None or market_age > MARKET_STALE_SEC:
        age_text = "снимка ещё нет" if market_age is None else f"снимок устарел на {market_age / 60:.0f} мин"
        mk = "blocked" if live else "demo"
        why.append(f"{age_text}: новые реальные покупки запрещены до обновления рынка")
    if brain is not None:
        p = brain.pause(now)
        if p:
            mk, why = "blocked", [p[1]]
        btc = (brain.coins or {}).get("BTC") or {}
        eth = (brain.coins or {}).get("ETH") or {}
        h1 = btc.get("chg_1h")
        if h1 is not None and h1 <= BTC_DROP_1H:
            mk = "blocked"
            why.append(f"BTC {h1:+.1f}% за час")
        fund = [x.get("funding_pct") for x in (btc, eth) if x.get("funding_pct") is not None]
        if fund and sum(fund) / len(fund) <= FUNDING_BAD:
            mk = _worst(mk, "demo")
            why.append(f"фандинг {sum(fund) / len(fund):+.3f}% — рынок давят вниз")
        score = (brain.reg or {}).get("score")
        if score is not None and score <= REGIME_BAD:
            mk = _worst(mk, "demo")
            why.append(f"режим рынка {score:+d} из ±100")
        if not why and brain.at:
            why.append(f"режим {(brain.reg or {}).get('label', '?')}"
                       + (f", BTC {h1:+.1f}% за час" if h1 is not None else ""))
    add("MARKET_REGIME", mk, "; ".join(why) or "данных рынка ещё нет")
    # 3. 💰 вердикты стратегий (профит-центр)
    verdicts: dict[str, str] = {}
    try:
        for e in b.profit.ai_context().get("engines", []):
            verdicts[e["title"]] = e["verdict"]
    except Exception:
        pass
    losing = [k for k, v in verdicts.items() if v == "losing"]
    if losing:
        add("STRATEGY_VERDICT", "demo", "доказанно теряют, деньги не включать: " + ", ".join(losing[:4]))
    elif verdicts:
        good = [k for k, v in verdicts.items() if v == "proven"]
        add("STRATEGY_VERDICT", "ok", ("доказан плюс: " + ", ".join(good[:3])) if good else
            "доказанного плюса пока нет ни у одной стратегии — настоящими деньгами только малой суммой")
    # 4. 🔑 безопасность ключей
    ops, ow = "ok", []
    for name, info in (t.key_info or {}).items():
        if info.get("spot_trade") is False:
            ops = "blocked"
            ow.append(f"{name}: у ключа нет права «Спот торговля»")
        if info.get("withdraw") and not t.transfers_allowed:
            ops = "blocked"
            ow.append(f"{name}: у ключа включён вывод, а переводы выключены — выключи вывод или разреши /transfer")
        elif info.get("withdraw"):
            ow.append(f"{name}: вывод включён для 🔁 переводов (нужна привязка IP на бирже)")
    if t.key_info or ow:
        add("OPERATIONAL_SAFETY", ops, "; ".join(ow) or "ключи: чтение + спот, вывод выключен")
    # 5. 💵 хватит ли денег
    free, total = _usdt(b)
    if live and free is not None:
        if free < MIN_ORDER_USD:
            add("FUNDS", "blocked", f"свободно ${free:.2f} USDT — меньше минимального ордера ${MIN_ORDER_USD:g}")
        elif total is not None and total < SMALL_USD:
            add("FUNDS", "ok", f"капитал ≈${total:.2f} < ${SMALL_USD:g}: подходит автопилот (/autopilot), "
                "ручной межбиржевой арбитраж убыточен из-за платы за вывод")
    status = "ok"
    for c in checks:
        status = _worst(status, c["status"])
    return {"mode": "live" if live else "test", "status": status, "label": LABEL[status], "checks": checks,
            "verdicts": verdicts, "usdt_free": free, "total_usd": total}


def buy_block(b, now: float | None = None) -> str | None:
    """Для ордера, который предложил ИИ (покупка): почему нельзя (None — можно). Щит и лимиты проверит трейдер."""
    pf = check(b, now)
    bad = [c for c in pf["checks"] if c["status"] == "blocked" and c["name"] in ("MARKET_REGIME", "OPERATIONAL_SAFETY")]
    return "; ".join(c["why"] for c in bad) or None


def text(b, now: float | None = None) -> str:
    pf = check(b, now)
    icon = {"ok": "✅", "demo": "⚠️", "blocked": "🛑"}
    names = {"CAPITAL_SHIELD": "🛡 Щит капитала", "DAILY_LIMIT": "📅 Дневные лимиты", "MARKET_REGIME": "🧠 Рынок",
             "STRATEGY_VERDICT": "💰 Стратегии", "OPERATIONAL_SAFETY": "🔑 Ключи", "FUNDS": "💵 Деньги"}
    lines = [f"🛫 <b>Предполётная проверка</b> ({'реальные деньги' if pf['mode'] == 'live' else 'тест'}): "
             f"<b>{pf['label']}</b>"]
    for c in pf["checks"]:
        lines.append(f"{icon[c['status']]} {names.get(c['name'], c['name'])}: {_esc(c['why'])}")
    lines.append("\nЭто считает сам бот по своим данным (не ИИ). Те же проверки видит ИИ, а покупку по его совету "
                 "бот не пропустит при обвале рынка или опасном ключе.")
    return "\n".join(lines)


def _esc(s: str) -> str:
    import html
    return html.escape(str(s))


def register(b) -> None:
    from aiogram.filters import Command
    from aiogram.types import Message

    @b.dp.message(Command("preflight", "check_trade"))
    async def cmd_preflight(message: Message) -> None:
        if not b._allowed(message):
            return
        await b._send(message.chat.id, text(b))
