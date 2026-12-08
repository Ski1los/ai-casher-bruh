"""📶 Трафик (v48.1): сколько бот качает из интернета и как уложиться в бесплатные 5 ГБ Render в месяц.

Почему это важно. Render на бесплатном тарифе считает ВЕСЬ трафик, который сервис гоняет по интернету (запросы
к биржам, новостям, Solana, ИИ, бэкапы в Telegram, ответы приложения), и даёт 5 ГБ на месяц на весь workspace.
Кончились — сервис спит до 1-го числа. Поэтому бот сам:

1. 📏 Меряет. Настоящий счётчик — сетевой интерфейс контейнера (/proc/net/dev: всё, что пришло и ушло, — так же,
   как видит Render, а то и строже: считаем оба направления). Плюс разбивка по сайтам (api.bybit.com,
   cointelegraph.com…) — чтобы было видно, кто ест трафик (/traffic).
2. 🧮 Планирует. Бюджет на месяц (TRAFFIC_BUDGET_GB, по умолчанию 4 ГБ — запас до 5). Каждые пару минут бот
   прикидывает: если тратить так же до конца месяца, уложимся? Если нет — включает эконом-режим.
3. 🐢 Экономит. Тяжёлые циклы (сканер цен, новости, кошельки Solana, пульс, эфиры) ждут дольше: ×2, ×4, ×8.
   Самое тяжёлое (видео эфиров, разведчик) выключается первым. Ведение открытых сделок (стопы, цели) замедляется
   не больше чем вдвое — деньги важнее трафика.
4. 🛑 Последний рубеж: потрачено ≥ бюджета — работают только Telegram, приложение и ведение открытых сделок.

Состояние — в copy.st["traffic"] (сохраняется в бэкап, переживает перезапуски).
🖥 v50: у каждого хостинга свой счёт (запасной хостинг не наследует потраченные гигабайты Render): чужой счёт
откладывается в copy.st["traffic_hosts"] и возвращается, когда бот переезжает обратно.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import logging
import os
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import aiohttp

if TYPE_CHECKING:
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

GB = 1024 ** 3
MB = 1024 ** 2
DEFAULT_BUDGET_GB = 4.0
OTHER_HOST_BUDGET_GB = 100.0  # 🖥 не Render: лимит обычно «без счётчика» — бюджет большой (TRAFFIC_BUDGET_GB меняет)
LEGACY_HOST = "render"  # счёт без поля host — из версий до v50, а они работали только на Render
HOSTS_KEEP = 40
# 🧭 v59: темп «сейчас», а не среднее за месяц. Render считает трафик только пока сервис работает: если бот
# полмесяца жил на запасном хостинге, среднее за месяц маленькое, а реальный темп (МБ в час) может не уложиться.
PACE_WINDOW = 3 * 3600   # темп меряем по последним 3 часам работы
PACE_MIN = 20 * 60       # и не меньше чем по 20 минутам после смены режима (новый режим — новый темп)
PACE_DOWN = 0.8          # ослабляем экономию, только если вдвое больший темп влезает с запасом 20%
# (порог: прогноз на месяц / бюджет, уровень). Прогноз = потрачено / прошедшая доля месяца.
LEVELS = ((0.85, 0), (1.1, 1), (1.6, 2))
LEVEL_FACTOR = {0: 1, 1: 2, 2: 4, 3: 8, 4: 16}
LEVEL_NAME = {0: "обычный", 1: "эконом ×2", 2: "сильная экономия ×4", 3: "минимум ×8", 4: "стоп: бюджет исчерпан"}
# что выключается на каком уровне (включительно)
HEAVY_OFF = {"live_video": 1, "scout": 2, "live": 2, "mentors": 3, "pulse": 3, "copy_discover": 2, "news_low": 2,
             "opps": 3, "radar": 3, "mirror": 3}

_meter: Traffic | None = None  # один на процесс: к нему стучатся все aiohttp-сессии


def allow(feature: str) -> bool:
    """Для модулей без ссылки на бота: можно ли сейчас тяжёлую функцию (нет счётчика — можно)."""
    return _meter is None or _meter.allow(feature)


def note_ws(host: str, n: int) -> None:
    """Байты из веб-сокета (их трассировка aiohttp не видит)."""
    if _meter is not None:
        _meter.note(host, n)


def factor(cap: int | None = None) -> int:
    f = 1 if _meter is None else _meter.factor()
    return min(f, cap) if cap else f


def _month(now: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(now))


def month_fraction(now: float) -> float:
    """Какая доля календарного месяца (UTC) прошла. Не меньше одних суток — чтобы первый день не пугал."""
    t = time.gmtime(now)
    start = calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0))
    span = calendar.monthrange(t.tm_year, t.tm_mon)[1] * 86400
    return min(1.0, max(86400.0 / span, (now - start) / span))


def read_netdev(path: str = "/proc/net/dev", out_only: bool = False) -> int | None:
    """Сколько байт прошло через сетевые интерфейсы контейнера (кроме lo), в обе стороны (out_only — только
    исходящие: именно их Render называет outbound bandwidth). None — не Linux."""
    try:
        with open(path, encoding="ascii") as f:
            lines = f.readlines()[2:]
    except OSError:
        return None
    total = 0
    for line in lines:
        name, _, rest = line.partition(":")
        if name.strip() == "lo" or not rest:
            continue
        parts = rest.split()
        if len(parts) >= 9:
            total += (0 if out_only else int(parts[0])) + int(parts[8])
    return total


def month_end(now: float) -> float:
    t = time.gmtime(now)
    return calendar.timegm((t.tm_year + t.tm_mon // 12, t.tm_mon % 12 + 1, 1, 0, 0, 0))


def gb(v: float) -> str:
    return f"{v / GB:.2f} ГБ" if v >= 0.1 * GB else f"{v / MB:.0f} МБ"


class Traffic:
    def __init__(self, b: ArbitrageBot | None = None, netdev: str = "/proc/net/dev", host: str | None = None) -> None:
        from .failover import host_name
        self.b = b
        self.host = host or host_name()
        self.netdev = netdev
        self._local: dict = {}
        self._session_hosts: dict[str, int] = {}  # с последнего сохранения
        self._session_bytes = 0
        self._last_raw = read_netdev(netdev)
        self._last_out = read_netdev(netdev, out_only=True)
        self._last_level: int | None = None
        self._samples: list[tuple[float, int]] = []  # (время, байт с запуска) — для темпа, только в памяти
        self._proc = 0
        self._last_t: float | None = None
        self.last_rate: float | None = None  # последний измеренный темп (после смены режима новый меряется 20 минут)
        self.budget = self._budget_env(self.host)

    @staticmethod
    def _budget_env(host: str = LEGACY_HOST) -> float:
        default = DEFAULT_BUDGET_GB if host == LEGACY_HOST or os.getenv("RENDER") else OTHER_HOST_BUDGET_GB
        try:
            v = float(os.getenv("TRAFFIC_BUDGET_GB", "") or default)
        except ValueError:
            v = default
        return max(0.2, min(v, 10_000.0)) * GB

    @property
    def on_render(self) -> bool:
        return self.host == LEGACY_HOST or bool(os.getenv("RENDER"))

    # --- состояние --------------------------------------------------------------------------------

    @property
    def st(self) -> dict:
        if self.b is not None and getattr(self.b, "copy", None) is not None:
            cs = self.b.copy.st
            st = cs.get("traffic")
            if not isinstance(st, dict):
                st = cs["traffic"] = {}
            owner = st.get("host") or (LEGACY_HOST if st.get("month") else self.host)
            if owner != self.host:  # переехали на другой хостинг: свой счёт у каждого
                store = cs.get("traffic_hosts")
                if not isinstance(store, dict):
                    store = cs["traffic_hosts"] = {}
                st["host"] = owner
                store[owner] = st
                mine = store.pop(self.host, None)
                st = cs["traffic"] = mine if isinstance(mine, dict) else {}
                for h in list(store)[:-4]:  # не копим счета десятков хостингов
                    store.pop(h, None)
            st["host"] = self.host
        else:
            st = self._local
        st.setdefault("month", "")
        st.setdefault("used", 0)
        st.setdefault("hosts", {})
        st.setdefault("days", {})
        st.setdefault("budget_gb", None)  # выставлено командой /traffic budget (иначе из TRAFFIC_BUDGET_GB)
        st.setdefault("prev", None)       # итог прошлого месяца
        st.setdefault("out", 0)           # из них исходящие (Render считает именно их; бюджет — по обоим, с запасом)
        st.setdefault("pace", 0)          # уровень экономии по темпу (переживает перезапуск)
        st.setdefault("pace_at", 0.0)     # когда он менялся
        st.setdefault("up", 0.0)          # секунд работы в этом месяце (Render бесплатно даёт 750 часов на workspace)
        return st

    def budget_bytes(self) -> float:
        v = self.st.get("budget_gb")
        return float(v) * GB if v else self.budget

    # --- учёт -------------------------------------------------------------------------------------

    def note(self, host: str, n: int) -> None:
        """Байты по сайту (из трассировки aiohttp). Только для разбивки «кто ест»."""
        if n <= 0:
            return
        self._session_hosts[host] = self._session_hosts.get(host, 0) + n
        self._session_bytes += n

    def update(self, now: float | None = None) -> int:
        """Перенести накопленное в месячный счёт. Возвращает прирост байт."""
        now = time.time() if now is None else now
        st = self.st
        month = _month(now)
        if st["month"] != month:
            if st["month"]:
                st["prev"] = {"month": st["month"], "used": st["used"]}
            st.update(month=month, used=0, hosts={}, days={}, out=0, pace=0, pace_at=0.0, up=0.0)
            self._last_t = None
        raw = read_netdev(self.netdev)
        if raw is not None and self._last_raw is not None and raw >= self._last_raw:
            delta = raw - self._last_raw
        elif raw is not None and self._last_raw is not None:
            delta = raw  # счётчик сбросился (новый контейнер)
        else:
            delta = self._session_bytes  # не Linux: только то, что видно через aiohttp
        self._last_raw = raw
        out = read_netdev(self.netdev, out_only=True)
        if out is not None and self._last_out is not None:
            st["out"] = int(st.get("out") or 0) + (out - self._last_out if out >= self._last_out else out)
        self._last_out = out
        hosts = st["hosts"]
        for h, n in self._session_hosts.items():
            hosts[h] = hosts.get(h, 0) + n
        if len(hosts) > HOSTS_KEEP:
            st["hosts"] = dict(sorted(hosts.items(), key=lambda x: -x[1])[:HOSTS_KEEP])
        self._session_hosts = {}
        self._session_bytes = 0
        st["used"] = int(st["used"] + delta)
        day = time.strftime("%d", time.gmtime(now))
        st["days"][day] = int(st["days"].get(day, 0) + delta)
        if self._last_t is not None and now > self._last_t:
            st["up"] = float(st.get("up") or 0) + min(now - self._last_t, 600.0)
        self._last_t = now
        self._proc += int(delta)
        self._samples.append((now, self._proc))
        self._samples = [x for x in self._samples if now - x[0] <= PACE_WINDOW]
        self._pace_step(now)
        return delta

    # --- темп -------------------------------------------------------------------------------------

    def rate(self, now: float | None = None) -> float | None:
        """Сколько байт в секунду бот тратит сейчас (по последним часам работы в нынешнем режиме). None — мало данных."""
        now = time.time() if now is None else now
        since = float(self.st.get("pace_at") or 0)
        pts = [x for x in self._samples if x[0] >= since and now - x[0] <= PACE_WINDOW]
        if len(pts) < 2 or pts[-1][0] - pts[0][0] < PACE_MIN:
            return None
        return max(0.0, (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0]))

    def allowed_rate(self, now: float | None = None) -> float:
        """Сколько байт в секунду можно тратить до конца месяца, чтобы уложиться в бюджет."""
        now = time.time() if now is None else now
        return max(0.0, self.budget_bytes() - self.st["used"]) / max(3600.0, month_end(now) - now)

    def pace(self, now: float | None = None) -> float | None:
        """Темп сейчас, а пока новый режим меряется — последний измеренный."""
        r = self.rate(now)
        return self.last_rate if r is None else r

    def pace_projected(self, now: float | None = None) -> float | None:
        """Сколько выйдет за месяц, если бот проработает до конца месяца с нынешним темпом."""
        now = time.time() if now is None else now
        r = self.pace(now)
        return None if r is None else self.st["used"] + r * max(0.0, month_end(now) - now)

    def _pace_step(self, now: float) -> None:
        """Регулятор: темп выше допустимого — экономим сильнее; вдвое больший темп влезает с запасом — слабее.
        Шаг не чаще раза в 20 минут: сначала меряем, как подействовал новый режим."""
        st = self.st
        r = self.rate(now)
        if r is None:
            return
        self.last_rate = r
        need, lvl = self.allowed_rate(now), int(st.get("pace") or 0)
        if r > need and lvl < 3:
            st["pace"], st["pace_at"] = lvl + 1, now
        elif lvl > 0 and 2 * r < need * PACE_DOWN:
            st["pace"], st["pace_at"] = lvl - 1, now

    # --- план -------------------------------------------------------------------------------------

    def projected(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        return self.st["used"] / month_fraction(now)

    def level(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        budget = self.budget_bytes()
        used = self.st["used"]
        if used >= budget:
            return 4
        if used >= 0.92 * budget:
            return 3
        ratio = self.projected(now) / budget
        pace = min(3, int(self.st.get("pace") or 0))
        for limit, lvl in LEVELS:
            if ratio < limit:
                return max(lvl, pace)
        return 3

    def factor(self, now: float | None = None) -> int:
        return LEVEL_FACTOR[self.level(now)]

    def allow(self, feature: str, now: float | None = None) -> bool:
        """Можно ли сейчас тяжёлую функцию (видео эфиров, разведчик…)."""
        off_at = HEAVY_OFF.get(feature)
        return off_at is None or self.level(now) < off_at

    async def sleep(self, base: float, cap: int | None = None) -> None:
        """asyncio.sleep с учётом экономии: base × множитель (cap — не больше чем во столько раз)."""
        f = self.factor()
        await asyncio.sleep(base * (min(f, cap) if cap else f))

    def runs_out(self, now: float | None = None) -> str | None:
        """Какого числа кончится бюджет при нынешнем темпе (None — хватит до конца месяца)."""
        now = time.time() if now is None else now
        used, budget = float(self.st["used"]), self.budget_bytes()
        frac = month_fraction(now)
        t = time.gmtime(now)
        days_in = calendar.monthrange(t.tm_year, t.tm_mon)[1]
        per_day = used / max(frac * days_in, 1.0)
        r = self.pace(now)
        if r is not None:  # темп «сейчас» точнее среднего, если бот работал не весь месяц
            per_day = max(per_day, r * 86400)
        if per_day <= 0 or max(self.projected(now), self.pace_projected(now) or 0) <= budget:
            return None
        day = min(days_in, int(max(budget - used, 0) / per_day + (t.tm_mday - 1 + t.tm_hour / 24)) + 1)
        return f"{day:02d}.{t.tm_mon:02d}"

    def per_day_left(self, now: float | None = None) -> float:
        """Сколько байт в среднем можно тратить в оставшиеся дни месяца."""
        now = time.time() if now is None else now
        t = time.gmtime(now)
        days_in = calendar.monthrange(t.tm_year, t.tm_mon)[1]
        left_days = max(1.0, days_in - t.tm_mday + 1 - (t.tm_hour * 3600 + t.tm_min * 60) / 86400)
        return max(0.0, self.budget_bytes() - self.st["used"]) / left_days

    # --- тексты -----------------------------------------------------------------------------------

    def status_dict(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        st = self.st
        lvl = self.level(now)
        hosts = sorted(st["hosts"].items(), key=lambda x: -x[1])
        seen = sum(n for _, n in hosts) or 1
        return {"month": st["month"], "used": st["used"], "budget": self.budget_bytes(), "projected": self.projected(now),
                "level": lvl, "level_name": LEVEL_NAME[lvl], "factor": LEVEL_FACTOR[lvl],
                "per_day_left": self.per_day_left(now), "out": int(st.get("out") or 0),
                "up_h": float(st.get("up") or 0) / 3600,
                "rate_h": None if self.pace(now) is None else self.pace(now) * 3600,
                "allowed_h": self.allowed_rate(now) * 3600, "pace_projected": self.pace_projected(now),
                "runs_out": self.runs_out(now),
                "hosts": [{"host": h, "share": round(n / seen, 3), "bytes": n} for h, n in hosts[:8]],
                "days": st["days"], "prev": st.get("prev")}

    def text(self, now: float | None = None) -> str:
        d = self.status_dict(now)
        head = ("📶 <b>Трафик за месяц</b> (Render бесплатно даёт 5 ГБ, дальше сервис спит до 1-го числа)"
                if self.on_render else f"📶 <b>Трафик за месяц</b> на хостинге «{html.escape(self.host)}»")
        lines = [head,
                 f"Потрачено: <b>{gb(d['used'])}</b> из бюджета {gb(d['budget'])}",
                 f"Прогноз на месяц при таком темпе: {gb(d['projected'])}"
                 + (f" — бюджета хватит до {d['runs_out']}" if d["runs_out"] else " — хватит до конца месяца"),
                 f"Режим: <b>{d['level_name']}</b>"
                 + ("" if d["level"] == 0 else " — тяжёлые циклы реже, видео эфиров выключено"),
                 f"Можно тратить в среднем: {gb(d['per_day_left'])} в сутки до конца месяца"]
        if d["rate_h"] is not None:
            lines.append(f"🧭 Темп сейчас: <b>{d['rate_h'] / MB:.1f} МБ/ч</b>, чтобы уложиться — до {d['allowed_h'] / MB:.1f} МБ/ч"
                         + (f"; если так до конца месяца — {gb(d['pace_projected'])}" if d["pace_projected"] else ""))
        else:
            lines.append("🧭 Темп «сейчас» бот покажет через 20 минут работы")
        if self.on_render and d["up_h"] >= 1:
            lines.append(f"⏱ Работал на Render в этом месяце: {d['up_h']:.0f} ч из бесплатных 750 (один сервис круглые "
                         "сутки — 744 ч, второй бесплатный сервис уже не влезет)")
        if d["out"]:
            lines.append(f"Из них исходящий (его Render считает точно): {gb(d['out'])}. Бюджет бот считает по обоим "
                         "направлениям — с запасом, на случай если Render считает и ответы на запросы бота")
        fo = getattr(self.b, "failover", None) if self.b is not None else None
        lease = getattr(fo, "last_lease", None)
        if fo is not None and getattr(fo, "on", False) and lease is not None and not lease.legacy:
            other = lease.standby(time.time() if now is None else now)
            lines.append(f"🔋 Запасная копия «{html.escape(other)}» на месте: если трафик кончается, бот сам переедет "
                         "туда и вернётся 1-го числа (/host)" if other and other != fo.me else
                         "🔋 Запасной копии нет: при нехватке трафика бот только экономит (README → «🖥 Запасной хостинг»)")
        if d["hosts"]:
            lines.append("\n<b>Кто ест трафик</b> (доли запросов бота):")
            for h in d["hosts"]:
                lines.append(f"• {h['host']}: {h['share'] * 100:.0f}%")
        if d.get("prev"):
            lines.append(f"\nПрошлый месяц ({d['prev']['month']}): {gb(d['prev']['used'])}")
        if self.b is not None and isinstance(self.b.copy.st.get("traffic_hosts"), dict):
            for h, other in self.b.copy.st["traffic_hosts"].items():
                if isinstance(other, dict) and other.get("month") == d["month"]:
                    lines.append(f"Хостинг «{html.escape(h)}» в этом месяце: {gb(other.get('used') or 0)}")
        lines.append("\n<i>Цифра бота может отличаться от Render на 10–20%. Если в Render (Dashboard → Billing) "
                     "больше — напиши /traffic used 3.2 (сколько там ГБ), бот подстроится. Бюджет: /traffic budget 4</i>")
        return "\n".join(lines)

    def short_line(self, now: float | None = None) -> str:
        """Одна строка для ежедневного отчёта (только Render: на других хостингах лимита нет)."""
        if not self.on_render:
            return ""
        d = self.status_dict(now)
        tail = f"кончится ~{d['runs_out']}" if d["runs_out"] else "хватит до конца месяца"
        return (f"📶 Трафик Render: {gb(d['used'])} из {gb(d['budget'])}, {tail}"
                + ("" if d["level"] == 0 else f" · режим {d['level_name']}") + " · /traffic")

    def level_change_text(self, now: float | None = None) -> str | None:
        """Сообщение, когда режим экономии сменился (None — не менялся)."""
        lvl = self.level(now)
        prev, self._last_level = self._last_level, lvl
        if prev is None or prev == lvl:
            return None
        d = self.status_dict(now)
        if lvl > prev:
            return (f"📶 <b>Экономлю трафик: {d['level_name']}</b>\nПотрачено {gb(d['used'])} из {gb(d['budget'])}, "
                    f"при таком темпе за месяц выйдет {gb(max(d['projected'], d['pace_projected'] or 0))}. Сканер, новости и кошельки проверяю реже, "
                    "тяжёлое (видео эфиров, разведчик) выключаю, открытые сделки веду как обычно. Подробно: /traffic")
        return f"📶 Трафик в норме, режим: {d['level_name']}. Подробно: /traffic"


# --- трассировка aiohttp: кто сколько качает ---------------------------------------------------------

def _host(url) -> str:
    try:
        return urlsplit(str(url)).hostname or "?"
    except Exception:
        return "?"


async def _on_chunk(session, ctx, params) -> None:
    m = _meter
    if m is not None:
        m.note(getattr(ctx, "host", "?"), len(params.chunk))


async def _on_request_start(session, ctx, params) -> None:
    ctx.host = _host(params.url)
    m = _meter
    if m is not None:
        m.note(ctx.host, 400 + len(str(params.url)))  # заголовки запроса и ответа, грубо


async def _on_request_chunk(session, ctx, params) -> None:
    m = _meter
    if m is not None:
        m.note(getattr(ctx, "host", "?"), len(params.chunk))


def trace_config() -> aiohttp.TraceConfig:
    tc = aiohttp.TraceConfig()
    tc.on_request_start.append(_on_request_start)
    tc.on_request_chunk_sent.append(_on_request_chunk)
    tc.on_response_chunk_received.append(_on_chunk)
    return tc


def install(meter: Traffic) -> None:
    """Все aiohttp-сессии процесса (ccxt, aiogram, новости, Solana, ИИ) сообщают свои байты счётчику."""
    global _meter
    _meter = meter
    cls = aiohttp.ClientSession
    if getattr(cls, "_traffic_patched", False):
        return
    orig = cls.__init__

    def __init__(self, *args, **kwargs):
        tcs = list(kwargs.get("trace_configs") or [])
        tcs.append(trace_config())
        kwargs["trace_configs"] = tcs
        orig(self, *args, **kwargs)

    cls.__init__ = __init__
    cls._traffic_patched = True


async def traffic_loop(b: ArbitrageBot) -> None:
    """Раз в 2 минуты: учесть трафик, при смене режима — сообщить владельцу, сохранить отложенный бэкап."""
    from .telegram_bot import BACKUP_MIN_GAP_SEC
    while True:
        await asyncio.sleep(120)
        b._beats["traffic"] = time.time()
        try:
            b.traffic.update()
            text = b.traffic.level_change_text()
            if text:
                await b.notify(text)
            if getattr(b, "_backup_pending", False) and time.time() - b._last_backup >= BACKUP_MIN_GAP_SEC:
                await b._backup_now()
        except Exception:
            log.exception("Учёт трафика")


def set_used(meter: Traffic, gb_used: float, now: float | None = None) -> None:
    """Подстроиться под цифру из Render (Dashboard → Billing): сколько ГБ уже потрачено в этом месяце."""
    meter.update(now)
    meter.st["used"] = int(max(0.0, gb_used) * GB)


def register(b: ArbitrageBot) -> None:
    from aiogram.filters import Command, CommandObject
    from aiogram.types import Message

    @b.dp.message(Command("traffic", "трафик"))
    async def cmd_traffic(message: Message, command: CommandObject) -> None:
        if not b._allowed(message):
            return
        uid = message.from_user.id if message.from_user else None
        args = (command.args or "").replace(",", ".").split()
        tr = b.traffic
        if args and args[0] in ("used", "budget"):
            if b.owner_id is not None and not b.is_owner(uid):
                await b._send(message.chat.id, "Это может только владелец бота.")
                return
            try:
                val = float(args[1])
            except (IndexError, ValueError):
                await b._send(message.chat.id, "Напиши число в ГБ, например: /traffic used 3.2 или /traffic budget 4")
                return
            if args[0] == "used":
                set_used(tr, val)
            else:
                if not 0.2 <= val <= 10_000:
                    await b._send(message.chat.id, "Бюджет — от 0.2 до 10000 ГБ")
                    return
                tr.st["budget_gb"] = val
            b.copy.changes += 1
            await b._backup_now()
        else:
            tr.update()
        await b._send(message.chat.id, tr.text())
