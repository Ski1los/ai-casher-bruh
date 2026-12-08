"""v57: ⚡ активная торговля мемкоинами — 🤖 ИИ-судья, одновременные проверки, 🔍 /mc, чистка неработающих ИИ."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from bot import meme_ai
from bot import sniper as snm
from bot.ai import ACCESS, PROVIDERS, AIAssistant, Endpoint, LLMClient, endpoints_from_env
from tests.test_ai import serve
from tests.test_ai_flow import buttons, press
from tests.test_sniper_v54 import COPY, MINT, offer, pair, wire
from tests.test_telegram_flow import send

THIRD = "Third333333333333333333333333333333333333333"
POOL = "Poo1Address444444444444444444444444444444444"


def run(coro):
    return asyncio.run(coro)


class FakeJudgeClient:
    """Вместо настоящего ИИ: фиксированный ответ (или ошибка), запросы записываются."""

    def __init__(self, reply='{"verdict": "buy", "conf": 85, "why": "умные деньги и ликвидность", "risk": "мем"}'):
        self.reply = reply
        self.asked: list[list[dict]] = []
        self.endpoints = [SimpleNamespace(title="Groq", disabled_until=0.0)]
        self.last_provider = "Groq"

    async def chat(self, messages, max_tokens=200, background=False):
        self.asked.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def fake_judge(b, reply=None):
    fake = FakeJudgeClient() if reply is None else FakeJudgeClient(reply)
    b.sniper.judge.client = lambda: fake
    return fake


# --- чистка ИИ ------------------------------------------------------------------------------------------------

def test_broken_ais_removed_everywhere():
    gone = {"mistral", "sambanova", "github", "ovh", "llm7"}
    assert not gone & set(PROVIDERS) and "keyless" not in ACCESS
    assert {"groq", "cerebras", "cloudflare", "gigachat", "zai", "gemini", "ollama"} <= set(PROVIDERS)
    eps = endpoints_from_env({"MISTRAL_API_KEY": "m", "SAMBANOVA_API_KEY": "s", "GITHUB_MODELS_TOKEN": "github_pat_1",
                              "LLM7_API_KEY": "l", "GROQ_API_KEY": "gsk_1"})
    assert [e.provider for e in eps] == ["groq"]
    assert "deepseek-v4-flash" not in PROVIDERS["ollama"]["fallback"]
    for f in ("render.yaml", ".env.example"):
        text = Path(f).read_text(encoding="utf-8")
        for var in ("MISTRAL_API_KEY", "SAMBANOVA_API_KEY", "GITHUB_MODELS_TOKEN", "LLM7_API_KEY", "AI_KEYLESS"):
            assert var not in text, (f, var)


class Retired:
    """Ollama: списка моделей нет, старая модель «ушла на пенсию» (410) — бот берёт следующую запасную."""

    def __init__(self):
        self.models: list[str] = []

    def app(self):
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.chat)
        return app

    async def chat(self, request):
        body = await request.json()
        self.models.append(body["model"])
        if body["model"] == "glm-5.3-flash:cloud":
            return web.json_response({"error": {"message": "this model has been retired"}}, status=410)
        return web.json_response({"choices": [{"message": {"content": "работает"}}], "usage": {}})


def test_retired_model_410_moves_to_next_fallback():
    async def go():
        fake = Retired()
        runner, base = await serve(fake)
        client = LLMClient([Endpoint("ollama", base, "o-key")])
        try:
            assert await client.chat([{"role": "user", "content": "привет"}]) == "работает"
        finally:
            await client.close()
            await runner.cleanup()
        assert fake.models == ["glm-5.3-flash:cloud", "glm-5.3-flash"]

    run(go())


# --- ИИ-судья: разбор ответа и влияние на оценку -----------------------------------------------------------------

def test_parse_verdict_is_strict_but_forgiving():
    v = meme_ai.parse_verdict('```json\n{"verdict": "skip", "conf": "90%", "why": "dev 40%", "risk": "rug"}\n```')
    assert v == {"verdict": "skip", "conf": 90, "why": "dev 40%", "risk": "rug", "related": None}
    assert meme_ai.parse_verdict('{"verdict": "брать", "conf": 0.8, "related": true}')["conf"] == 80
    assert meme_ai.parse_verdict('{"verdict": "брать", "conf": 0.8, "related": true}')["related"] is True
    assert meme_ai.parse_verdict('{"verdict": "maybe", "conf": 50}') is None
    assert meme_ai.parse_verdict("купи, точно вырастет") is None
    assert meme_ai.parse_verdict('{"verdict": "buy", "conf": 400}')["conf"] == 100


def test_assess_ai_can_only_veto_or_nudge():
    base = {"liq": 80_000, "smart": 2, "bs": 1.5, "age_h": 3, "chg5m": 5, "chg1h": 10, "top10": 0.15, "dev": 0.0,
            "dev_sold": True, "rug": 0.02, "holders": 2500, "honeypot": False}
    plain = snm.assess(base)
    veto = snm.assess({**base, "ai_verdict": "skip", "ai_conf": 90})
    assert veto["blocks"] == ["ai_veto"] and not veto["ok"]
    soft = snm.assess({**base, "ai_verdict": "skip", "ai_conf": 60})
    assert soft["raw"] == plain["raw"] + meme_ai.PENALTY and not soft["blocks"]
    yes = snm.assess({**base, "ai_verdict": "buy", "ai_conf": 90})
    assert yes["raw"] == plain["raw"] + meme_ai.BONUS
    assert snm.assess({**base, "ai_verdict": "buy", "ai_conf": 90, "ai_helps": False})["raw"] == plain["raw"]
    assert snm.assess({**base, "ai_verdict": "buy", "ai_conf": 50})["raw"] == plain["raw"]  # неуверенное «да» — 0
    # уверенное «брать» не снимает жёсткий запрет правил
    bad = snm.assess({**base, "honeypot": True, "ai_verdict": "buy", "ai_conf": 100})
    assert "honeypot" in bad["blocks"] and not bad["ok"]


def test_judge_uses_fast_ai_first_and_shares_session(bot_env):
    b, _ = bot_env
    eps = [Endpoint("gemini", "http://g", "AQ.1"), Endpoint("zai", "http://z", "z"), Endpoint("groq", "http://q", "gsk")]
    b.ai = AIAssistant(LLMClient(eps))
    cl = b.sniper.judge.client()
    assert [e.provider for e in cl.endpoints] == ["groq", "zai", "gemini"]
    assert cl.endpoints[0] is eps[2]  # паузы из-за лимитов — общие с ИИ-помощником
    assert cl._http == b.ai.client._http and cl is b.sniper.judge.client()
    assert not cl.patient and b.ai.client.patient  # судья при лимите не ждёт, помощник — подождёт
    assert b.sniper.judge.name() == "Groq"
    b.ai = AIAssistant(LLMClient([]))
    assert b.sniper.judge.client() is None and not b.sniper.judge.ready
    assert "/council keys" in b.sniper.judge.line()


# --- снайпер с ИИ-судьёй ---------------------------------------------------------------------------------------

def test_confident_ai_no_blocks_buy_and_is_checked_an_hour_later(bot_env):
    b, _ = bot_env
    state = wire(b)
    fake = fake_judge(b, '{"verdict": "skip", "conf": 88, "why": "похоже на памп перед сливом", "risk": "dump"}')
    sn = b.sniper
    offer(b)
    run(sn.step())
    assert not sn.st["open"] and "ИИ-судья" in sn.st["skips"][-1]["why"] and "памп" in sn.st["skips"][-1]["why"]
    assert sn.st["why"]["ai_veto"] == 1 and MINT in sn.st["ai_shadow"]
    assert '"rules_score"' in fake.asked[0][1]["content"]  # ИИ видит цифры и оценку правил
    # через час: токен правда упал — судья «угадал»
    sn.st["ai_shadow"][MINT][0] -= 3700
    state["pair"] = pair(price=0.6)
    run(sn.step())
    assert MINT not in sn.st["ai_shadow"]
    n, total, right = sn.st["ai"]["veto"]
    assert n == 1 and total < -30 and right == 1
    assert "запретил 1" in sn.judge.line()


def test_ai_yes_adds_points_and_result_is_booked(bot_env):
    b, _ = bot_env
    state = wire(b)
    fake_judge(b)
    sn = b.sniper
    offer(b)
    events = run(sn.step())
    pos = sn.st["open"][MINT]
    assert pos["ai"] == "buy" and events and "🤖 Groq: брать 85%" in events[0]["text"]
    state["pair"] = pair(price=0.7)  # стоп
    run(sn.step())
    assert sn.st["ai"]["buy"][0] == 1 and sn.st["ai"]["buy"][1] < 0
    # 10 сделок по «брать» в минусе — его «да» больше не добавляет баллов
    sn.st["ai"]["buy"] = [10, -55.0, 2]
    assert not sn.judge.helps() and "баллов больше не даёт" in sn.judge.line()


def test_ai_failure_falls_back_to_rules(bot_env):
    b, _ = bot_env
    wire(b)
    fake_judge(b, RuntimeError("Groq: лимит"))
    sn = b.sniper
    offer(b)
    run(sn.step())
    assert MINT in sn.st["open"] and sn.st["open"][MINT]["ai"] is None
    assert sn.st["ai"]["fails"] == 1 and "не ответил 1" in sn.judge.line()
    fake_judge(b, "не JSON вообще")
    sn.st["open"].clear()
    sn.st["seen"].clear()
    offer(b)
    run(sn.step())
    assert MINT in sn.st["open"] and sn.st["ai"]["fails"] == 2


def test_news_relation_comes_from_judge(bot_env):
    b, _ = bot_env
    wire(b)
    fake = fake_judge(b, '{"verdict": "buy", "conf": 80, "why": "о другом проекте", "related": false}')
    sn = b.sniper
    sn.st["queue"] = [{"mint": MINT, "symbol": "WIF", "src": ["news"], "f": {}, "at": time.time(),
                       "news": "Coinbase lists $WIF", "who": "", "kind": "cashtag"}]
    run(sn.step())
    assert not sn.st["open"] and "не об этом токене" in sn.st["skips"][-1]["why"]
    assert "Новость: Coinbase lists $WIF" in fake.asked[0][1]["content"] and '"related"' in fake.asked[0][1]["content"]


def test_batch_checked_at_once_with_one_price_request_and_limits_rechecked(bot_env, monkeypatch):
    b, _ = bot_env
    wire(b)
    fake_judge(b)
    calls = []
    prs = {m: pair(mint=m) for m in (MINT, COPY, THIRD)}

    async def pairs(mints):
        calls.append(list(mints))
        return {m: prs[m] for m in mints if m in prs}

    b.copy._pairs = pairs
    monkeypatch.setattr(snm, "MAX_OPEN", 2)
    sn = b.sniper
    for m in (MINT, COPY, THIRD):
        offer(b, mint=m)
    run(sn.step())
    assert len(sn.st["open"]) == 2 and "лимит" in sn.st["skips"][-1]["why"]  # покупки по очереди — лимит не пробит
    assert sorted(calls[0]) == sorted([MINT, COPY, THIRD]) and len(calls) == 1  # цены — одним запросом
    assert snm.PER_STEP >= 5 and snm.DAY_MAX >= 30


# --- 🔍 /mc: проверка любого токена и покупка кнопкой -----------------------------------------------------------

def test_mc_command_checks_token_and_buy_button_opens_demo(bot_env):
    b, session = bot_env
    wire(b)
    fake_judge(b)

    async def search(q):
        p = pair(liq=300_000)
        p.pair_address = POOL
        return [p]

    b.dex.search = search
    sn = b.sniper

    async def flow():
        await send(b, "/mc")
        assert "Проверка мемкоина" in session.sent[-1][1]
        await send(b, "/mc $WIF")
        text = session.sent[-1][1]
        assert "Проверка WIF" in text and "Можно брать" in text and "🤖 Groq" in text
        assert f"sn:buy:{MINT}" in buttons(session.markups[-1]) and not sn.st["open"]
        await press(b, f"sn:buy:{MINT}")
        assert MINT in sn.st["open"] and sn.st["open"][MINT]["src"] == "manual"
        assert not sn.st["open"][MINT]["live"]
        # ссылка DexScreener с адресом пула → находим токен
        sn.st["open"].clear()
        await send(b, f"/sniper check https://dexscreener.com/solana/{POOL}")
        assert "Проверка WIF" in session.sent[-1][1]
        await press(b, "sn:ask")
        assert "/mc адрес" in session.sent[-1][1]

    run(flow())


def test_mc_blocked_token_has_no_buy_and_manual_buy_refuses(bot_env):
    b, session = bot_env
    wire(b, sec={"top10": 0.8, "dev": 0.0, "insider": 0.0, "bundler": 0.0, "rug": 0.0, "holders": 900,
                 "honeypot": False, "mint_ok": True, "freeze_ok": True})
    fake_judge(b)

    async def flow():
        await send(b, f"/mc {MINT}")
        text = session.sent[-1][1]
        assert "Не брать" in text and "топ-10" in text
        assert not any((x or "").startswith("sn:buy:") for x in buttons(session.markups[-1]))
        res = await b.sniper.manual_buy(MINT)
        assert isinstance(res, str) and "Не куплю" in res and not b.sniper.st["open"]
        await send(b, "/mc ???")
        assert "Не нашёл токен" in session.sent[-1][1]

    run(flow())


def test_sniper_text_shows_judge_and_check_button(bot_env):
    b, session = bot_env
    fake_judge(b)

    async def flow():
        await send(b, "/sniper")
        text = session.sent[-1][1]
        assert "ИИ-судья: Groq" in text and "/mc" in text and len(text) < 4096
        assert "sn:ask" in buttons(session.markups[-1])

    run(flow())
