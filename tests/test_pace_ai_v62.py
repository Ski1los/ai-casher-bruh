"""v62: ровная очередь к DexScreener/GeckoTerminal (меньше 429), снайпер не выкидывает токен из-за 429,
новые бесплатные ИИ (Kilo, Cohere, Inception) и свежие модели Gemini/OpenRouter."""

from __future__ import annotations

import asyncio
import time

from bot import dex as dexmod
from bot.ai import ACCESS, PROVIDERS, endpoints_from_env, pick_model
from bot.dex import DexClient, DexError, pace_group


def test_pace_groups_by_service():
    assert pace_group("https://api.dexscreener.com/tokens/v1/solana/a,b") == "dex"
    assert pace_group("https://api.dexscreener.com/token-boosts/latest/v1") == "dex_slow"
    assert pace_group("https://api.dexscreener.com/token-profiles/latest/v1") == "dex_slow"
    assert pace_group("https://api.geckoterminal.com/api/v2/networks/solana/pools/x/ohlcv/hour") == "gt"
    assert pace_group("https://api.rugcheck.xyz/v1/tokens/x/report/summary") == "rug"
    assert pace_group("http://127.0.0.1:5555/tokens/v1/solana/a") == ""  # свой сервер — без очереди


def test_turn_keeps_pace_and_ban_is_shared(monkeypatch):
    monkeypatch.setitem(dexmod.PACE_SEC, "dex", 0.05)

    async def run():
        d = DexClient()
        t0 = time.monotonic()
        await asyncio.gather(*(d._turn("dex") for _ in range(4)))
        took = time.monotonic() - t0
        assert took >= 0.14  # 4 запроса — ровно по очереди, а не пачкой
        await d._turn("")  # тестовый сервер: без ожидания
        d._ban("gt")
        assert d.throttled == 1 and 19 <= d._banned["gt"] - time.monotonic() <= 21
        d._ban("gt")  # второй 429 подряд — 40 с
        try:
            await d._turn("gt")  # бан дольше WAIT_MAX — сразу честная ошибка, а не зависание
            raise AssertionError("ждали DexError")
        except DexError as e:
            assert "подождать" in str(e)
        d._ban("gt")
        assert d._backoff["gt"] == 80.0  # 20 → 40 → 80: каждый новый 429 — пауза вдвое дольше
        for _ in range(10):
            d._ban("gt")
        assert d._backoff["gt"] == dexmod.BACKOFF_MAX
        await d.close()

    asyncio.run(run())


def test_new_free_ais_need_no_phone_and_pick_free_models():
    for name in ("kilo", "cohere", "inception"):
        assert PROVIDERS[name]["access"] in ACCESS and PROVIDERS[name]["access"] == "nophone"
    eps = endpoints_from_env({"KILO_API_KEY": "k1", "COHERE_API_KEY": "c1", "INCEPTION_API_KEY": "i1"})
    assert [e.provider for e in eps] == ["kilo", "cohere", "inception"]
    assert endpoints_from_env({}) == []  # без ключей — ничего не включаем сами
    assert endpoints_from_env({"CO_API_KEY": "c2"})[0].provider == "cohere"
    ids = ["anthropic/claude-x", "kilo-auto/free", "nvidia/nemotron-3-ultra-550b-a55b:free", "openai/gpt-5"]
    assert pick_model("kilo", ids) == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert pick_model("kilo", ["openai/gpt-5", "kilo-auto/free"]) == "kilo-auto/free"
    assert pick_model("kilo", ["openai/gpt-5"]) is None  # платные не берём
    assert pick_model("cohere", ["command-r-08-2024", "command-a-reasoning-08-2025"]) == "command-a-reasoning-08-2025"
    assert pick_model("openrouter", ["x/paid", "google/gemma-4-31b-it:free", "openrouter/free"]) == \
        "google/gemma-4-31b-it:free"
    from bot.ai import SMALL_MODEL_RE
    assert not SMALL_MODEL_RE.search("gemma-4-31b-it") and SMALL_MODEL_RE.search("llama-3.1-8b-instant")
    assert SMALL_MODEL_RE.search("qwen3-30b-a3b") and not SMALL_MODEL_RE.search("gpt-oss-120b")
    assert PROVIDERS["gemini"]["fallback"][0].startswith("gemini-3")  # 2.5 новым аккаунтам закрыт


def test_sniper_keeps_candidate_when_dex_is_busy():
    from types import SimpleNamespace

    from bot.sniper import CONFIRM_MAX_SEC, CONFIRM_MIN_SEC, Sniper

    async def boom(_mints):
        raise DexError("сервис просит подождать (слишком много запросов), попробуй через минуту")

    st = {"confirmed": [0, 0]}

    class Probe(Sniper):
        @property
        def st(self):
            return st

    sn = Probe.__new__(Probe)
    sn.b = SimpleNamespace(copy=SimpleNamespace(_pairs=boom))
    skipped = []
    sn._skip = lambda sym, why, *a, **k: skipped.append((sym, why))
    sn.last_error = ""
    now = 10_000.0
    sn.confirming = {"MintFresh": {"at": now - CONFIRM_MIN_SEC - 1, "r": {"sym": "NEW", "src": "pulse"}, "c": {}},
                     "MintOld": {"at": now - CONFIRM_MAX_SEC - 1, "r": {"sym": "OLD", "src": "pulse"}, "c": {}}}
    assert asyncio.run(sn._confirm(now)) == []
    assert "MintFresh" in sn.confirming  # подождёт следующего шага, а не «пропала цена»
    assert skipped == [("OLD", "повторная проверка: не успел перепроверить")]
    assert "подождать" in sn.last_error
