"""v38: ИИ без телефона — по номеру РФ (GigaChat, YandexGPT). v57: ИИ без ключа (OVHcloud, LLM7) убраны — не работали."""

from __future__ import annotations

import asyncio
import base64
import ssl
import time
from types import SimpleNamespace

from aiohttp import web

from bot import council
from bot.ai import ACCESS, NO_AI_TEXT, PROVIDERS, RU_CA_FILE, AIAssistant, Endpoint, LLMClient, endpoints_from_env, ru_ssl
from tests.test_ai import serve
from tests.test_telegram_flow import send

AUTH_KEY = base64.b64encode(b"client-id:secret").decode()


def test_every_provider_says_what_signup_needs():
    for name, p in PROVIDERS.items():
        assert p.get("access") in ACCESS, name
    assert PROVIDERS["nvidia"]["access"] == "phone"
    assert PROVIDERS["gigachat"]["access"] == "ru" and PROVIDERS["groq"]["access"] == "nophone"
    assert "keyless" not in ACCESS and not {"ovh", "llm7", "mistral", "sambanova", "github"} & set(PROVIDERS)
    assert "телефон" in ACCESS["phone"] and "РФ" in ACCESS["ru"]
    assert "GIGACHAT_AUTH_KEY" in NO_AI_TEXT and "AI_KEYLESS" not in NO_AI_TEXT


def test_no_ai_without_keys(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_1")
    assert [e.provider for e in AIAssistant.from_env().client.endpoints] == ["groq"]
    monkeypatch.delenv("GROQ_API_KEY")
    assert not AIAssistant.from_env().configured


class FakeSber:
    """OAuth Сбера (ключ авторизации → токен на 30 минут) + GigaChat chat/completions."""

    def __init__(self):
        self.tokens = 0
        self.oauth: list[dict] = []
        self.chats = 0
        self.expire_next = False

    def app(self):
        app = web.Application()
        app.router.add_post("/api/v2/oauth", self.token)
        app.router.add_get("/v1/models", self.models)
        app.router.add_post("/v1/chat/completions", self.chat)
        return app

    async def token(self, request):
        form = await request.post()
        self.oauth.append({"auth": request.headers.get("Authorization"), "rq": request.headers.get("RqUID"),
                           "scope": form.get("scope"), "ctype": request.headers.get("Content-Type", "")})
        if request.headers.get("Authorization") != f"Basic {AUTH_KEY}":
            return web.json_response({"code": 6, "message": "Credentials doesn't match"}, status=401)
        self.tokens += 1
        return web.json_response({"access_token": f"tok{self.tokens}",
                                  "expires_at": int((time.time() + 1800) * 1000)})  # миллисекунды

    def _ok(self, request):
        return request.headers.get("Authorization") == f"Bearer tok{self.tokens}" and self.tokens

    async def models(self, request):
        if not self._ok(request):
            return web.json_response({"message": "Unauthorized"}, status=401)
        return web.json_response({"data": [{"id": "GigaChat"}, {"id": "GigaChat-2-Pro"}, {"id": "GigaChat-2-Max"}]})

    async def chat(self, request):
        if self.expire_next:
            self.expire_next = False
            self.tokens += 1  # старый токен «протух» на стороне Сбера
        if not self._ok(request):
            return web.json_response({"message": "Token has expired"}, status=401)
        self.chats += 1
        body = await request.json()
        return web.json_response({"choices": [{"message": {"content": f"Привет от {body['model']}"}}],
                                  "usage": {"total_tokens": 10}})


def test_gigachat_swaps_auth_key_for_token_and_refreshes_it():
    async def run():
        sber = FakeSber()
        runner, base = await serve(sber)  # base = http://127.0.0.1:port/v1
        root = base.removesuffix("/v1")
        ep = endpoints_from_env({"GIGACHAT_AUTH_KEY": AUTH_KEY, "GIGACHAT_BASE_URL": base,
                                 "GIGACHAT_AUTH_URL": f"{root}/api/v2/oauth"})[0]
        assert ep.provider == "gigachat" and ep.scope == "GIGACHAT_API_PERS"
        client = LLMClient([ep])
        try:
            a1 = await client.chat([{"role": "user", "content": "привет"}])
            a2 = await client.chat([{"role": "user", "content": "ещё"}])
            assert sber.tokens == 1  # токен живёт 30 минут: второй вопрос — без нового входа
            sber.expire_next = True
            a3 = await client.chat([{"role": "user", "content": "снова"}])
        finally:
            await client.close()
            await runner.cleanup()
        assert a1 == a2 == a3 == "Привет от GigaChat-2-Max" and client.last_provider == "GigaChat (Сбер)"
        o = sber.oauth[0]
        assert o["auth"] == f"Basic {AUTH_KEY}" and o["scope"] == "GIGACHAT_API_PERS" and len(o["rq"]) == 36
        assert o["ctype"].startswith("application/x-www-form-urlencoded")
        assert 1700 < ep.token_exp - time.time() <= 1800  # миллисекунды Сбера поняты верно
        assert len(sber.oauth) == 2 and sber.chats == 3  # после 401 взял новый токен сам

    asyncio.run(run())


def test_gigachat_wrong_key_explains_where_to_copy():
    async def run():
        sber = FakeSber()
        runner, base = await serve(sber)
        ep = endpoints_from_env({"GIGACHAT_CREDENTIALS": "bad", "GIGACHAT_BASE_URL": base,
                                 "GIGACHAT_AUTH_URL": base.removesuffix("/v1") + "/api/v2/oauth"})[0]
        client = LLMClient([ep])
        try:
            try:
                await client.chat([{"role": "user", "content": "привет"}])
                raise AssertionError("ждали ошибку")
            except Exception as e:
                text = str(e)
        finally:
            await client.close()
            await runner.cleanup()
        assert "Authorization Key" in text and "developers.sber.ru" in text

    asyncio.run(run())


def test_russian_root_ca_is_bundled_for_gigachat():
    assert RU_CA_FILE.exists() and "BEGIN CERTIFICATE" in RU_CA_FILE.read_text()
    ctx = ru_ssl()
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED
    names = [dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()]
    assert "Russian Trusted Root CA" in names
    assert LLMClient._tls(Endpoint("gigachat", "https://api.giga.chat/v1", "k")) == {"ssl": ctx}
    assert LLMClient._tls(Endpoint("groq", "https://api.groq.com/openai/v1", "gsk_1")) == {}


def test_yandex_needs_folder_and_sends_it():
    assert endpoints_from_env({"YANDEX_API_KEY": "AQVN1"}) == []  # без каталога не включаем
    ep = endpoints_from_env({"YANDEX_API_KEY": "AQVN1", "YANDEX_FOLDER_ID": "b1gfolder"})[0]
    assert ep.model == "gpt://b1gfolder/yandexgpt/latest" and ep.fallback == ["gpt://b1gfolder/yandexgpt-lite/latest"]
    h = LLMClient([ep])._headers(ep)
    assert h["Authorization"] == "Bearer AQVN1" and h["OpenAI-Project"] == "b1gfolder"
    ep2 = endpoints_from_env({"AI_API_KEY": "AQVN1", "AI_PROVIDER": "yandex", "YANDEX_FOLDER_ID": "f",
                              "YANDEX_MODEL": "yandexgpt-5.1"})[0]
    assert ep2.provider == "yandex" and ep2.model == "gpt://f/yandexgpt-5.1"


def test_keys_text_groups_by_what_signup_needs():
    ai = SimpleNamespace(client=SimpleNamespace(endpoints=[Endpoint("groq", "y", "gsk_1")]))
    text = council.keys_text(ai)
    order = [text.index(ACCESS[g]) for g in council.KEYS_ORDER]
    assert order == sorted(order)
    assert text.index("NVIDIA") > text.index(ACCESS["phone"]) > text.index("GigaChat")
    assert "✅ <b>Groq</b>" in text and "➕ <b>Cerebras</b>" in text and "OVH" not in text
    assert "GIGACHAT_AUTH_KEY" in text and "developers.sber.ru/studio" in text and len(text) < 4096


def test_council_keys_command_works_even_without_ai(bot_env):
    b, session = bot_env

    async def run():
        assert not b.ai.configured
        await send(b, "/council keys")
        assert "GigaChat за 5 минут" in session.sent[-1][1]
        await send(b, "/council")
        assert "пока не подключён" in session.sent[-1][1]

    asyncio.run(run())
