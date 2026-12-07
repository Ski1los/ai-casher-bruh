"""v53: лёгкий aiogram (модели Telegram собираются при первом использовании: −~90 МБ памяти и −1 с на старте)
и проверка обновлений по ETag."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import aiogram_lite, updater

ROOT = Path(__file__).resolve().parent.parent

CHECK_ALL = r"""
import bot
from bot import aiogram_lite
assert aiogram_lite._installed, "лёгкий aiogram не включился"
from bot.memory import rss_mb
mb = rss_mb()  # не ru_maxrss: Linux переносит его из родителя (процесс pytest) через fork/exec
import aiogram.types as T, aiogram.methods as M
from pydantic import BaseModel
bad = []
for mod in (T, M):
    for name in mod.__all__:
        c = getattr(mod, name)
        if not (isinstance(c, type) and issubclass(c, BaseModel)) or name in ("TelegramObject",
                "MutableTelegramObject", "TelegramMethod"):
            continue
        def deep(k, c=c):  # pydantic достраивает модель, глядя на 5 кадров вверх — как внутри бота
            if k:
                return deep(k - 1)
            c.__pydantic_validator__.validate_python
            c.__pydantic_serializer__.to_python
        try:
            deep(8)
        except Exception as e:
            bad.append(f"{name}: {e}"[:200])
print(round(mb), len(bad))
print("\n".join(bad[:5]))
"""


def run(code, **env):
    # чистое окружение: другие тесты могли оставить переменные (как будто бот на другом хостинге и т. п.)
    full = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    full.update(PYTHONPATH=str(ROOT), **env)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, env=full, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout


def test_every_telegram_model_builds_lazily():
    """Каждый тип и метод Telegram (их ~620) собирается при первом использовании — ни один не сломан."""
    head, *rest = run(CHECK_ALL).split("\n")
    mb, bad = head.split()
    assert bad == "0", rest
    assert int(mb) < 140  # было ~182 МБ после импорта бота


def test_lite_saves_memory_vs_full():
    code = "import bot.telegram_bot; from bot.memory import rss_mb; print(int(rss_mb()))"
    lite = int(run(code).strip())
    full = int(run(code, AIOGRAM_FULL="1").strip())
    assert full - lite > 40, (lite, full)


def test_self_check_and_installed_in_tests():
    assert aiogram_lite._installed and aiogram_lite.self_check()
    assert aiogram_lite.install() is True  # повторный вызов ничего не ломает


def test_update_check_uses_etag():
    hits = []

    async def cloud_py(request):
        hits.append(request.headers.get("If-None-Match"))
        if request.headers.get("If-None-Match") == '"v1"':
            return web.Response(status=304)
        return web.Response(text='BOT_VERSION = "99"\n', headers={"ETag": '"v1"'})

    async def main():
        app = web.Application()
        app.router.add_get("/bot/cloud.py", cloud_py)
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                url = str(server.make_url("/bot/cloud.py"))
                return await updater.check(s, url), await updater.check(s, url)
        finally:
            await server.close()

    updater.UPDATE.update(latest=None, etag=None)
    try:
        first, second = asyncio.run(main())
        assert first == second == "99" and hits == [None, '"v1"']  # второй раз — 304, без тела
    finally:
        updater.UPDATE.update(latest=None, etag=None, error=None)
