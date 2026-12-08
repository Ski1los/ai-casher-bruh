"""🔁 Самообновление через git — для запасного хостинга (Wispbyte и т. п.), где нет Deploy Hook, как у Render.

Копия бота, скачанная туда кнопкой Clone (папка с .git), раз в 15 минут спрашивает GitHub, нет ли нового коммита.
Есть — скачивает его (git), при изменении requirements.txt доставляет библиотеки (pip) и перезапускает себя.
Если доставить библиотеки не вышло — откатывается на прежнюю версию, чтобы не сломаться.

Работает, только если задан HOST_NAME (запасной хостинг) и это не Render; выключить — GIT_UPDATE=0.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import sys
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CHECK_SEC = 15 * 60
FIRST_CHECK_SEC = 120
GIT_TIMEOUT = 120
PIP_TIMEOUT = 900


def enabled(env=None, root: Path = ROOT) -> bool:
    env = os.environ if env is None else env
    flag = (env.get("GIT_UPDATE") or "").strip()
    host = (env.get("HOST_NAME") or "").strip().lower()
    if flag == "0" or env.get("RENDER") or host == "render":
        return False  # Render обновляется своим Deploy Hook (/update)
    if flag != "1" and not host:
        return False  # обычный компьютер: сами ничего не скачиваем
    return (root / ".git").exists() and shutil.which("git") is not None


async def _run(*args: str, root: Path = ROOT, limit: float = GIT_TIMEOUT) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(*args, cwd=str(root), stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT,
                                             env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    try:
        out, _ = await asyncio.wait_for(p.communicate(), limit)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        return 124, "не уложился во время"
    return p.returncode or 0, (out or b"").decode(errors="replace").strip()


async def _rev(ref: str, root: Path = ROOT) -> str:
    rc, out = await _run("git", "rev-parse", ref, root=root)
    return out if rc == 0 else ""


async def branch(root: Path = ROOT) -> str:
    env = (os.getenv("GIT_BRANCH") or "").strip()
    if env:
        return env
    rc, out = await _run("git", "rev-parse", "--abbrev-ref", "HEAD", root=root)
    return out if rc == 0 and out and out != "HEAD" else "main"


async def check(root: Path = ROOT) -> str | None:
    """Скачать сведения с GitHub. Есть новый коммит → его номер (короткий), иначе None."""
    rc, out = await _run("git", "fetch", "-q", "origin", await branch(root), root=root)
    if rc:
        raise RuntimeError("git fetch: " + out[-200:])
    head, new = await _rev("HEAD", root), await _rev("FETCH_HEAD", root)
    if not new or new == head:
        return None
    rc, _ = await _run("git", "merge-base", "--is-ancestor", new, head, root=root)
    return None if rc == 0 else new[:7]  # rc 0: у нас уже есть этот коммит (мы впереди)


def _digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


async def pip_install(req: Path, root: Path = ROOT) -> tuple[int, str]:
    cmd = [sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "--disable-pip-version-check"]
    if sys.prefix == sys.base_prefix:
        cmd.append("--user")  # Wispbyte: библиотеки лежат в ~/.local (как ставит панель)
    return await _run(*cmd, "-r", str(req), root=root, limit=PIP_TIMEOUT)


async def apply(root: Path = ROOT) -> tuple[bool, str]:
    """Поставить скачанный коммит (после check). → (успех, текст для человека)."""
    req = root / "requirements.txt"
    before, old = _digest(req), await _rev("HEAD", root)
    rc, out = await _run("git", "merge", "--ff-only", "-q", "FETCH_HEAD", root=root)
    if rc:  # кто-то менял файлы прямо на хостинге или история переписана — берём версию с GitHub как есть
        rc, out = await _run("git", "reset", "-q", "--hard", "FETCH_HEAD", root=root)
    if rc:
        return False, "git не смог обновить файлы: " + out[-200:]
    new = await _rev("HEAD", root)
    if _digest(req) != before:
        rc, out = await pip_install(req, root)
        if rc:
            await _run("git", "reset", "-q", "--hard", old, root=root)
            return False, "не встали библиотеки (откатился на прежнюю версию): " + out[-300:]
    return True, f"{old[:7]} → {new[:7]}"


async def watch(sleep=asyncio.sleep, root: Path = ROOT) -> str:
    """Для ожидающей копии: ждать новый коммит, поставить его → текст (дальше — перезапуск)."""
    failed: set[str] = set()
    await sleep(FIRST_CHECK_SEC)
    while True:
        try:
            sha = await check(root)
            if sha and sha not in failed:
                ok, msg = await apply(root)
                if ok:
                    log.info("Обновление с GitHub: %s — перезапускаюсь", msg)
                    return msg
                failed.add(sha)
                log.warning("Обновление с GitHub не встало: %s", msg)
        except Exception as e:
            log.info("Проверка обновлений (git): %s", e)
        await sleep(CHECK_SEC)


def restart() -> None:
    """Перезапустить процесс бота с новым кодом (тот же процесс — хостинг ничего не замечает)."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except Exception:
            pass
    os.execv(sys.executable, [sys.executable, *sys.argv])
