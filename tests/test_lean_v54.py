"""v54: методы API Telegram тоже собираются при первом вызове (−~30 МБ), кэш DexScreener не копит просроченное."""

import time

from tests.test_lean_v53 import run

CHECK = r"""
import bot
from bot import aiogram_lite
import aiogram.methods
from bot.memory import rss_mb
from pydantic import BaseModel
def walk(c):
    for s in c.__subclasses__():
        yield s
        yield from walk(s)
ms = [c for c in walk(BaseModel) if c.__module__.startswith("aiogram.methods")]
built = sum(1 for c in ms if c.__pydantic_complete__)
print(aiogram_lite._installed, len(ms), built, int(rss_mb()))
"""


def test_methods_are_deferred_and_memory_lower():
    installed, total, built, mb = run(CHECK).split()
    assert installed == "True" and int(total) > 150
    assert int(built) <= 12, built  # раньше при импорте собирались все ~470
    assert int(mb) < 110, mb  # v53: ~118 МБ после импорта бота


def test_full_mode_still_builds_everything():
    out = run(CHECK, AIOGRAM_FULL="1").split()
    assert out[0] == "False" and int(out[2]) > 150


def test_dex_cache_drops_expired(monkeypatch):
    import asyncio

    from bot import dex as dexm

    c = dexm.DexClient()
    now = time.time()
    for i in range(80):
        c._cache[f"old{i}"] = (now - 1, {})

    class Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return {"pairs": []}

    class Sess:
        closed = False

        def get(self, url, timeout=None):
            return Resp()

    c._session = Sess()
    asyncio.run(c._get("https://x/new"))
    assert list(c._cache) == ["https://x/new"]  # просроченное выкинуто
    assert asyncio.run(c._get("https://x/new")) == {"pairs": []}
