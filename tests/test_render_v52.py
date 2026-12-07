"""v52: 🔋 переезд на запасной хостинг ДО того, как кончился трафик Render, + учёт исходящего трафика, прогноз «хватит
до …» и длинный опрос Telegram."""

import asyncio
import time
from types import SimpleNamespace

from bot import failover as fo_mod
from bot import traffic as tm
from bot.failover import FREE, Lease, decide_waiter, month_of, parse
from tests.test_failover_v50 import Clock, FakeBot, Tg, make


class Meter:
    """Простой счётчик трафика для ведущей копии."""

    def __init__(self, level=0, used=0.0, budget=4 * tm.GB):
        self.lvl, self.used, self.budget = level, used, budget
        self.st = {"used": used}

    def level(self, now=None):
        return self.lvl

    def budget_bytes(self):
        return self.budget


def leader(me, prio, tg_caption_fn, clock, meter):
    f = make(me, prio)
    f.role = "leader"
    tg = Tg(tg_caption_fn(clock))
    b = FakeBot(tg, f)
    b.traffic = meter
    return f, tg, b


# --- разбор отметок ---------------------------------------------------------------------------------------

def test_caption_carries_standby_and_rest_marks():
    now = time.time()
    f = make("raven", 2)
    month = month_of(now)
    cap = f.caption(now=now, sb=("render", 1, now - 30), rest={"render": month, "old": "2020-01"})
    lease = parse(cap)
    assert (lease.sb, lease.sb_prio, int(lease.sb_ts)) == ("render", 1, int(now - 30))
    assert lease.rest == {"render": month} and lease.resting("render", now) and not lease.resting("raven", now)
    assert "Отдыхает до 1-го числа" in cap and "old" not in cap
    assert lease.standby(now) == "render" and lease.standby(now + fo_mod.SB_FRESH_SEC + 1) == ""
    # следующая подпись (обычная отметка ведущей) переносит обе отметки из прочитанной
    f.last_lease = lease
    again = parse(f.caption(now=now + 120))
    assert again.sb == "render" and again.rest == {"render": month} and again.holder == "raven"
    assert len(cap) < 1024  # лимит подписи документа в Telegram


def test_resting_primary_does_not_claim_until_next_month():
    now = time.time()
    month = month_of(now)
    lease = Lease("raven", 2, now - 60, rest={"render": month})
    assert decide_waiter(lease, "render", 1, now) == "wait"
    assert decide_waiter(Lease("raven", 2, now - 60, rest={"render": "2000-01"}), "render", 1, now) == "claim"
    # запасная пропала — отдыхающая всё равно включается (лучше вполсилы, чем никак)
    assert decide_waiter(Lease("raven", 2, now - fo_mod.STALE_SEC - 5, rest={"render": month}), "render", 1, now) == "take"


# --- запасная отмечается «я на месте» ---------------------------------------------------------------------

def test_standby_announces_itself_without_breaking_leader_mark():
    clock = Clock(time.time())
    tg = Tg(make("render", 1).caption(now=clock.t))
    raven = make("raven", 2)
    n = {"i": 0}

    async def sleep(sec):
        await clock.sleep(sec)
        n["i"] += 1
        if n["i"] == 1:
            tg.caption = make("render", 1).caption(now=clock.t)  # ведущая жива и отмечается
        if n["i"] >= 3:
            raise asyncio.CancelledError

    try:
        asyncio.run(raven.wait_turn(tg, sleep=sleep, clock=clock))
    except asyncio.CancelledError:
        pass
    lease = parse(tg.caption)
    assert lease.holder == "render" and lease.prio == 1 and lease.sb == "raven" and raven.role == "waiting"
    marks = [e for e in tg.edits if "#sb raven" in e]
    assert len(marks) == 2  # раз в 10 минут, а не каждую минуту… но после затирания ведущей — снова
    # ведущая при своей отметке не стирает «я на месте»
    render = make("render", 1)
    render.role = "leader"
    b = FakeBot(tg, render)
    b.traffic = Meter()
    assert asyncio.run(render.beat(b, now=clock.t)) == "keep"
    assert parse(tg.caption).sb == "raven"


# --- переезд, когда кончается трафик ----------------------------------------------------------------------

def test_no_handover_without_standby_or_when_traffic_ok():
    clock = Clock(time.time())
    render, tg, b = leader("render", 1, lambda c: make("render", 1).caption(now=c.t - 120), clock, Meter(level=3))
    assert asyncio.run(render.beat(b, now=clock.t)) == "keep" and not b.yielded  # запасной нет — экономим
    tg.caption = make("render", 1).caption(now=clock.t, sb=("raven", 2, clock.t - 60))
    b.traffic = Meter(level=1, used=1 * tm.GB)
    assert asyncio.run(render.beat(b, now=clock.t)) == "keep" and not b.yielded  # трафик в норме
    b.traffic = Meter(level=2, used=0.3 * tm.GB)
    assert asyncio.run(render.beat(b, now=clock.t)) == "keep" and not b.yielded  # начало месяца: прогноз шумный


def test_full_handover_cycle_render_to_raven_and_back_next_month():
    clock = Clock(time.time())
    month = month_of(clock.t)
    sb_cap = lambda c: make("render", 1).caption(now=c.t - 120, sb=("raven", 2, c.t - 60))  # noqa: E731
    render, tg, b = leader("render", 1, sb_cap, clock, Meter(level=2, used=3.3 * tm.GB))
    # 1) Render видит: трафик почти кончился, запасная на месте → передаёт работу
    assert asyncio.run(render.beat(b, now=clock.t)) == "yield"
    assert b.yielded and b.stopped and render.release_needed and render.handover_to == "raven"
    assert any("Передаю работу запасной" in n and "raven" in n for n in b.notes)
    asyncio.run(render.release(b))  # finally в ArbitrageBot.run
    lease = parse(tg.caption)
    assert lease.holder == FREE and lease.claim == "raven" and lease.resting("render", clock.t)
    # 2) Render снова в ожидании: место не его — ждёт; Raven забирает
    assert decide_waiter(lease, "render", 1, clock.t) == "wait"
    raven = make("raven", 2)
    asyncio.run(raven.wait_turn(tg, sleep=clock.sleep, clock=clock))
    lease = parse(tg.caption)
    assert raven.role == "leader" and lease.holder == "raven" and lease.resting("render", clock.t)
    # 3) Raven работает: обычная отметка не теряет «render отдыхает»; Render место не просит
    rb = FakeBot(tg, raven)
    rb.traffic = Meter(level=0, budget=100 * tm.GB)
    assert asyncio.run(raven.beat(rb, now=clock.t + 120)) == "keep"
    assert parse(tg.caption).rest == {"render": month}
    assert decide_waiter(parse(tg.caption), "render", 1, clock.t + 130) == "wait"
    # 4) даже если Render отметился «я на месте», Raven не отдаёт работу отдыхающей копии
    tg.caption = raven.caption(now=clock.t + 200, sb=("render", 1, clock.t + 200))
    rb.traffic = Meter(level=4, used=100 * tm.GB, budget=100 * tm.GB)
    assert asyncio.run(raven.beat(rb, now=clock.t + 240)) == "keep" and not rb.yielded
    # 5) наступил новый месяц: «отдыхает» больше не действует — Render просит место
    next_month = clock.t + 32 * 86400
    stale = Lease("raven", 2, next_month - 60, rest={"render": month})
    assert decide_waiter(stale, "render", 1, next_month) == "claim"


def test_host_and_traffic_text_explain_standby(bot_env):
    b, _ = bot_env
    now = time.time()
    b.failover.last_lease = parse(b.failover.caption(now=now, sb=("raven", 2, now - 60)))
    assert "raven" in b.failover.status_text(now) and "передам ей работу" in b.failover.status_text(now)
    assert "raven" in b.traffic.text()
    b.failover.last_lease = None
    b.failover.last_lease = parse(b.failover.caption(now=now))
    assert "не отмечалась" in b.failover.status_text(now)


# --- учёт трафика -----------------------------------------------------------------------------------------

NETDEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0
  eth0: {rx} 10 0 0 0 0 0 0 {tx} 10 0 0 0 0 0 0
"""


def test_outbound_counted_separately(tmp_path):
    p = tmp_path / "dev"
    p.write_text(NETDEV.format(rx=1000, tx=100))
    assert tm.read_netdev(str(p)) == 1100 and tm.read_netdev(str(p), out_only=True) == 100
    meter = tm.Traffic(None, netdev=str(p), host="render")
    p.write_text(NETDEV.format(rx=901000, tx=50100))
    meter.update()
    assert meter.st["used"] == 950000 and meter.st["out"] == 50000
    assert "исходящий" in meter.text()


def test_runs_out_forecast():
    meter = tm.Traffic(None, netdev="/нет", host="render")
    t = time.gmtime()
    mid = time.mktime((t.tm_year, t.tm_mon, 10, 12, 0, 0, 0, 0, 0)) - time.timezone
    meter.st.update(month=tm._month(mid), used=int(3.9 * tm.GB))  # 3.9 ГБ за 9.5 дня из бюджета 4 ГБ
    day = meter.runs_out(mid)
    assert day and day.startswith("10.")  # кончится уже 10-го
    meter.st["used"] = int(0.5 * tm.GB)
    assert meter.runs_out(mid) is None
    assert "хватит до конца месяца" in meter.text(mid)


def test_long_polling_timeout():
    from bot import telegram_bot as tb

    assert tb.POLL_TIMEOUT_SEC == 50


def test_traffic_text_without_failover_object():
    b = SimpleNamespace(copy=SimpleNamespace(st={}))
    meter = tm.Traffic(b, netdev="/нет", host="raven")
    assert "raven" in meter.text()


# --- общие тикеры: новости и приложение не качают все пары заново -----------------------------------------

def test_tickers_shared_and_coalesced(monkeypatch):
    from bot import scanner as sc

    calls = {"n": 0}

    async def download(self, name, ex):
        calls["n"] += 1
        await asyncio.sleep(0.01)
        return {"BTC/USDT": {"bid": 1, "ask": 2, "n": calls["n"]}}

    monkeypatch.setattr(sc.Scanner, "_download_tickers", download)
    monkeypatch.setattr(sc, "TICKERS_SHARE_SEC", 0.05)
    s = sc.Scanner.__new__(sc.Scanner)
    s._tickers, s._tickers_wait = {}, {}

    async def flow():
        a, b = await asyncio.gather(s._fetch_spot_tickers("bybit", None), s._fetch_spot_tickers("bybit", None))
        assert a is b and calls["n"] == 1  # два одновременных запроса — одна загрузка
        await s._fetch_spot_tickers("bybit", None, max_age=30)
        assert calls["n"] == 1  # свежие — из памяти
        await s._fetch_spot_tickers("bybit", None, max_age=0)
        assert calls["n"] == 2  # сканер всегда берёт свежие
        await asyncio.sleep(0.1)
        assert "bybit" not in s._tickers  # из памяти удалены (512 МБ)

    asyncio.run(flow())


def test_tickers_error_reaches_all_waiters(monkeypatch):
    from bot import scanner as sc

    async def download(self, name, ex):
        await asyncio.sleep(0.01)
        raise RuntimeError("биржа недоступна")

    monkeypatch.setattr(sc.Scanner, "_download_tickers", download)
    s = sc.Scanner.__new__(sc.Scanner)
    s._tickers, s._tickers_wait = {}, {}

    async def flow():
        res = await asyncio.gather(s._fetch_spot_tickers("bingx", None), s._fetch_spot_tickers("bingx", None),
                                   return_exceptions=True)
        assert all(isinstance(r, RuntimeError) for r in res) and not s._tickers_wait

    asyncio.run(flow())


def test_daily_report_has_traffic_line(bot_env, monkeypatch):
    b, _ = bot_env
    monkeypatch.setenv("RENDER", "true")
    line = b.traffic.short_line()
    assert line.startswith("📶 Трафик Render") and "/traffic" in line
    assert "📶 Трафик Render" in b.report_text()
    monkeypatch.delenv("RENDER")
    assert tm.Traffic(None, netdev="/нет", host="raven").short_line() == ""
