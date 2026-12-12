"""v65: 🖥 бот возвращается на Render сам (заявка не стирается бэкапом) + ручное переключение /host."""

import asyncio
import time

from bot import failover as fo_mod
from bot.failover import FREE, Lease, decide_leader, decide_waiter, month_of, parse
from tests.test_failover_v50 import FakeBot, Tg, make


def run(coro):
    return asyncio.run(coro)


def leader(me, prio, caption_fn):
    f = make(me, prio)
    f.role = "leader"
    tg = Tg(caption_fn(f))
    b = FakeBot(tg, f)
    b.backup.refresh_fn = lambda: f.refresh(tg)
    return f, tg, b


def test_backup_save_does_not_wipe_render_claim():
    now = time.time()
    wisp, tg, b = leader("wispbyte", 2, lambda f: f.caption(now=now - 60))
    assert run(wisp.beat(b, now=now - 30)) == "keep"  # обычная отметка, заявки ещё нет
    lease = parse(tg.caption)
    render = make("render", 1)
    claim = Lease(lease.holder, lease.prio, lease.ts, "render", 1, now - 5)
    tg.caption = render.caption(lease.holder, now=lease.ts, claim=claim)  # Render вернулся и просит место
    run(b.backup.save({"version": 4, "n": 1}))  # запасная сохраняет бэкап сразу после заявки
    after = parse(tg.caption)
    assert after.holder == "wispbyte" and after.claim == "render"  # раньше здесь заявка стиралась
    assert run(wisp.beat(b, now=now)) == "yield" and b.yielded  # и запасная уступает место


def test_resting_render_is_visible_and_auto_brings_it_back():
    now = time.time()
    month = month_of(now)
    wisp, tg, b = leader("wispbyte", 2, lambda f: f.caption(now=now - 60, rest={"render": month}))
    render = make("render", 1)
    lease = parse(tg.caption)
    assert decide_waiter(lease, "render", 1, now) == "wait"  # отдыхает из-за трафика — сам не просит

    sleeps = []

    async def sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 1:
            raise asyncio.CancelledError

    try:
        run(render.wait_turn(tg, sleep=sleep, clock=lambda: now))
    except asyncio.CancelledError:
        pass
    seen = parse(tg.caption).seen(now)
    assert "render" in seen  # v65: отдыхающая копия всё равно отмечается «я на месте»
    text = run(fo_mod.host_action(SimpleBot(b), 6069246522, "auto"))
    assert "Автоматический режим" in text and "заберёт работу" in text
    lease = parse(tg.caption)
    assert not lease.rest and not lease.pinned(now)
    assert decide_waiter(lease, "render", 1, now) == "claim"  # теперь Render просит место → вернётся


class SimpleBot(FakeBot):
    """FakeBot + то, что нужно host_action."""

    def __init__(self, fb):  # noqa: D107 — оборачиваем уже созданный FakeBot
        self.__dict__.update(fb.__dict__)

    def is_owner(self, uid):
        return uid == 6069246522


def test_move_to_wispbyte_pins_it_and_render_does_not_take_back():
    now = time.time()
    render, tg, b = leader("render", 1, lambda f: f.caption(now=now - 60, sb=("wispbyte", 2, now - 120)))
    sb = SimpleBot(b)

    async def flow():
        text = await fo_mod.host_action(sb, 6069246522, "mv", "wispbyte")
        assert "Переношу бота на «wispbyte»" in text
        assert sb.yielded and render.role == "yielding" and render.release_needed
        await render.release(sb)  # finally в ArbitrageBot.run
        render._stop.cancel()

    run(flow())
    lease = parse(tg.caption)
    assert lease.holder == FREE and lease.claim == "wispbyte" and lease.pinned(now) == "wispbyte"
    assert decide_waiter(lease, "wispbyte", 2, now) == "take"
    assert decide_waiter(lease, "render", 1, now) == "wait"
    # wispbyte стал ведущим: закрепление переносится в его отметки, Render не просит место
    wisp = make("wispbyte", 2)
    wisp.role, wisp.last_lease = "leader", lease
    lease2 = parse(wisp.backup_caption())
    assert lease2.holder == "wispbyte" and lease2.pinned(now) == "wispbyte"
    assert decide_waiter(lease2, "render", 1, now) == "wait"
    old_claim = Lease("wispbyte", 2, now, "render", 1, now, pin="wispbyte", pin_month=month_of(now))
    assert decide_leader(old_claim, "wispbyte", 2, now - 10, now) == "keep"  # закреплено — не уступает
    assert wisp.handover_reason(SimpleBot(b), lease2, now) is None


def test_move_refuses_unseen_copy_without_force():
    now = time.time()
    render, tg, b = leader("render", 1, lambda f: f.caption(now=now - 60))
    sb = SimpleBot(b)
    text = run(fo_mod.host_action(sb, 6069246522, "mv", "wispbyte"))
    assert "не отмечалась" in text and "/host wispbyte force" in text and not sb.yielded
    assert "только владелец" in run(fo_mod.host_action(sb, 1, "mv", "wispbyte"))
    assert "Имя копии" in run(fo_mod.host_action(sb, 6069246522, "mv", "Р@nder"))


def test_pin_here_and_primary_claim_wins_again_after_auto():
    now = time.time()
    wisp, tg, b = leader("wispbyte", 2, lambda f: f.caption(now=now - 60))
    sb = SimpleBot(b)
    text = run(fo_mod.host_action(sb, 6069246522, "mv", "wispbyte"))
    assert "Закрепил бота на «wispbyte»" in text and not sb.yielded
    lease = parse(tg.caption)
    assert lease.pinned(now) == "wispbyte" and decide_waiter(lease, "render", 1, now) == "wait"
    run(fo_mod.host_action(sb, 6069246522, "auto"))
    assert decide_waiter(parse(tg.caption), "render", 1, now) == "claim"
    assert "Режим: автоматический" in run(fo_mod.host_action(sb, 6069246522, "chk"))


def test_host_command_shows_switch_help(bot_env):
    from tests.test_telegram_flow import send

    b, session = bot_env

    async def flow():
        await send(b, "/host")
        assert "/host auto" in session.sent[-1][1] and "/host render" in session.sent[-1][1]

    run(flow())
