"""🖥 Резервный хостинг (v50): бот сам переезжает на запасной сервер, когда основной умер, и возвращается обратно.

Зачем. Бесплатный Render усыпляет сервис до 1-го числа, если кончились 5 ГБ трафика. Можно держать вторую копию
бота на другом бесплатном хостинге (например, Wispbyte) — она ждёт и включается сама, если основная пропала.

Главная опасность — две копии сразу. Тогда обе читают Telegram (конфликт getUpdates) и обе торгуют одними ключами
(двойные покупки). Поэтому работает ровно одна копия — «ведущая», остальные ждут. Как они договариваются:

1. 💓 Ведущая раз в 2 минуты пишет отметку в подпись закреплённого бэкапа (он и так лежит в чате владельца):
   «#hb render 1 1763550000» — кто работает, его приоритет и время. Это один маленький запрос — почти без трафика.
2. ⏳ Запасная раз в минуту читает подпись. Отметка свежая — ждёт и ничего не делает (ни бирж, ни Telegram-команд).
   Отметки нет дольше 8 минут — основная умерла: запасная пишет своё имя, через пару секунд перепроверяет
   (вдруг одновременно проснулась ещё одна) и запускается. Состояние (демо-счета, настройки, журнал сделок)
   берёт из того же бэкапа — как после обычного перезапуска.
3. 🏠 Основная вернулась (например, 1-го числа Render снова работает). У неё приоритет выше (меньше число),
   поэтому она не запускается сразу, а ставит «заявку» (#claim). Запасная видит заявку, сохраняет бэкап,
   пишет «свободно» (#hb - …) и засыпает обратно. Основная видит «свободно» и запускается. Без двойной работы.
4. 🛡 Если что-то пошло не так и всё же работают две — ведущая на каждом шаге проверяет, не записал ли кто-то
   своё имя новее её отметки, и тогда уступает сама.
5. 🔋 v52: переезд ДО того, как кончился трафик. Запасная копия раз в 10 минут пишет «я на месте» (#sb wispbyte 2 …).
   Если на основной трафик месяца почти кончился (потрачено ≥ 90% бюджета, или ≥ 50% и режим «сильная экономия»), а запасная
   на месте — основная сама передаёт ей работу и помечает себя «отдыхает до конца месяца» (#rest render 2026-11).
   Так бот не работает вполсилы и Render не засыпает до 1-го числа. 1-го числа основная сама забирает работу обратно.
   Если запасная пропадёт — отдыхающая всё равно включится (лучше вполсилы, чем никак).

Настройка (переменные окружения или файл .env на запасном хостинге):
    HOST_NAME          имя копии: render / wispbyte / … (на Render — «render» само)
    FAILOVER_PRIORITY  1 — основная (по умолчанию на Render), 2 — запасная (по умолчанию в остальных местах)
    FAILOVER=0         выключить (по умолчанию включено; без запасной копии ничего не меняется)
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramUnauthorizedError

from .cloud import (BACKUP_CAPTION, BACKUP_FILENAME, OLD_BACKUP_FILENAMES, cloud_port, public_url, self_ping_loop,
                    set_status, start_health_server)

if TYPE_CHECKING:
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

HB_SEC = 120          # как часто ведущая копия ставит отметку
STALE_SEC = 8 * 60    # нет отметки дольше — ведущая считается умершей
LEGACY_STALE_SEC = 40 * 60  # бэкап без отметки (бот v49 и старше): судим по времени последней правки
WAIT_SEC = 60         # как часто запасная копия проверяет отметку
SETTLE_SEC = 6        # пауза перед перепроверкой после захвата (вдруг проснулись две запасные сразу)
FREE = "-"            # «свободно»: ведущая сама уступила место
# Локальные файлы состояния: после переезда с другого хостинга они устарели — берём свежий бэкап
LOCAL_STATE_FILES = ("demo.json", "settings.json", "trading.json", "copytrade.json", "subscribers.json")

SB_EVERY_SEC = 10 * 60   # запасная копия напоминает «я на месте» не чаще
SB_FRESH_SEC = 25 * 60   # отметка запасной свежая — ей можно передать работу
HANDOVER_LEVEL = 2       # 📶 режим «сильная экономия ×4» — пора переезжать
HANDOVER_USED = 0.9      # …или потрачено ≥ 90% бюджета месяца
HANDOVER_MIN_USED = 0.5  # по прогнозу — только когда уже потрачена половина (в начале месяца прогноз шумный)

HB_RE = re.compile(r"#hb (\S+) (\d+) (\d+)")
CLAIM_RE = re.compile(r"#claim (\S+) (\d+) (\d+)")
SB_RE = re.compile(r"#sb (\S+) (\d+) (\d+)")
REST_RE = re.compile(r"#rest (\S+) (\d{4}-\d{2})")
PIN_RE = re.compile(r"#pin (\S+) (\d{4}-\d{2})")  # 📌 v65: владелец закрепил копию командой /host (до конца месяца)


def month_of(ts: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


def _env(env=None):
    return os.environ if env is None else env


def host_name(env=None) -> str:
    """Имя этой копии: HOST_NAME, на Render — «render», иначе имя машины (коротко, только буквы и цифры)."""
    env = _env(env)
    raw = (env.get("HOST_NAME") or "").strip() or ("render" if env.get("RENDER") else socket.gethostname())
    name = re.sub(r"[^a-z0-9_.]+", "", raw.lower().replace("-", "_"))[:20]
    return name if name and name != FREE else "host"


def priority(env=None) -> int:
    """Чем меньше, тем главнее. Render — 1 (основной), остальные — 2 (запасные), если не задано явно."""
    env = _env(env)
    default = 1 if env.get("RENDER") else 2
    try:
        return max(1, min(int(env.get("FAILOVER_PRIORITY") or default), 9))
    except ValueError:
        return default


def enabled(env=None) -> bool:
    return (_env(env).get("FAILOVER") or "1").strip().lower() not in ("0", "false", "no", "off", "нет")


@dataclass
class Lease:
    holder: str              # кто ведущий (FREE — место свободно)
    prio: int
    ts: float                # когда ведущий ставил отметку
    claim: str = ""          # кто из более главных просит место
    claim_prio: int = 0
    claim_ts: float = 0.0
    legacy: bool = False     # подписи с отметкой нет (старый бот): ts — время последней правки бэкапа
    sb: str = ""             # 🔋 запасная копия, которая ждёт (последняя отметившаяся)
    sb_prio: int = 0
    sb_ts: float = 0.0
    rest: dict = field(default_factory=dict)  # 🔋 {копия: месяц} — отдыхает до конца месяца (кончился трафик)
    pin: str = ""            # 📌 владелец сам выбрал копию (/host имя)
    pin_month: str = ""

    def resting(self, host: str, now: float) -> bool:
        return self.rest.get(host) == month_of(now)

    def pinned(self, now: float) -> str:
        """Копия, закреплённая владельцем в этом месяце ('' — автоматический режим)."""
        return self.pin if self.pin and self.pin_month == month_of(now) else ""

    def seen(self, now: float) -> dict[str, float]:
        """Какие ждущие копии недавно отмечались: {имя: когда}. По заявке (#claim) и «я на месте» (#sb)."""
        out: dict[str, float] = {}
        if self.claim and self.claim != FREE and now - self.claim_ts < SB_FRESH_SEC:
            out[self.claim] = self.claim_ts
        if self.sb and now - self.sb_ts < SB_FRESH_SEC:
            out[self.sb] = max(self.sb_ts, out.get(self.sb, 0.0))
        return out

    def standby(self, now: float) -> str:
        """Свежая запасная копия, которой можно передать работу ('' — нет)."""
        return self.sb if self.sb and now - self.sb_ts < SB_FRESH_SEC else ""


def _ts(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, datetime):
        return v.timestamp()
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse(caption: str | None, msg_ts: float = 0.0) -> Lease | None:
    """Отметка из подписи бэкапа. Нет отметки — «старый» бэкап (судим по времени правки), нет и времени — None."""
    m = HB_RE.search(caption or "")
    if not m:
        return Lease("?", 0, msg_ts, legacy=True) if msg_ts else None
    lease = Lease(m.group(1), int(m.group(2)), float(m.group(3)))
    c = CLAIM_RE.search(caption or "")
    if c:
        lease.claim, lease.claim_prio, lease.claim_ts = c.group(1), int(c.group(2)), float(c.group(3))
    s = SB_RE.search(caption or "")
    if s:
        lease.sb, lease.sb_prio, lease.sb_ts = s.group(1), int(s.group(2)), float(s.group(3))
    lease.rest = {h: m for h, m in REST_RE.findall(caption or "")}
    p = PIN_RE.search(caption or "")
    if p:
        lease.pin, lease.pin_month = p.group(1), p.group(2)
    return lease


def decide_waiter(lease: Lease | None, me: str, prio: int, now: float) -> str:
    """Что делать копии, которая ещё не работает: take (запускаться) | claim (просить место) | wait (ждать)."""
    if lease is None:
        return "take"  # бэкапа нет — новая установка, никого нет
    if lease.legacy:
        return "take" if now - lease.ts > LEGACY_STALE_SEC else "wait"
    if lease.holder == me:
        return "take"  # это мы и были (перезапуск или обновление)
    if lease.holder == FREE:
        mine = not lease.claim or lease.claim == me or now - lease.claim_ts > STALE_SEC
        return "take" if mine else "wait"
    if now - lease.ts > STALE_SEC:
        return "take"
    pin = lease.pinned(now)
    if pin and pin != me:
        return "wait"  # 📌 владелец сам выбрал другую копию — место не просим, даже если мы главнее
    if (prio < lease.prio or pin == me) and not lease.resting(me, now):  # 🔋 отдыхаем до конца месяца — не просим
        return "claim"
    return "wait"


def decide_leader(lease: Lease | None, me: str, prio: int, last_write: float, now: float) -> str:
    """Что делать работающей копии: keep (работать дальше) | taken (кто-то занял место) | yield (уступить главной)."""
    if lease is None or lease.legacy:
        return "keep"
    if lease.holder not in (me, FREE) and lease.ts > last_write + 1:
        return "taken"
    if lease.claim and lease.claim != me and now - lease.claim_ts < STALE_SEC:
        pin = lease.pinned(now)
        if pin == lease.claim or (lease.claim_prio < prio and pin != me):
            return "yield"
    return "keep"


def drop_local_state(data_dir: Path) -> int:
    """Удалить устаревшие локальные файлы состояния (после переезда с другого хостинга). Возвращает, сколько удалено."""
    n = 0
    for name in LOCAL_STATE_FILES:
        p = data_dir / name
        try:
            if p.exists():
                p.unlink()
                n += 1
        except OSError as e:
            log.warning("Не удалось удалить %s: %s", p, e)
    return n


def _ago(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec} с" if sec < 120 else (f"{sec // 60} мин" if sec < 7200 else f"{sec // 3600} ч")


class Failover:
    def __init__(self, chat_id: int | None, env=None) -> None:
        self.chat_id = chat_id
        self.me = host_name(env)
        self.prio = priority(env)
        self.on = enabled(env) and chat_id is not None
        self.role = "starting"           # starting | waiting | leader | yielding
        self.prev_holder: str | None = None  # кто работал до нас (для сообщения «переехал»)
        self.waited_sec = 0.0
        self.last_write = 0.0
        self.last_lease: Lease | None = None
        self.reason = ""
        self.release_needed = False  # уступаем главной копии: перед сном сохранить бэкап и написать «свободно»
        self.handover_to = ""        # 🔋 передаём работу запасной (кончается трафик)
        self.rest: dict = {}         # 🔋 {копия: месяц} для подписи при передаче
        self.pin_set: str | None = None  # 📌 при передаче: None — как было, "" — снять, "имя" — закрепить
        self._stop: asyncio.Task | None = None

    # --- подпись бэкапа ---------------------------------------------------------------------------

    def caption(self, holder: str | None = None, now: float | None = None, claim: Lease | None = None,
                sb: tuple[str, int, float] | None = None, rest: dict | None = None, pin: str | None = None) -> str:
        """Подпись закреплённого бэкапа: обычный текст + кто работает + машинная отметка.
        Отметки запасной копии (#sb) и «отдыхает» (#rest) переносятся из последней прочитанной подписи."""
        now = time.time() if now is None else now
        wall = time.time()
        holder = self.me if holder is None else holder
        human = ("🖥 Сейчас бот работает на: " + holder) if holder != FREE else "🖥 Бот переезжает на другой хостинг…"
        human += time.strftime(" · отметка %H:%M UTC", time.gmtime(now))
        tag = f"#hb {holder} {self.prio if holder == self.me else (claim.prio if claim else 0)} {int(now)}"
        if claim is not None and claim.claim:
            tag += f" #claim {claim.claim} {claim.claim_prio} {int(claim.claim_ts)}"
        last = self.last_lease
        if sb is None and last is not None and last.sb and last.sb != holder and wall - last.sb_ts < SB_FRESH_SEC:
            sb = (last.sb, last.sb_prio, last.sb_ts)
        if sb is not None:
            tag += f" #sb {sb[0]} {sb[1]} {int(sb[2])}"
        rest = dict(last.rest if last is not None else {}) if rest is None else rest
        for h, m in sorted(rest.items()):
            if m == month_of(wall):  # прошлый месяц — уже не отдыхает
                tag += f" #rest {h} {m}"
        if any(m == month_of(wall) for m in rest.values()):
            human += "\n🔋 Отдыхает до 1-го числа (кончается трафик): " + ", ".join(
                sorted(h for h, m in rest.items() if m == month_of(wall)))
        if pin is None:
            pin = self.pin_set if self.pin_set is not None else (last.pinned(wall) if last is not None else "")
        if pin:
            tag += f" #pin {pin} {month_of(wall)}"
            human += f"\n📌 Закреплено вручную: {pin} (/host auto — снять)"
        return f"{BACKUP_CAPTION}\n{human}\n{tag}"

    def _carry_claim(self, now: float) -> Lease | None:
        """Свежая заявка другой копии из последней прочитанной подписи — её нельзя стирать своей отметкой.
        (До v65 запасная копия при каждом сохранении бэкапа затирала заявку Render, и он не мог вернуться.)"""
        last = self.last_lease
        if last is None or not last.claim or last.claim in (self.me, FREE) or now - last.claim_ts >= STALE_SEC:
            return None
        return last

    def backup_caption(self) -> str:
        """Для TelegramBackup.save: при каждом сохранении бэкапа подпись = свежая отметка ведущего."""
        if self.role == "yielding":
            return self.yield_caption()
        self.last_write = time.time()
        return self.caption(now=self.last_write, claim=self._carry_claim(self.last_write))

    async def refresh(self, bot) -> None:
        """Перед сохранением бэкапа: свежая подпись, чтобы перенести в новую чужую заявку/отметки (v65)."""
        if self.on and self.role == "leader":
            await self.read(bot)

    def yield_caption(self) -> str:
        """Подпись «место свободно». 🔋 При передаче из-за трафика место — именно запасной, а мы отдыхаем."""
        if self.handover_to:
            now = time.time()
            return self.caption(FREE, claim=Lease(FREE, 0, now, self.handover_to, 0, now), rest=self.rest,
                                pin=self.pin_set)
        return self.caption(FREE, claim=self.last_lease)

    async def read(self, bot) -> tuple[Lease | None, int | None]:
        chat = await bot.get_chat(self.chat_id)
        p = chat.pinned_message
        if not p or not p.document or p.document.file_name not in (BACKUP_FILENAME, *OLD_BACKUP_FILENAMES):
            return None, None
        lease = parse(p.caption, _ts(p.edit_date) or _ts(p.date))
        self.last_lease = lease
        return lease, p.message_id

    async def _edit(self, bot, message_id: int, caption: str) -> None:
        try:
            await bot.edit_message_caption(chat_id=self.chat_id, message_id=message_id, caption=caption)
        except Exception as e:
            if "not modified" not in str(e):
                raise

    # --- ожидание (запасная копия) ----------------------------------------------------------------

    async def wait_turn(self, bot, sleep=asyncio.sleep, clock=time.time, on_wait=None) -> None:
        """Ждать, пока не наша очередь работать. Ничего не торгует и не читает команды — только подпись бэкапа."""
        if not self.on:
            self.role = "leader"
            return
        started, fails, announced = clock(), 0, False
        while True:
            try:
                lease, mid = await self.read(bot)
                fails = 0
            except TelegramUnauthorizedError:
                raise  # токен неверный — main.py покажет страницу с подсказкой
            except Exception as e:
                fails += 1
                log.warning("Резерв: не могу прочитать отметку (%s), попытка %d", e, fails)
                if fails >= 3:  # без Telegram бот всё равно не работает — не держим его взаперти
                    break
                await sleep(WAIT_SEC)
                continue
            now = clock()
            act = decide_waiter(lease, self.me, self.prio, now)
            if act == "take":
                if lease is not None and not lease.legacy and lease.holder != FREE:
                    self.prev_holder = lease.holder
                elif lease is not None and lease.holder == FREE:
                    self.prev_holder = "?"
                if mid is None:
                    break
                await self._edit(bot, mid, self.caption(now=now))
                self.last_write = now
                await sleep(SETTLE_SEC + random.random() * 4)
                try:
                    again, _ = await self.read(bot)
                except Exception:
                    again = None
                if again is None or again.legacy or again.holder == self.me:
                    break
                log.info("Резерв: одновременно проснулась копия %s — уступаю", again.holder)
                continue
            if act == "claim" and mid is not None and lease is not None:
                if lease.claim != self.me or now - lease.claim_ts > HB_SEC:
                    claim = Lease(lease.holder, lease.prio, lease.ts, self.me, self.prio, now)
                    await self._edit(bot, mid, self.caption(lease.holder, now=lease.ts, claim=claim))
                    log.info("Резерв: %s главнее — прошу место у %s", self.me, lease.holder)
            elif (act == "wait" and mid is not None and lease is not None and not lease.legacy
                  and lease.holder not in (FREE, self.me)
                  and (lease.sb != self.me or now - lease.sb_ts > SB_EVERY_SEC)):
                # 🔋 «я на месте»: ведущая увидит, что работу есть кому передать (кончится трафик или /host имя).
                # v65: отмечаемся и когда отдыхаем — чтобы /host показывал, что копия жива и её можно вернуть
                try:
                    await self._edit(bot, mid, self.caption(lease.holder, now=lease.ts, claim=lease,
                                                            sb=(self.me, self.prio, now)))
                except Exception as e:
                    log.info("Резерв: отметка «я на месте» не поставлена: %s", e)
            if not announced:
                announced = True
                self.role = "waiting"
                who = lease.holder if lease and not lease.legacy else "другой хостинг"
                log.info("Резерв: работает %s, копия %s (приоритет %d) ждёт", who, self.me, self.prio)
                set_status("starting", f"Запасная копия «{self.me}»: ждёт (сейчас работает {who})",
                           ["Это нормально: работает только одна копия бота. Эта включится сама, если основная пропадёт "
                            "больше чем на 8 минут."])
                if on_wait is not None:
                    await on_wait()
            await sleep(WAIT_SEC)
        self.role = "leader"
        self.waited_sec = clock() - started
        log.info("Резерв: копия %s ведущая (до неё работал: %s)", self.me, self.prev_holder or "никто")

    @property
    def moved(self) -> bool:
        """Переехали с другого хостинга: локальные файлы устарели, а владельцу стоит сказать."""
        return self.prev_holder not in (None, self.me)

    def moved_text(self) -> str:
        if self.prio == 1 and self.prev_holder == "?":
            return (f"🖥 <b>Бот вернулся на основной хостинг «{self.me}»</b>. Запасная копия сохранила бэкап и уснула — "
                    "демо-счета, настройки и журнал на месте. Подробно: /host")
        if self.prev_holder == "?":
            return (f"🖥 <b>Бот переехал на хостинг «{self.me}»</b>: прошлая копия сама уступила место (команда /host "
                    "или кончился трафик) и сохранила бэкап — демо-счета, настройки и журнал на месте. Подробно: /host")
        return (f"🖥 <b>Бот переехал на хостинг «{self.me}»</b>: копия «{self.prev_holder}» не отвечала "
                f"{STALE_SEC // 60}+ мин (например, кончился лимит) или уступила место. Демо-счета, настройки и журнал "
                "взяты из бэкапа (последние минуты до остановки могли не успеть сохраниться). Когда основная вернётся, "
                "бот сам переедет обратно. Подробно: /host")

    # --- ведущая копия ----------------------------------------------------------------------------

    async def beat(self, b: ArbitrageBot, now: float | None = None) -> str:
        """Отметка ведущего. Возвращает решение: keep | taken | yield."""
        if self.role == "yielding":
            return "yield"  # уже уступили — больше ничего не пишем (сторож мог перезапустить цикл)
        if not self.on or b.backup is None:
            return "keep"
        if b.backup.message_id is None:
            await b._backup_now()  # бэкапа ещё нет — создаём (подпись с отметкой поставит backup_caption)
            return "keep"
        lease, _mid = await self.read(b.bot)
        now = time.time() if now is None else now
        act = decide_leader(lease, self.me, self.prio, self.last_write, now)
        if act == "keep":
            why = self.handover_reason(b, lease, now)
            if why:
                return await self.hand_over(b, lease, why, now)
            await self._edit(b.bot, b.backup.message_id, self.caption(now=now, claim=self._carry_claim(now)))
            self.last_write = now
            return act
        other = (lease.holder if act == "taken" else lease.claim) if lease else "?"
        self.reason = other
        self.role = "yielding"
        self.release_needed = act == "yield"  # «taken»: место уже заняли — подпись не трогаем
        log.warning("Резерв: %s → уступаю место копии %s", act, other)
        b.yielded = True
        text = (f"🖥 <b>Передаю работу копии «{other}»</b> (основной хостинг снова в строю). Сохраняю бэкап, "
                "эта копия засыпает и включится сама, если та пропадёт.") if act == "yield" else \
            (f"🖥 <b>Копия «{other}» заняла место</b> — эта связь с Telegram пропадала. Чтобы не работать вдвоём, "
             "эта копия засыпает.")
        try:
            await b.notify(text)
        except Exception:
            pass
        await b.dp.stop_polling()
        return act

    # --- 🔋 переезд до того, как кончился трафик -------------------------------------------------

    def handover_reason(self, b, lease: Lease | None, now: float) -> str | None:
        """Пора передать работу запасной копии? → почему (None — работаем дальше)."""
        tr = getattr(b, "traffic", None)
        if tr is None or lease is None or lease.legacy or not self.on:
            return None
        if lease.pinned(now):
            return None  # 📌 владелец сам выбрал, где работать, — трафик его выбор не отменяет
        other = lease.standby(now)
        if not other or other == self.me or lease.resting(other, now):
            return None  # запасной нет, или у неё самой кончился трафик — переезжать некуда
        try:
            lvl = tr.level(now)
            budget = tr.budget_bytes()
            used = float(tr.st["used"])
        except Exception:
            return None
        if budget and (used >= HANDOVER_USED * budget or (lvl >= HANDOVER_LEVEL and used >= HANDOVER_MIN_USED * budget)):
            from .traffic import gb
            return (f"потрачено {gb(used)} трафика из {gb(budget)}, при таком темпе до конца месяца не хватит")
        return None

    async def hand_over(self, b, lease: Lease, why: str, now: float) -> str:
        """Передать работу запасной копии и отдыхать до конца месяца."""
        other = lease.standby(now)
        self.pin_set = None
        self.rest = {**lease.rest, self.me: month_of(now)}
        self.handover_to = other
        self.reason = other
        self.role = "yielding"
        self.release_needed = True
        b.yielded = True
        log.warning("Резерв: %s → передаю работу копии %s", why, other)
        try:
            await b.notify(f"🔋 <b>Передаю работу запасной копии «{other}»</b>: {why}. Так бот продолжит работать в "
                           f"полную силу, а «{self.me}» не уснёт до 1-го числа. Демо, настройки и журнал — в бэкапе. "
                           f"1-го числа «{self.me}» сама заберёт работу обратно. Подробно: /host")
        except Exception:
            pass
        await b.dp.stop_polling()
        return "yield"

    async def release(self, b: ArbitrageBot) -> None:
        """Уступить место: последний бэкап и подпись «свободно» (её ждёт главная копия)."""
        if b.backup is None:
            return
        self.role = "yielding"
        try:
            await b.backup.save(b._state())
            if b.backup.message_id:
                await self._edit(b.bot, b.backup.message_id, self.yield_caption())
        except Exception as e:
            log.warning("Резерв: не удалось освободить место: %s", e)

    # --- 📌 ручное управление (/host) ---------------------------------------------------------------

    async def _write(self, b, caption: str, now: float) -> None:
        await self._edit(b.bot, b.backup.message_id, caption)
        self.last_write = now
        self.last_lease = parse(caption)

    def _ready(self, b) -> str | None:
        if not self.on:
            return "🖥 Резервный хостинг выключен (FAILOVER=0 или не задан ALLOWED_USER_IDS) — переключать нечего."
        if self.role != "leader":
            return "🖥 Эта копия сейчас уступает место — подожди минуту и проверь /host."
        if b.backup is None or b.backup.message_id is None:
            return "🖥 Бэкапа в Telegram ещё нет — отметку некуда записать. Подожди пару минут (/host)."
        return None

    async def pin_here(self, b, now: float | None = None) -> str:
        """📌 Работать здесь до конца месяца: другие копии место не просят, трафик работу не переносит."""
        now = time.time() if now is None else now
        lease, _ = await self.read(b.bot)
        rest = {h: m for h, m in (lease.rest if lease else {}).items() if h != self.me}
        await self._write(b, self.caption(now=now, pin=self.me, rest=rest), now)
        return (f"📌 <b>Закрепил бота на «{self.me}»</b> до конца месяца: другие копии ждут и не забирают работу "
                f"(но если «{self.me}» пропадёт больше чем на {STALE_SEC // 60} мин — запасная всё равно включится). "
                "Вернуть автоматический режим: /host auto")

    async def auto(self, b, now: float | None = None) -> str:
        """🤖 Снять закрепление и «отдых»: главная копия (Render) сама заберёт работу, если она на месте."""
        now = time.time() if now is None else now
        lease, _ = await self.read(b.bot)
        await self._write(b, self.caption(now=now, claim=self._carry_claim(now), pin="", rest={}), now)
        main = self.prio == 1
        seen = lease.seen(now) if lease else {}
        tail = ("Эта копия — основная, остаётся здесь." if main else
                ("Основная копия на месте — заберёт работу в течение 1–3 минут, бот сам напишет."
                 if seen else "Основная копия пока не отмечалась: как только она запустится, заберёт работу сама."))
        return "🤖 <b>Автоматический режим</b>: закрепление и «отдых из-за трафика» сняты. " + tail

    async def move_to(self, b, target: str, force: bool = False, now: float | None = None) -> str:
        """➡️ Перенести работу на копию target: сохраняем бэкап, пишем «свободно для target», эта копия засыпает."""
        now = time.time() if now is None else now
        target = target.strip().lower()
        if not re.fullmatch(r"[a-z0-9_.]{1,20}", target) or target == FREE:
            return "🖥 Имя копии — латиница/цифры, например: <code>/host render</code> или <code>/host wispbyte</code>"
        if target == self.me:
            return await self.pin_here(b, now)
        lease, _ = await self.read(b.bot)
        seen = lease.seen(now) if lease else {}
        if target not in seen and not force:
            known = ", ".join(sorted(seen)) or "ни одна"
            return (f"⚠️ Копия «{target}» не отмечалась последние {SB_FRESH_SEC // 60} мин (на месте: {known}). "
                    f"Если перенести, а её нет — бот простоит ~{STALE_SEC // 60} мин, потом эта копия вернётся сама.\n"
                    f"Всё равно перенести: <code>/host {target} force</code>")
        self.rest = {h: m for h, m in (lease.rest if lease else {}).items() if h != target}
        self.pin_set = target
        self.handover_to = target
        self.reason = target
        self.role = "yielding"
        self.release_needed = True
        b.yielded = True
        log.warning("Резерв: владелец переносит работу на %s", target)
        self._stop = asyncio.create_task(self._stop_soon(b))  # из обработчика — отдельной задачей, после ответа
        return (f"➡️ <b>Переношу бота на «{target}»</b> и закрепляю там до конца месяца. Сохраняю бэкап, эта копия "
                f"(«{self.me}») засыпает. Через 1–2 минуты «{target}» напишет, что работает. Проверить: /host\n"
                "Вернуть автоматический режим: /host auto")

    @staticmethod
    async def _stop_soon(b, delay: float = 2.0) -> None:
        await asyncio.sleep(delay)  # ответ владельцу успевает уйти до остановки
        await b.dp.stop_polling()

    def known_hosts(self, now: float) -> list[str]:
        lease = self.last_lease
        names = {self.me}
        if lease is not None and not lease.legacy:
            names |= set(lease.seen(now)) | {h for h, m in lease.rest.items() if m == month_of(now)}
            if lease.pinned(now):
                names.add(lease.pinned(now))
        if self.prev_holder and self.prev_holder != "?":
            names.add(self.prev_holder)
        names.discard(FREE)
        names.discard("?")
        return sorted(names, key=lambda h: (h != "render", h))

    async def check_text(self, b, now: float | None = None) -> str:
        """🔄 Свежая проверка: прочитать подпись бэкапа прямо сейчас и показать, кто где."""
        try:
            await self.read(b.bot)
        except Exception as e:
            return self.status_text(now) + f"\n⚠️ Не смог перечитать отметку: {e}"
        return self.status_text(now)

    def status_text(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not self.on:
            return "🖥 Резервный хостинг выключен (FAILOVER=0 или не задан ALLOWED_USER_IDS)."
        lines = [f"🖥 <b>Хостинг</b>: эта копия — <b>{self.me}</b> "
                 f"({'основная' if self.prio == 1 else 'запасная'}, приоритет {self.prio}), роль: {self.role}"]
        if self.last_write:
            lines.append(f"Последняя отметка «я работаю»: {_ago(now - self.last_write)} назад")
        if self.moved:
            lines.append(f"Переехала сюда с «{self.prev_holder}» (ждала {_ago(self.waited_sec)}).")
        lease = self.last_lease
        if lease is not None and not lease.legacy:
            other = lease.standby(now)
            lines.append(f"🔋 Запасная копия: <b>{other}</b> на месте (отметилась {_ago(now - lease.sb_ts)} назад) — "
                         "если здесь кончится трафик, передам ей работу сам" if other and other != self.me else
                         "🔋 Запасная копия не отмечалась — если кончится трафик, переехать некуда (README → "
                         "«🖥 Запасной хостинг»)")
            resting = sorted(h for h, m in lease.rest.items() if m == month_of(now))
            if resting:
                lines.append("Отдыхает до 1-го числа (кончился трафик): " + ", ".join(resting)
                             + " — вернуть: /host auto")
            for h, ts in sorted(lease.seen(now).items()):
                if h != self.me:
                    lines.append(f"👀 Копия <b>{h}</b> на месте и ждёт (отметилась {_ago(now - ts)} назад)")
            pin = lease.pinned(now)
            lines.append(f"📌 Закреплено вручную: <b>{pin}</b> до конца месяца (/host auto — снять)" if pin else
                         "🤖 Режим: автоматический — основная копия забирает работу сама, когда она на месте")
        lines.append("Если настроен запасной хостинг (README → «🖥 Запасной хостинг»), копия там включится сама, когда "
                     f"эта пропадёт больше чем на {STALE_SEC // 60} мин, и уступит место, когда основная вернётся.")
        lines.append("Команды: <code>/host render</code> — перенести на Render · <code>/host wispbyte</code> — на "
                     "запасной · <code>/host auto</code> — автоматически · <code>/host</code> — проверить")
        return "\n".join(lines)


def host_keyboard(fo: Failover, now: float | None = None):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    now = time.time() if now is None else now
    rows = []
    for h in fo.known_hosts(now):
        label = (f"📌 Закрепить здесь ({h})" if h == fo.me else f"➡️ Перенести на {h}")
        rows.append([InlineKeyboardButton(text=label, callback_data=f"hs:mv:{h}")])
    rows.append([InlineKeyboardButton(text="🤖 Авто", callback_data="hs:auto"),
                 InlineKeyboardButton(text="🔄 Проверить", callback_data="hs:chk")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def standby(token: str, fo: Failover) -> str | None:
    """Для main.py: дождаться своей очереди. Пока ждём — держим /health (хостинг видит, что сервис жив)
    и самопинг на Render (иначе бесплатный сервис уснёт и не заметит, что пора работать).
    🔁 На запасном хостинге заодно ставим обновления с GitHub → "restart" (main.py перезапустит процесс)."""
    from aiogram import Bot

    from . import gitupdate

    bot = Bot(token)
    held: list = []
    upd = asyncio.create_task(gitupdate.watch()) if gitupdate.enabled() else None

    async def on_wait() -> None:
        port = cloud_port()
        if port:
            held.append(await start_health_server(port))
            if public_url():
                held.append(asyncio.create_task(self_ping_loop(public_url())))

    wait = asyncio.create_task(fo.wait_turn(bot, on_wait=on_wait))
    try:
        if upd is not None:
            await asyncio.wait({wait, upd}, return_when=asyncio.FIRST_COMPLETED)
            if upd.done() and not wait.done():
                wait.cancel()
                return "restart"
        await wait
        return None
    finally:
        for t in (wait, upd):
            if t is not None and not t.done():
                t.cancel()
        for h in held:
            if isinstance(h, asyncio.Task):
                h.cancel()
            else:
                await h.cleanup()
        await bot.session.close()


async def failover_loop(b: ArbitrageBot) -> None:
    """Ведущая копия: отметка раз в 2 минуты; если надо уступить — останавливает бота (main.py вернёт его в ожидание)."""
    fo = b.failover
    while True:
        # запасная копия смотрит чаще: заявку вернувшейся основной надо заметить быстро (v65)
        await asyncio.sleep(HB_SEC if fo.prio == 1 else WAIT_SEC)
        b._beats["failover"] = time.time()
        try:
            if await fo.beat(b) != "keep":
                await asyncio.Event().wait()  # не выходим: сторож перезапустил бы цикл; бот сейчас остановится
        except Exception as e:
            log.warning("Резерв: отметка не поставлена: %s", e)


async def host_action(b: ArbitrageBot, user_id: int | None, action: str, arg: str = "", force: bool = False) -> str:
    """Общий обработчик /host и кнопок: chk | auto | mv."""
    fo = b.failover
    if action == "chk":
        return await fo.check_text(b)
    if not b.is_owner(user_id):
        return "🖥 Переключать хостинг может только владелец."
    why = fo._ready(b)
    if why:
        return why
    try:
        if action == "auto":
            return await fo.auto(b)
        return await fo.move_to(b, arg, force=force)
    except Exception as e:
        log.warning("Резерв: /host %s %s: %s", action, arg, e)
        return f"⚠️ Не получилось: {e}. Попробуй ещё раз через минуту."


def register(b: ArbitrageBot) -> None:
    from aiogram import F
    from aiogram.filters import Command, CommandObject
    from aiogram.types import CallbackQuery, Message

    @b.dp.message(Command("host", "хост"))
    async def cmd_host(message: Message, command: CommandObject) -> None:
        if not b._allowed(message):
            return
        args = (command.args or "").lower().split()
        uid = message.from_user.id if message.from_user else None
        if not args or args[0] in ("check", "проверить", "проверка", "status"):
            text = await host_action(b, uid, "chk")
        elif args[0] in ("auto", "авто"):
            text = await host_action(b, uid, "auto")
        else:
            text = await host_action(b, uid, "mv", args[0], force=any(a in ("force", "!", "да") for a in args[1:]))
        await b._send(message.chat.id, text, host_keyboard(b.failover) if b.failover.on and not b.yielded else None)

    @b.dp.callback_query(F.data.startswith("hs:"))
    async def cb_host(cb: CallbackQuery) -> None:
        if not b._allowed_user(cb.from_user.id):
            await cb.answer()
            return
        await cb.answer()
        parts = (cb.data or "").split(":", 2)
        chat_id = cb.message.chat.id if cb.message else cb.from_user.id
        text = await host_action(b, cb.from_user.id, parts[1], parts[2] if len(parts) > 2 else "")
        await b._send(chat_id, text, host_keyboard(b.failover) if b.failover.on and not b.yielded else None)
